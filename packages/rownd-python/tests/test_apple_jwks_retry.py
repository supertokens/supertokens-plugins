import errno
import socket
from json import JSONDecodeError
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from jwt.algorithms import RSAAlgorithm
from supertokens_python.recipe.thirdparty.provider import Provider, ProviderConfig, ProviderConfigForClient
from supertokens_python.recipe.thirdparty.providers import custom
from supertokens_python.recipe.thirdparty.providers.apple import AppleImpl

from supertokens_rownd import apple_jwks_retry as retry
from supertokens_rownd.plugin import _thirdparty_api_override
from supertokens_rownd.types import RowndPluginConfig


JWKS_URI = "https://appleid.apple.com/auth/keys"


@pytest.fixture
def sleep(monkeypatch):
    wait = AsyncMock()
    monkeypatch.setattr(retry.asyncio, "sleep", wait)
    monkeypatch.setattr(retry.random, "random", lambda: 0.0)
    return wait


def _provider(provider_id="apple"):
    return Provider(provider_id, ProviderConfigForClient(client_id="client", jwks_uri=JWKS_URI))


def _unavailable():
    response = httpx.Response(503, request=httpx.Request("GET", JWKS_URI))
    return httpx.HTTPStatusError("unavailable", request=response.request, response=response)


async def test_thirdparty_api_retries_only_user_info_with_same_tokens_and_context(sleep):
    provider = _provider()
    tokens = {"id_token": "token"}
    context = {}
    user_info = object()
    exchange = AsyncMock(return_value=tokens)
    get_user_info = AsyncMock(side_effect=[_unavailable(), _unavailable(), user_info])
    provider.exchange_auth_code_for_oauth_tokens = exchange
    provider.get_user_info = get_user_info

    async def sign_in_up_post(wrapped, redirect, *_args):
        assert wrapped is not provider
        assert wrapped.exchange_auth_code_for_oauth_tokens is exchange
        actual_tokens = await wrapped.exchange_auth_code_for_oauth_tokens(redirect, context)
        return await wrapped.get_user_info(oauth_tokens=actual_tokens, user_context=context)

    api = _thirdparty_api_override(RowndPluginConfig())(
        cast(Any, SimpleNamespace(sign_in_up_post=sign_in_up_post))
    )
    options = cast(Any, SimpleNamespace(request=SimpleNamespace(
        get_query_param=lambda _: None, get_session=lambda: None, set_session_as_none=lambda: None,
        json=AsyncMock(return_value={}),
    ), response=object()))
    assert await api.sign_in_up_post(provider, None, None, None, None, "public", options, {}) is user_info
    exchange.assert_awaited_once()
    assert get_user_info.await_count == 3
    for call in get_user_info.await_args_list:
        assert call.kwargs["oauth_tokens"] is tokens
        assert call.kwargs["user_context"] is context
    assert [call.args[0] for call in sleep.await_args_list] == [0.2, 0.6]
    assert provider.get_user_info is get_user_info


async def test_rethrows_the_last_error_after_three_attempts(sleep, monkeypatch):
    monkeypatch.setattr(retry.random, "random", lambda: 0.5)
    provider = _provider()
    errors = [_unavailable() for _ in range(3)]
    provider.get_user_info = get_user_info = AsyncMock(side_effect=errors)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await retry.with_apple_jwks_retry(provider, RowndPluginConfig()).get_user_info(
            {"id_token": "token"}, {}
        )
    assert raised.value is errors[-1]
    assert get_user_info.await_count == 3
    assert [call.args[0] for call in sleep.await_args_list] == [0.225, 0.675]


@pytest.mark.parametrize("error", [
    jwt.ExpiredSignatureError(),
    jwt.InvalidSignatureError(),
    jwt.InvalidAudienceError(),
    jwt.PyJWKClientError("No matching key"),
    JSONDecodeError("Invalid OAuth user field", "", 0),
    httpx.ReadTimeout("Other endpoint", request=httpx.Request("GET", "https://appleid.apple.com/user")),
    KeyError("keys"),
])
async def test_does_not_retry_validation_and_unrelated_errors(sleep, error):
    provider = _provider()
    provider.get_user_info = get_user_info = AsyncMock(side_effect=error)
    with pytest.raises(type(error)) as raised:
        await retry.with_apple_jwks_retry(provider, RowndPluginConfig()).get_user_info(
            {"id_token": "token"}, {}
        )
    assert raised.value is error
    get_user_info.assert_awaited_once()
    sleep.assert_not_awaited()


@pytest.mark.parametrize("failure", ["invalid_json", "invalid_encoding", "timeout", "reset", "dns"])
async def test_recovers_from_transient_sdk_jwks_fetch_failure(monkeypatch, sleep, failure):
    key = generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode({"sub": "apple-user", "email": "apple@example.com", "aud": "client"}, key, algorithm="RS256")
    jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    requests = []

    def serve(request):
        requests.append(request)
        if len(requests) == 1:
            if failure == "invalid_json":
                return httpx.Response(503, text="<html>Unavailable</html>")
            if failure == "invalid_encoding":
                return httpx.Response(200, content=b"\xff")
            if failure == "timeout":
                raise httpx.ReadTimeout("timed out")
            cause = (
                ConnectionResetError(errno.ECONNRESET, "reset") if failure == "reset"
                else socket.gaierror(socket.EAI_AGAIN, "temporary DNS failure")
            )
            raise httpx.ConnectError("network failure") from cause
        return httpx.Response(200, json={"keys": [jwk]})

    monkeypatch.setattr(custom, "AsyncClient", lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(serve), **kwargs
    ))
    provider = AppleImpl(ProviderConfig(third_party_id="apple", jwks_uri=JWKS_URI))
    provider.config.client_id = "client"
    wrapped = retry.with_apple_jwks_retry(provider, RowndPluginConfig())

    result = await wrapped.get_user_info({"id_token": token}, {})

    assert result.third_party_user_id == "apple-user"
    assert [str(request.url) for request in requests] == [JWKS_URI, JWKS_URI]
    sleep.assert_awaited_once_with(0.2)


def test_wraps_apple_implementation_aliases_and_leaves_other_providers_untouched():
    config = RowndPluginConfig()
    google = _provider("google")
    saml = _provider("apple-saml")
    saml.provider_type = "saml"
    alias = AppleImpl(ProviderConfig(third_party_id="custom", jwks_uri=JWKS_URI))
    assert retry.with_apple_jwks_retry(google, config) is google
    assert retry.with_apple_jwks_retry(saml, config) is saml
    assert retry.with_apple_jwks_retry(alias, config) is not alias
