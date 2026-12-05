import asyncio
import errno
import random
import socket
from copy import copy
from json import JSONDecodeError
from typing import Any, Dict

import httpx
from supertokens_python.recipe.thirdparty.provider import Provider
from supertokens_python.recipe.thirdparty.providers.apple import AppleImpl
from supertokens_python.recipe.thirdparty.providers.custom import (
    verify_id_token_from_jwks_endpoint_and_get_payload,
)
from supertokens_python.recipe.thirdparty.types import UserInfo
from supertokens_python.types.base import UserContext

from .logger import log_debug
from .types import RowndPluginConfig


_RETRYABLE_ERRNOS = {
    errno.ECONNRESET,
    errno.ETIMEDOUT,
    errno.ECONNREFUSED,
    errno.EPIPE,
    errno.EHOSTUNREACH,
    errno.ENETUNREACH,
}


def _is_retryable_jwks_error(error: Exception, jwks_uri: str) -> bool:
    if isinstance(error, (JSONDecodeError, UnicodeDecodeError)):
        # The SDK decodes JWKS JSON directly. Apple also decodes the OAuth "user"
        # field, whose parse failures must not retry verification.
        trace = error.__traceback__
        while trace is not None:
            if trace.tb_frame.f_code is verify_id_token_from_jwks_endpoint_and_get_payload.__code__:
                return True
            trace = trace.tb_next
        return False
    if not isinstance(error, httpx.HTTPError):
        return False
    try:
        if error.request.url != httpx.URL(jwks_uri):
            return False
    except RuntimeError:
        return False  # HTTPX did not attach a request.
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code != 200
    if isinstance(error, httpx.TimeoutException):
        return True
    if isinstance(error, httpx.NetworkError):
        cause = error.__cause__
        while cause is not None:
            if isinstance(cause, socket.gaierror):
                return cause.errno == socket.EAI_AGAIN
            if isinstance(cause, OSError):
                return cause.errno in _RETRYABLE_ERRNOS
            cause = cause.__cause__
    return False


def with_apple_jwks_retry(provider: Provider, config: RowndPluginConfig) -> Provider:
    if not (
        provider.id.startswith("apple") or isinstance(provider, AppleImpl)
    ) or provider.provider_type != "oauth2":
        return provider

    original_get_user_info = provider.get_user_info

    async def get_user_info(oauth_tokens: Dict[str, Any], user_context: UserContext) -> UserInfo:
        jwks_uri = provider.config.jwks_uri
        if jwks_uri is None or oauth_tokens.get("id_token") is None:
            return await original_get_user_info(oauth_tokens=oauth_tokens, user_context=user_context)
        for attempt, base_delay_ms in enumerate((200, 600), start=2):
            try:
                return await original_get_user_info(oauth_tokens=oauth_tokens, user_context=user_context)
            except Exception as error:
                if not _is_retryable_jwks_error(error, jwks_uri):
                    raise
                delay_ms = int(base_delay_ms * (1 + random.random() * 0.25) + 0.5)
                log_debug(
                    config, f"Apple JWKS fetch failed; retrying after {delay_ms}ms (attempt {attempt}/3)"
                )
                await asyncio.sleep(delay_ms / 1000)
        return await original_get_user_info(oauth_tokens=oauth_tokens, user_context=user_context)

    wrapped = copy(provider)
    wrapped.get_user_info = get_user_info
    return wrapped
