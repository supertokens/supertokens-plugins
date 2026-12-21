from __future__ import annotations

import asyncio

import math
import re
from contextlib import suppress
import warnings
from collections.abc import Callable
from copy import copy
from dataclasses import replace
from typing import Any, Awaitable, Generic, Literal, NamedTuple, Optional, TypeVar, cast
from typing_extensions import Unpack
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from supertokens_python.framework.request import BaseRequest
from supertokens_python.framework.response import BaseResponse
from supertokens_python.ingredients.emaildelivery.types import (
    EmailDeliveryConfig,
    EmailDeliveryInterface,
)
from supertokens_python.ingredients.smsdelivery.types import SMSDeliveryConfig, SMSDeliveryInterface
from supertokens_python.plugins import (
    OverrideMap,
    PluginRouteHandler,
    PluginRouteHandlerFunctionOkResponse,
    RecipePluginOverride,
    SuperTokensPlugin,
    VerifySessionOptions,
)
from supertokens_python.recipe.accountlinking.types import (
    AccountInfoWithRecipeIdAndUserId,
    AccountLinkingOverrideableConfig,
    ShouldAutomaticallyLink,
    ShouldNotAutomaticallyLink,
)
from supertokens_python.recipe.accountlinking.interfaces import (
    RecipeInterface as AccountLinkingRecipeInterface, LinkAccountsOkResult,
)
from supertokens_python.recipe.emailverification import EmailVerificationClaim
from supertokens_python.recipe.emailverification.interfaces import (
    APIInterface as EmailVerificationAPIInterface,
    APIOptions as EmailVerificationAPIOptions,
    UnknownUserIdError,
)
from supertokens_python.recipe.emailverification.types import EmailTemplateVars
from supertokens_python.recipe.emailverification.utils import EmailVerificationOverrideableConfig
from supertokens_python.recipe.multitenancy.interfaces import (
    RecipeInterface as MultitenancyRecipeInterface, AssociateUserToTenantOkResult,
)
from supertokens_python.recipe.oauth2provider.interfaces import (
    APIInterface as OAuth2ProviderAPIInterface,
    RecipeInterface as OAuth2ProviderRecipeInterface,
)
from supertokens_python.recipe.passwordless.interfaces import (
    APIInterface as PasswordlessAPIInterface,
    APIOptions as PasswordlessAPIOptions,
    ConsumeCodeOkResult,
    ConsumeCodePostRestartFlowError,
    ConsumeCodeRestartFlowError,
    RecipeInterface as PasswordlessRecipeInterface,
    ResendCodePostRestartFlowError,
    SignInUpPostNotAllowedResponse,
)
from supertokens_python.recipe.passwordless import asyncio as passwordless_asyncio
from supertokens_python.recipe.passwordless.types import (
    PasswordlessLoginEmailTemplateVars,
    PasswordlessLoginSMSTemplateVars,
)
from supertokens_python.recipe.passwordless.utils import PasswordlessOverrideableConfig
from supertokens_python.recipe.session import SessionContainer
from supertokens_python.recipe.session import asyncio as session_asyncio
from supertokens_python.recipe.session.claims import BooleanClaim
from supertokens_python.recipe.session.exceptions import UnauthorisedError
from supertokens_python.recipe.session.interfaces import RecipeInterface as SessionRecipeInterface
from supertokens_python.recipe.thirdparty.interfaces import (
    APIInterface as ThirdPartyAPIInterface,
    APIOptions as ThirdPartyAPIOptions,
    RecipeInterface as ThirdPartyRecipeInterface,
    SignInUpNotAllowed,
    SignInUpOkResult,
    SignInUpPostOkResult,
)
from supertokens_python.recipe.thirdparty.provider import Provider, RedirectUriInfo
from supertokens_python.recipe.thirdparty.types import RawUserInfoFromProvider, UserInfo
from supertokens_python.types import RecipeUserId, User
from supertokens_python.types.auth_utils import LinkingToSessionUserFailedError
from supertokens_python.types.base import AccountInfoInput, UserContext
from supertokens_python.types.recipe import BaseAPIInterface, BaseRecipeInterface
from supertokens_python.types.response import GeneralErrorResponse
from supertokens_python.utils import get_timestamp_ms

from . import config as rownd_config
from . import supertokens_repository
from . import utils
from .apple_jwks_retry import with_apple_jwks_retry
from .authentication_operation import (
    MIGRATION_REQUEST_ID, PASSWORDLESS_ISSUANCE, PASSWORDLESS_LINK_CANDIDATE, THIRD_PARTY_AUTHENTICATION, PasswordlessIssuance,
    ThirdPartyAuthentication, ThirdPartyOperation, get_operation,
)
from .authentication_response import BufferedAuthenticationResponse
from .constants import (
    GUEST_AUTH_METHOD_ID,
    HANDLE_BASE_PATH,
    INSTANT_AUTH_METHOD_ID,
    PASSWORDLESS_BYPASS_DEVICE_CONFIRMATION_PARAM,
    PASSWORDLESS_RECEIPT_BINDING,
    PENDING_EMAIL_VERIFICATION_QUERY_PARAM,
    PLUGIN_ID,
    PLUGIN_SDK_VERSION,
    PLUGIN_VERSION,
    PUBLIC_TENANT_ID,
    ROWND_JWT_CLAIMS,
    RESERVED_SESSION_CLAIMS,
)
from .canonical_republish import merge_donor_metadata_into_canonical_owner, republish_after_migration
from .config import (
    assert_app_variant_is_configured,
    set_active_rownd_config,
)
from .connected_sign_in_methods import connected_sign_in_methods_are_available
from .email_change_session_recovery import restore_session_after_failed_email_change
from .disconnected_sign_in_identities import (
    PolicyPresence,
    assert_identity_allowed_by_owner, assert_not_retired_primary_recipe,
    assert_sign_in_identity_not_indexed, assert_sign_in_method_link_allowed,
    assert_sign_in_method_tenant_association_allowed,
    assert_standalone_link_candidate_has_no_policy,
    check_sign_in_method_authentication, check_sign_in_method_refresh,
    delete_user_and_sign_in_method_policy, read_policy_gate, real_provider,
)
from .errors import (
    DisconnectedSignInMethodError,
    EMAIL_CHANGE_COMPLETION_FAILED_MESSAGE,
    EMAIL_CHANGE_REPLACEMENT_SESSION_FAILED_MESSAGE,
    MigrationError,
    RowndEmailChangeError,
    RowndEmailChangeSessionsRevokedError,
    RowndPluginError,
    RowndSignInMethodError,
)
from .logger import log_debug, log_warning
from .reconnect_sign_in_method import (
    CONFLICT, INCOMPLETE, INVALID_REQUEST, UNAVAILABLE, ReconnectAttempt, ReconnectIdentity, ReconnectMarker,
    authorize_reconnect, cleanup_failed_reconnect, finish_reconnect, read_reconnect_marker,
    reconnect_authorization, reconnect_covers, reconnect_failure, reconnect_failure_reason, record_reconnect_link,
    verify_reconnect_link_candidate, verify_reconnect_link_result,
)
from .plugin_implementation import (
    handle_app_config,
    handle_connected_sign_in_methods,
    handle_delete_user,
    handle_get_user,
    handle_get_user_field,
    handle_get_user_meta,
    handle_guest_login,
    handle_migrate,
    handle_signout,
    handle_update_user,
    handle_update_user_field,
    handle_update_user_meta,
    handle_validate_passwordless_confirmation_bypass,
)
from .rownd_compatibility import (
    apply_rownd_oauth_resource_params,
    does_account_info_match_auth_method,
    get_effective_auth_level,
    has_only_guest_login_methods,
    has_verified_matching_email_login_method,
    is_guest_account_info,
    list_email_account_link_candidates,
    normalize_rownd_oauth_scopes,
    resolve_session_claim_name,
)
from .rownd_repository import RowndClient
from .sign_in_method_policy_log import log_policy_event
from .session_authentication import (
    PASSWORDLESS_AUTHENTICATION_RECEIPT,
    PasswordlessAuthentication,
    is_verified_email_change_destination,
    passwordless_session_receipt,
    proven_session_authentication,
    session_authentication_origin,
)
from .supertokens_repository import (
    build_rownd_oauth_payload,
    build_rownd_oauth_user_info,
    build_rownd_session_and_anonymous_claims,
    complete_pending_email_verification,
    record_rownd_app_variant_for_user,
    resolve_pending_email_verification_token,
)
from .telemetry.create_telemetry_client import create_telemetry_client
from .types import JsonDict, RowndClientProtocol, RowndPluginConfig, RowndPluginKwargs
from .utils import (
    add_hub_bootstrap_params,
    add_pending_email_verification_marker,
    create_derived_user_context,
    create_uncached_user_context,
    get_pending_email_verification_id_from_user_context,
    get_requested_app_variant_id_from_request,
    get_requested_client_domain_from_request,
    get_requested_display_context_from_request,
    get_requested_oauth_login_challenge_from_request,
    get_requested_redirect_to_path_from_request,
)


TemplateVarsT = TypeVar("TemplateVarsT")


class _PasswordlessConsumePostcheck(NamedTuple):
    owner_user_id: str
    recipe_user_id: str
    tenant_id: str
    email: Optional[str] = None


class _PasswordlessSessionCleanup(NamedTuple):
    revocation: Literal["removed", "absent", "unknown"]
    clear_queued: bool


def _detach_unpublished_session(request: BaseRequest) -> Optional[SessionContainer]:
    # Python's middleware applies queued SDK mutators after the recipe API returns.
    # Detach rejected issuance so those writes cannot bypass the response buffer.
    try:
        attached = request.get_session()
    except AttributeError:
        # FastAPI has no request.state.supertokens before a session is attached.
        attached = None
    request.set_session_as_none()
    return attached


async def _revoke_unpublished_sessions(
    sessions: list[SessionContainer], linking_session: Optional[SessionContainer], context: UserContext,
    attached: Optional[SessionContainer],
) -> None:
    if attached is not None:
        sessions = [*sessions, attached]
    retained_handle = linking_session.get_handle(context) if linking_session is not None else None
    revoked = set()
    for session in sessions:
        handle = session.get_handle(context)
        if handle != retained_handle and handle not in revoked:
            revoked.add(handle)
            try:
                await session.revoke_session(context)
            except Exception:
                log_policy_event("rownd_disconnect_session_revocation_failed", "SIGN_IN_METHOD_OPERATION_INCOMPLETE", "revoke_unpublished_session")


_cancelled_authentication_cleanup: set[asyncio.Task[None]] = set()


def _finish_cancelled_authentication(task: asyncio.Task[None]) -> None:
    _cancelled_authentication_cleanup.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log_policy_event("rownd_disconnect_session_revocation_failed", "SIGN_IN_METHOD_OPERATION_INCOMPLETE", "cancelled_issuance")


def _cleanup_cancelled_authentication(
    sessions: list[SessionContainer], linking_session: Optional[SessionContainer], context: UserContext,
    request: BaseRequest,
) -> None:
    attached = _detach_unpublished_session(request)
    if not sessions and attached is None:
        return
    task = asyncio.create_task(_revoke_unpublished_sessions(sessions, linking_session, context, attached))
    _cancelled_authentication_cleanup.add(task)
    task.add_done_callback(_finish_cancelled_authentication)


def _log_passwordless_authorization_diagnostic(
    config: RowndPluginConfig,
    operation: str,
    authorization: Optional[Any] = None,
    failure_code: Optional[str] = None,
) -> None:
    if config.email_change.get("retirement_mode", "observe") != "observe":
        return
    if failure_code is not None:
        log_warning(
            config,
            "Passwordless email authorization: operation=%s code=%s"
            % (operation, failure_code),
        )
    elif authorization is not None and not authorization.allowed:
        log_warning(
            config,
            "Passwordless email authorization: operation=%s code=classification_rejected "
            "state=%s reason=%s"
            % (operation, authorization.state.value, authorization.reason.value),
        )


async def create_magic_link_with_confirmation_bypass(
    email: Optional[str] = None,
    phone_number: Optional[str] = None,
    tenant_id: str = PUBLIC_TENANT_ID,
    session: Optional[SessionContainer] = None,
    user_context: Optional[UserContext] = None,
    redirect_to_path: Optional[str] = None,
    client_domain: Optional[str] = None,
    display_context: Optional[str] = None,
    app_variant_id: Optional[str] = None,
) -> str:
    has_email = isinstance(email, str) and len(email) > 0
    has_phone_number = isinstance(phone_number, str) and len(phone_number) > 0
    if has_email == has_phone_number:
        raise RowndPluginError("Exactly one of email or phone_number is required")

    config = rownd_config.get_active_rownd_config()
    rownd_config.assert_app_variant_is_configured(config, app_variant_id)
    resolved_client_domain = utils.resolve_allowed_client_domain(
        config, config.website_domain or None, client_domain
    )
    normalized_redirect_to_path = utils.normalize_redirect_to_path_for_client_domain(
        redirect_to_path, resolved_client_domain
    )
    utils.assert_allowed_bypass_redirect_path(config, normalized_redirect_to_path)
    context = utils.create_derived_user_context(
        user_context if user_context is not None else {},
        {
            "rowndDisplayContext": display_context,
            "rowndRedirectToPath": normalized_redirect_to_path,
            "rowndClientDomain": client_domain,
            "rowndAppVariantId": app_variant_id,
        },
    )
    if has_email:
        try:
            authorization = await supertokens_repository.authorize_passwordless_email(
                tenant_id,
                cast(str, email),
                context,
                expected_owner_user_id=(
                    session.get_user_id(context) if session is not None else None
                ),
            )
        except Exception:
            authorization = None
            _log_passwordless_authorization_diagnostic(
                config, "create", failure_code="classification_exception"
            )
        else:
            _log_passwordless_authorization_diagnostic(config, "create", authorization)
        if config.email_change.get("retirement_mode", "enforce") in {"guard", "enforce"} and (
            authorization is None or not authorization.allowed
        ):
            raise RowndPluginError("Passwordless request could not be completed")
    code_info = await passwordless_asyncio.create_code(
        tenant_id,
        email=email if has_email else None,
        phone_number=phone_number if has_phone_number else None,
        session=session,
        user_context=context,
    )
    website_domain = (config.website_domain or resolved_client_domain).rstrip("/")
    magic_link = "%s%s/verify?preAuthSessionId=%s&tenantId=%s#%s" % (
        website_domain,
        config.api_base_path,
        quote(code_info.pre_auth_session_id, safe=""),
        quote(tenant_id, safe=""),
        quote(code_info.link_code, safe=""),
    )
    rewritten_url = urlparse(
        utils.rewrite_magic_link(
            magic_link,
            resolved_client_domain,
            utils.get_magic_link_bootstrap_params(
                config,
                app_variant_id=app_variant_id,
                display_context=display_context,
                redirect_to_path=normalized_redirect_to_path,
                client_domain_key=client_domain,
                oauth_login_challenge=(
                    context["rowndOAuthLoginChallenge"]
                    if isinstance(context.get("rowndOAuthLoginChallenge"), str)
                    else None
                ),
            ),
        )
    )
    query = dict(parse_qsl(rewritten_url.query, keep_blank_values=True))
    query[PASSWORDLESS_BYPASS_DEVICE_CONFIRMATION_PARAM] = "true"
    return urlunparse(rewritten_url._replace(query=urlencode(query)))


async def _fetch_is_anonymous_claim(
    user_id: str,
    recipe_user_id: RecipeUserId,
    tenant_id: str,
    current_payload: dict[str, Any],
    user_context: UserContext,
) -> bool:
    from supertokens_python.asyncio import get_user

    user = await get_user(user_id, user_context)
    origin = await session_authentication_origin(
        user, recipe_user_id.get_as_string(), current_payload, user_context
    )
    return origin == "instant" or get_effective_auth_level(user) in {
        GUEST_AUTH_METHOD_ID,
        INSTANT_AUTH_METHOD_ID,
    }


_rownd_is_anonymous_claim = BooleanClaim(key="is_anonymous", fetch_value=_fetch_is_anonymous_claim)


async def refresh_rownd_session_claims(
    config: RowndPluginConfig,
    session: SessionContainer,
    user_id: str,
    app_variant_id: Optional[str],
    user_context: UserContext,
    proven_authentication: bool = False,
    *,
    user_snapshot: Optional[User] = None,
    inspect_policy: Optional[Callable[[PolicyPresence], Awaitable[None]]] = None,
) -> None:
    current_payload = session.get_access_token_payload(user_context)

    async def build_claims():
        return await build_rownd_session_and_anonymous_claims(
            config, user_id, current_payload, app_variant_id, user_context,
            session.get_recipe_user_id(user_context).get_as_string(), proven_authentication,
            user_snapshot=user_snapshot,
            inspect_policy=inspect_policy,
        )

    if proven_authentication:
        with proven_session_authentication():
            rownd_claims, is_anonymous_claim = await build_claims()
    else:
        rownd_claims, is_anonymous_claim = await build_claims()
    refreshed_claims = {**rownd_claims, **is_anonymous_claim}
    managed_claim_names = {
        "is_anonymous",
        ROWND_JWT_CLAIMS["is_anonymous"],
        "anonymous_id",
    }
    for field_name, field_config in config.schema.items():
        if field_config.get("include_in_session_claims") is True:
            claim_name = resolve_session_claim_name(field_name, field_config)
            if claim_name not in RESERVED_SESSION_CLAIMS:
                managed_claim_names.add(claim_name)
    for key in managed_claim_names:
        if key in current_payload and key not in refreshed_claims:
            refreshed_claims[key] = None
    await session.merge_into_access_token_payload(refreshed_claims, user_context)


async def _refresh_rownd_session_claims_or_revoke(
    config: RowndPluginConfig,
    session: SessionContainer,
    user_id: str,
    app_variant_id: Optional[str],
    user_context: UserContext,
    proven_authentication: bool = False,
    *,
    user_snapshot: Optional[User] = None,
    inspect_policy: Optional[Callable[[PolicyPresence], Awaitable[None]]] = None,
) -> None:
    try:
        await refresh_rownd_session_claims(
            config, session, user_id, app_variant_id, user_context, proven_authentication,
            user_snapshot=user_snapshot,
            inspect_policy=inspect_policy,
        )
    except Exception:
        try:
            session_revoked = await session_asyncio.revoke_session(
                session.get_handle(user_context), user_context
            )
        except Exception:
            session_revoked = False
        if session_revoked is False:
            try:
                await session_asyncio.revoke_all_sessions_for_user(
                    user_id, True, None, user_context
                )
            except Exception:
                pass
        raise


def _resolve_clear_session_response_mutator():
    try:
        from supertokens_python.recipe.session.cookie_and_header import (
            clear_session_response_mutator as mutator,
        )
    except ImportError:
        return None
    return mutator if callable(mutator) else None


clear_session_response_mutator = _resolve_clear_session_response_mutator()


def _set_session_removal_headers(response: BaseResponse, _user_context: UserContext) -> None:
    response.set_header("front-token", "remove")
    header = "Access-Control-Expose-Headers"
    exposed = response.get_header(header)
    if not exposed:
        response.set_header(header, "front-token")
    elif "front-token" not in {name.strip().lower() for name in exposed.split(",")}:
        response.set_header(header, exposed + ",front-token")


_ResponseMutator = Callable[[BaseResponse, UserContext], None]


def _log_email_change_session_failure(stage: str, error: Exception) -> None:
    log_warning(
        rownd_config.get_active_rownd_config(),
        f"email_change_session_failed stage={stage} error_type={type(error).__name__}",
    )


def _guard_email_change_response_mutator(
    mutate: _ResponseMutator, stage: str, *, fallback: Optional[_ResponseMutator] = None
) -> _ResponseMutator:
    def guarded(response: BaseResponse, user_context: UserContext) -> None:
        try:
            mutate(response, user_context)
        except Exception as error:
            _log_email_change_session_failure(stage, error)
            if fallback is not None:
                fallback(response, user_context)

    return guarded


async def _clear_email_change_client_session(
    options: EmailVerificationAPIOptions,
    initiating_session: Optional[SessionContainer],
    user_context: UserContext,
) -> None:
    # Session creation attaches its tokens to the request's session before it can
    # still fail, so clear whichever session the response will be built from.
    current = None
    try:
        if hasattr(options.request, "get_session"):
            current = options.request.get_session()
    except Exception as error:
        _log_email_change_session_failure("get-request-session", error)
    fallback = initiating_session is None and current is None
    deferred_removal = _guard_email_change_response_mutator(
        _set_session_removal_headers, "write-deferred-removal-headers"
    )
    for candidate in {id(s): s for s in (initiating_session, current) if s is not None}.values():
        # Don't send tokens already queued for a session we're clearing, even
        # if the middleware's subsequent removal writes fail.
        mutators = getattr(candidate, "response_mutators", None)
        if isinstance(mutators, list):
            mutators.clear()
        if _append_clear_session_response_mutator(
            candidate,
            lambda mutate: _guard_email_change_response_mutator(
                mutate, "apply-sdk-clear", fallback=deferred_removal
            ),
        ):
            continue
        fallback = True
        try:
            await candidate.revoke_session(user_context)
        except Exception as error:
            _log_email_change_session_failure("public-revoke", error)
        mutators = getattr(candidate, "response_mutators", None)
        if isinstance(mutators, list):
            mutators[:] = [
                _guard_email_change_response_mutator(mutate, "apply-public-revoke-mutator")
                for mutate in mutators
            ]
            mutators.append(deferred_removal)
    if fallback:
        log_debug(
            rownd_config.get_active_rownd_config(),
            "email_change_session_cleanup using public session fallback",
        )
        _guard_email_change_response_mutator(
            _set_session_removal_headers, "write-removal-headers"
        )(options.response, user_context)


def _append_clear_session_response_mutator(
    returned_session: Any,
    wrap: Optional[Callable[[_ResponseMutator], _ResponseMutator]] = None,
) -> bool:
    if clear_session_response_mutator is None:
        return False
    try:
        req_res_info = getattr(returned_session, "req_res_info", None)
        response_mutators = getattr(returned_session, "response_mutators", None)
        config = getattr(returned_session, "config", None)
        if req_res_info is None or not isinstance(response_mutators, list) or config is None:
            return False
        mutate = clear_session_response_mutator(
            config,
            req_res_info.transfer_method,
            req_res_info.request,
        )
        response_mutators.append(wrap(mutate) if wrap is not None else mutate)
    except Exception as error:
        if wrap is not None:
            _log_email_change_session_failure("queue-sdk-clear", error)
        return False
    return True


async def _revoke_and_clear_returned_session(
    config: RowndPluginConfig, returned_session: Any, user_context: UserContext
) -> _PasswordlessSessionCleanup:
    revocation: Literal["removed", "absent", "unknown"] = "unknown"
    try:
        # SessionContainer.revoke_session discards the SDK's boolean result.
        handle = returned_session.get_handle(user_context)
        revoke_result = await session_asyncio.revoke_session(handle, user_context)
        if revoke_result is True:
            revocation = "removed"
        elif revoke_result is False:
            # An already-absent target must not log out unrelated sibling sessions.
            utils.clear_supertokens_core_call_cache(user_context)
            if await session_asyncio.get_session_information(handle, user_context) is None:
                revocation = "absent"
    except Exception:
        log_warning(config, "Passwordless consume session cleanup: code=targeted_revoke_failed")
    else:
        if revocation == "unknown":
            log_warning(
                config, "Passwordless consume session cleanup: code=targeted_revoke_unconfirmed"
            )
    finally:
        clear_succeeded = _append_clear_session_response_mutator(returned_session)
        if not clear_succeeded:
            log_warning(config, "Passwordless consume session cleanup: code=response_clear_failed")
    return _PasswordlessSessionCleanup(revocation, clear_succeeded)


class RowndEmailDeliveryOverride(Generic[TemplateVarsT], EmailDeliveryInterface[TemplateVarsT]):
    def __init__(
        self,
        original: EmailDeliveryInterface[TemplateVarsT],
        config: RowndPluginConfig,
        link_attr: str,
        target_path: str,
    ):
        self.original = original
        self.config = config
        self.link_attr = link_attr
        self.target_path = target_path

    async def send_email(self, template_vars: TemplateVarsT, user_context: UserContext) -> None:
        pending_verification_id = get_pending_email_verification_id_from_user_context(user_context)
        link = getattr(template_vars, self.link_attr, None)
        if pending_verification_id and self.link_attr == "email_verify_link":
            link = add_pending_email_verification_marker(link, pending_verification_id)
        setattr(
            template_vars,
            self.link_attr,
            add_hub_bootstrap_params(
                link,
                self.target_path,
                self.config,
                user_context,
                getattr(template_vars, "user_input_code", None),
                (
                    {PENDING_EMAIL_VERIFICATION_QUERY_PARAM: pending_verification_id}
                    if pending_verification_id
                    else None
                ),
            ),
        )
        await self.original.send_email(template_vars, user_context)


class RowndSMSDeliveryOverride(SMSDeliveryInterface[PasswordlessLoginSMSTemplateVars]):
    def __init__(
        self,
        original: SMSDeliveryInterface[PasswordlessLoginSMSTemplateVars],
        config: RowndPluginConfig,
    ):
        self.original = original
        self.config = config

    async def send_sms(
        self, template_vars: PasswordlessLoginSMSTemplateVars, user_context: UserContext
    ) -> None:
        template_vars.url_with_link_code = add_hub_bootstrap_params(
            getattr(template_vars, "url_with_link_code", None),
            "account/login",
            self.config,
            user_context,
            getattr(template_vars, "user_input_code", None),
        )
        await self.original.send_sms(template_vars, user_context)


def init(
    config: Optional[RowndPluginConfig] = None, **kwargs: Unpack[RowndPluginKwargs]
) -> SuperTokensPlugin:
    if config is None:
        config = RowndPluginConfig(**kwargs)
    elif kwargs:
        raise ValueError("Pass either RowndPluginConfig or keyword arguments, not both")
    if not isinstance(config.disable_rownd_user_migration, bool):
        raise ValueError("disable_rownd_user_migration must be a boolean in plugin config")
    if config.metadata_mode not in ("compatibility", "canonical", "dual-write"):
        raise ValueError("metadata_mode must be compatibility, canonical, or dual-write")
    if config.app_variant_storage not in ("original", "keys"):
        raise ValueError("app_variant_storage must be original or keys")
    if bool(config.rownd_app_key) != bool(config.rownd_app_secret):
        raise ValueError("rownd_app_key and rownd_app_secret must be configured together")
    if (not config.disable_rownd_user_migration and config.rownd_client is None
            and not config.rownd_app_id and not config.rownd_app_key):
        raise ValueError("Migration requires rownd_app_id to verify the token audience")

    # Keep startup settings such as metadata_mode stable if the caller reuses its config.
    config = replace(config, api_base_path=_normalise_path(config.api_base_path))
    _validate_config(config)
    set_active_rownd_config(config)
    telemetry_client = create_telemetry_client(config)
    client = (
        None
        if config.disable_rownd_user_migration
        else config.rownd_client or RowndClient(config, telemetry_client=telemetry_client)
    )

    route_base = config.api_base_path + HANDLE_BASE_PATH
    plugin_config = config

    async def app_config_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_app_config(config, request, response, user_context)

    async def list_sign_in_methods_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_connected_sign_in_methods(config, request, response, session, user_context)

    async def disconnect_sign_in_method_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_connected_sign_in_methods(config, request, response, session, user_context, disconnect=True)

    async def guest_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_guest_login(config, telemetry_client, request, response, user_context)

    async def migrate_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        from supertokens_python import Supertokens

        return await handle_migrate(
            config,
            cast(RowndClientProtocol, client),
            telemetry_client,
            Supertokens.get_instance().supertokens_config,
            request,
            response,
            user_context,
        )

    async def validate_passwordless_confirmation_bypass_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_validate_passwordless_confirmation_bypass(config, request, response)

    async def signout_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_signout(session, response, user_context)

    async def get_user_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_get_user(
            config, session, response, user_context, request, telemetry_client=telemetry_client
        )

    async def update_user_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_update_user(config, request, response, session, user_context)

    async def delete_user_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_delete_user(session, response, user_context)

    async def get_user_meta_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_get_user_meta(session, response, user_context)

    async def update_user_meta_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_update_user_meta(request, response, session, user_context)

    async def get_user_field_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_get_user_field(config, request, response, session, user_context)

    async def update_user_field_handler(
        request: BaseRequest,
        response: BaseResponse,
        session: Optional[SessionContainer],
        user_context: UserContext,
    ) -> BaseResponse:
        return await handle_update_user_field(config, request, response, session, user_context)

    rownd_user_session_required = VerifySessionOptions(
        session_required=True,
        check_database=True,
        override_global_claim_validators=_without_email_verification_claim_validator,
    )
    checked_session_required = VerifySessionOptions(session_required=True, check_database=True)

    passwordless_override = RecipePluginOverride()
    passwordless_override.config = _passwordless_config_override(config)
    passwordless_override.apis = cast(
        Callable[[BaseAPIInterface], BaseAPIInterface], _passwordless_api_override(config)
    )
    passwordless_override.functions = cast(
        Callable[[BaseRecipeInterface], BaseRecipeInterface],
        _passwordless_function_override(config),
    )

    thirdparty_override = RecipePluginOverride()
    thirdparty_override.apis = cast(
        Callable[[BaseAPIInterface], BaseAPIInterface], _thirdparty_api_override(config)
    )
    thirdparty_override.functions = cast(Callable[[BaseRecipeInterface], BaseRecipeInterface], _thirdparty_function_override())

    accountlinking_override = RecipePluginOverride()
    accountlinking_override.config = _accountlinking_config_override(config)
    accountlinking_override.functions = cast(
        Callable[[BaseRecipeInterface], BaseRecipeInterface], _accountlinking_function_override(config),
    )
    accountlinking_override.recipe_init_required = True

    session_override = RecipePluginOverride()
    session_override.functions = cast(
        Callable[[BaseRecipeInterface], BaseRecipeInterface], _session_function_override(config)
    )
    session_override.recipe_init_required = True

    emailverification_override = RecipePluginOverride()
    emailverification_override.config = _emailverification_config_override(config)
    emailverification_override.apis = cast(
        Callable[[BaseAPIInterface], BaseAPIInterface], _emailverification_api_override()
    )
    emailverification_override.recipe_init_required = True

    multitenancy_override = RecipePluginOverride()
    multitenancy_override.functions = cast(Callable[[BaseRecipeInterface], BaseRecipeInterface], _multitenancy_function_override())

    oauth2provider_override = RecipePluginOverride()
    oauth2provider_override.functions = cast(
        Callable[[BaseRecipeInterface], BaseRecipeInterface],
        _oauth2provider_function_override(config),
    )
    oauth2provider_override.apis = cast(
        Callable[[BaseAPIInterface], BaseAPIInterface], _oauth2provider_api_override()
    )
    oauth2provider_override.recipe_init_required = False

    override_map: OverrideMap = {
        "oauth2provider": oauth2provider_override,
        "passwordless": passwordless_override,
        "thirdparty": thirdparty_override,
        "accountlinking": accountlinking_override,
        "session": session_override,
        "emailverification": emailverification_override,
        "multitenancy": multitenancy_override,
    }

    if config.disable_rownd_user_migration:
        warnings.warn(
            "RowndMigrationPlugin: Rownd user and session migration is disabled.",
            stacklevel=2,
        )

    route_handlers = [
        PluginRouteHandler(
            method="get",
            path=route_base + "/app-config",
            handler=app_config_handler,
            verify_session_options=None,
        ),
        PluginRouteHandler(
            method="post",
            path=route_base + "/guest",
            handler=guest_handler,
            verify_session_options=None,
        ),
        PluginRouteHandler(
            method="post",
            path=plugin_config.api_base_path
            + "/plugin/passwordless-cross-device-confirmation/validate",
            handler=validate_passwordless_confirmation_bypass_handler,
            verify_session_options=None,
        ),
        PluginRouteHandler(
            method="post",
            path=route_base + "/signout",
            handler=signout_handler,
            verify_session_options=checked_session_required,
        ),
        PluginRouteHandler(
            method="get",
            path=route_base + "/user",
            handler=get_user_handler,
            verify_session_options=rownd_user_session_required,
        ),
        PluginRouteHandler(
            method="get",
            path=route_base + "/user/sign-in-methods",
            handler=list_sign_in_methods_handler,
            verify_session_options=rownd_user_session_required,
        ),
        PluginRouteHandler(
            method="post",
            path=route_base + "/user/sign-in-methods/disconnect",
            handler=disconnect_sign_in_method_handler,
            verify_session_options=rownd_user_session_required,
        ),
        PluginRouteHandler(
            method="put",
            path=route_base + "/user",
            handler=update_user_handler,
            verify_session_options=rownd_user_session_required,
        ),
        PluginRouteHandler(
            method="delete",
            path=route_base + "/user",
            handler=delete_user_handler,
            verify_session_options=rownd_user_session_required,
        ),
        PluginRouteHandler(
            method="get",
            path=route_base + "/user/meta",
            handler=get_user_meta_handler,
            verify_session_options=rownd_user_session_required,
        ),
        PluginRouteHandler(
            method="put",
            path=route_base + "/user/meta",
            handler=update_user_meta_handler,
            verify_session_options=rownd_user_session_required,
        ),
        PluginRouteHandler(
            method="get",
            path=route_base + "/user/field",
            handler=get_user_field_handler,
            verify_session_options=rownd_user_session_required,
        ),
        PluginRouteHandler(
            method="put",
            path=route_base + "/user/field",
            handler=update_user_field_handler,
            verify_session_options=rownd_user_session_required,
        ),
    ]
    if not config.disable_rownd_user_migration:
        route_handlers.extend(
            [
                PluginRouteHandler(
                    method="post",
                    path=route_base + "/migrate",
                    handler=migrate_handler,
                    verify_session_options=None,
                ),
                PluginRouteHandler(
                    method="post",
                    path=plugin_config.api_base_path + "/plugin/migrate-session",
                    handler=migrate_handler,
                    verify_session_options=None,
                ),
            ]
        )

    return SuperTokensPlugin(
        id=PLUGIN_ID,
        version=PLUGIN_VERSION,
        compatible_sdk_versions=PLUGIN_SDK_VERSION,
        override_map=override_map,
        route_handlers=lambda config, all_plugins, sdk_version: (
            PluginRouteHandlerFunctionOkResponse(route_handlers=route_handlers)
        ),
    )


def _without_email_verification_claim_validator(
    global_claim_validators: list[Any], session: SessionContainer, user_context: UserContext
) -> list[Any]:
    return [
        validator
        for validator in global_claim_validators
        if getattr(getattr(validator, "claim", None), "key", None) != EmailVerificationClaim.key
    ]


def _oauth2provider_function_override(config: RowndPluginConfig):
    def override(original: OAuth2ProviderRecipeInterface) -> OAuth2ProviderRecipeInterface:
        original_get_requested_scopes = original.get_requested_scopes
        original_build_access_token_payload = original.build_access_token_payload
        original_build_id_token_payload = original.build_id_token_payload
        original_build_user_info = original.build_user_info

        async def get_requested_scopes(
            recipe_user_id: Optional[RecipeUserId],
            session_handle: Optional[str],
            scope_param: list[str],
            client_id: str,
            user_context: UserContext,
        ) -> list[str]:
            scopes = await original_get_requested_scopes(
                recipe_user_id,
                session_handle,
                scope_param,
                client_id,
                user_context,
            )
            return normalize_rownd_oauth_scopes(scopes)

        async def build_access_token_payload(
            user: Optional[User],
            client: Any,
            session_handle: Optional[str],
            scopes: list[str],
            user_context: UserContext,
        ) -> dict[str, Any]:
            payload = await original_build_access_token_payload(
                user,
                client,
                session_handle,
                scopes,
                user_context,
            )
            session_info = (
                await session_asyncio.get_session_information(session_handle, user_context)
                if session_handle is not None else None
            )
            return await build_rownd_oauth_payload(
                config, user, scopes, payload,
                session_info.tenant_id if session_info is not None else None, user_context,
            )

        async def build_id_token_payload(
            user: Optional[User],
            client: Any,
            session_handle: Optional[str],
            scopes: list[str],
            user_context: UserContext,
        ) -> dict[str, Any]:
            payload = await original_build_id_token_payload(
                user,
                client,
                session_handle,
                scopes,
                user_context,
            )
            session_info = (
                await session_asyncio.get_session_information(session_handle, user_context)
                if session_handle is not None else None
            )
            return await build_rownd_oauth_payload(
                config, user, scopes, payload,
                session_info.tenant_id if session_info is not None else None, user_context,
            )

        async def build_user_info(
            user: User,
            access_token_payload: dict[str, Any],
            scopes: list[str],
            tenant_id: str,
            user_context: UserContext,
        ) -> dict[str, Any]:
            payload = await original_build_user_info(
                user,
                access_token_payload,
                scopes,
                tenant_id,
                user_context,
            )
            return await build_rownd_oauth_user_info(
                user, access_token_payload, scopes, payload, tenant_id, user_context
            )

        original.get_requested_scopes = get_requested_scopes
        original.build_access_token_payload = build_access_token_payload
        original.build_id_token_payload = build_id_token_payload
        original.build_user_info = build_user_info
        return original

    return override


def _oauth2provider_api_override():
    def override(original: OAuth2ProviderAPIInterface) -> OAuth2ProviderAPIInterface:
        original_auth_get = original.auth_get
        original_token_post = original.token_post

        async def auth_get(
            params: Any,
            cookie: Optional[str],
            session: Optional[SessionContainer],
            should_try_refresh: bool,
            options: Any,
            user_context: UserContext,
        ):
            if isinstance(params, dict):
                audience = apply_rownd_oauth_resource_params(params)
            else:
                audience = None
            operation_context = create_derived_user_context(
                user_context, {"rowndOAuthAudience": audience}
            )
            return await original_auth_get(
                params,
                cookie,
                session,
                should_try_refresh,
                options,
                operation_context,
            )

        async def token_post(
            authorization_header: Optional[str],
            body: Any,
            options: Any,
            user_context: UserContext,
        ):
            if isinstance(body, dict):
                audience = apply_rownd_oauth_resource_params(body)
            else:
                audience = None
            operation_context = create_derived_user_context(
                user_context, {"rowndOAuthAudience": audience}
            )
            return await original_token_post(authorization_header, body, options, operation_context)

        original.auth_get = auth_get
        original.token_post = token_post
        return original

    return override


def _passwordless_config_override(config: RowndPluginConfig):
    def override(original_config: PasswordlessOverrideableConfig) -> PasswordlessOverrideableConfig:
        original_email_delivery = original_config.email_delivery
        original_sms_delivery = original_config.sms_delivery

        def email_override(
            original: EmailDeliveryInterface[PasswordlessLoginEmailTemplateVars],
        ) -> EmailDeliveryInterface[PasswordlessLoginEmailTemplateVars]:
            implementation = (
                original_email_delivery.override(original)
                if original_email_delivery and original_email_delivery.override
                else original
            )
            return RowndEmailDeliveryOverride(
                implementation, config, "url_with_link_code", "account/login"
            )

        def sms_override(
            original: SMSDeliveryInterface[PasswordlessLoginSMSTemplateVars],
        ) -> SMSDeliveryInterface[PasswordlessLoginSMSTemplateVars]:
            implementation = (
                original_sms_delivery.override(original)
                if original_sms_delivery and original_sms_delivery.override
                else original
            )
            return RowndSMSDeliveryOverride(implementation, config)

        original_config.email_delivery = EmailDeliveryConfig(
            service=original_email_delivery.service if original_email_delivery else None,
            override=email_override,
        )
        original_config.sms_delivery = SMSDeliveryConfig(
            service=original_sms_delivery.service if original_sms_delivery else None,
            override=sms_override,
        )
        return original_config

    return override


def _passwordless_api_override(config: RowndPluginConfig):
    def override(original: PasswordlessAPIInterface) -> PasswordlessAPIInterface:
        original_create_code_post = original.create_code_post
        original_consume_code_post = original.consume_code_post
        original_resend_code_post = getattr(original, "resend_code_post", None)

        def apply_rownd_passwordless_request_context(
            api_options: PasswordlessAPIOptions,
            user_context: UserContext,
        ) -> UserContext:
            app_variant_id = get_requested_app_variant_id_from_request(api_options.request)
            assert_app_variant_is_configured(config, app_variant_id)
            request_context = {
                "rowndAppVariantId": app_variant_id,
                "rowndDisplayContext": get_requested_display_context_from_request(
                    api_options.request
                ),
                "rowndRedirectToPath": get_requested_redirect_to_path_from_request(
                    api_options.request
                ),
                "rowndClientDomain": get_requested_client_domain_from_request(api_options.request),
                "rowndOAuthLoginChallenge": get_requested_oauth_login_challenge_from_request(
                    api_options.request
                ),
            }
            return create_derived_user_context(user_context, request_context)

        async def create_code_post(
            email: Optional[str],
            phone_number: Optional[str],
            session: Optional[SessionContainer],
            should_try_linking_with_session_user: Optional[bool],
            tenant_id: str,
            api_options: PasswordlessAPIOptions,
            user_context: UserContext,
        ):
            context = apply_rownd_passwordless_request_context(api_options, user_context)
            if email is not None:
                try:
                    authorization = await supertokens_repository.authorize_passwordless_email(
                        tenant_id,
                        email,
                        context,
                        expected_owner_user_id=(
                            session.get_user_id(context) if session is not None else None
                        ),
                    )
                except Exception:
                    authorization = None
                    _log_passwordless_authorization_diagnostic(
                        config, "create", failure_code="classification_exception"
                    )
                else:
                    _log_passwordless_authorization_diagnostic(config, "create", authorization)
                if config.email_change.get("retirement_mode", "enforce") in {
                    "guard",
                    "enforce",
                } and (authorization is None or not authorization.allowed):
                    return GeneralErrorResponse("Passwordless request could not be completed")
            return await original_create_code_post(
                email,
                phone_number,
                session,
                should_try_linking_with_session_user,
                tenant_id,
                api_options,
                context,
            )

        async def resend_code_post(
            device_id: str,
            pre_auth_session_id: str,
            session: Optional[SessionContainer],
            should_try_linking_with_session_user: Optional[bool],
            tenant_id: str,
            api_options: PasswordlessAPIOptions,
            user_context: UserContext,
        ):
            if original_resend_code_post is None:
                raise RuntimeError("Passwordless resend_code_post is unavailable")
            context = apply_rownd_passwordless_request_context(api_options, user_context)
            try:
                stored_email = await supertokens_repository.resolve_passwordless_device_email(
                    tenant_id, pre_auth_session_id, context, device_id
                )
            except Exception:
                stored_email = None
                _log_passwordless_authorization_diagnostic(
                    config, "resend", failure_code="email_resolution_exception"
                )
            else:
                if stored_email is None:
                    _log_passwordless_authorization_diagnostic(
                        config, "resend", failure_code="email_resolution_failed"
                    )
            guard_mode = config.email_change.get("retirement_mode", "enforce") in {
                "guard",
                "enforce",
            }
            if guard_mode and stored_email is None:
                return ResendCodePostRestartFlowError()
            if stored_email:
                try:
                    authorization = await supertokens_repository.authorize_passwordless_email(
                        tenant_id,
                        stored_email,
                        context,
                        expected_owner_user_id=(
                            session.get_user_id(context) if session is not None else None
                        ),
                    )
                except Exception:
                    authorization = None
                    _log_passwordless_authorization_diagnostic(
                        config, "resend", failure_code="classification_exception"
                    )
                else:
                    _log_passwordless_authorization_diagnostic(config, "resend", authorization)
                if guard_mode and (authorization is None or not authorization.allowed):
                    if authorization is not None and authorization.state.value == "RETIRED":
                        try:
                            await passwordless_asyncio.revoke_all_codes(
                                tenant_id, email=stored_email, user_context=context
                            )
                        except Exception:
                            pass
                    return ResendCodePostRestartFlowError()
            return await original_resend_code_post(
                device_id,
                pre_auth_session_id,
                session,
                should_try_linking_with_session_user,
                tenant_id,
                api_options,
                context,
            )

        async def consume_code_post_with_checks(
            request_config: RowndPluginConfig,
            pre_auth_session_id: str,
            user_input_code: Optional[str],
            device_id: Optional[str],
            link_code: Optional[str],
            session: Optional[SessionContainer],
            should_try_linking_with_session_user: Optional[bool],
            tenant_id: str,
            api_options: PasswordlessAPIOptions,
            user_context: UserContext,
        ):
            context = user_context
            app_variant_id = get_requested_app_variant_id_from_request(api_options.request)
            context.pop("rowndPasswordlessConsumePostcheck", None)
            result = await original_consume_code_post(
                pre_auth_session_id,
                user_input_code,
                device_id,
                link_code,
                session,
                should_try_linking_with_session_user,
                tenant_id,
                api_options,
                context,
            )
            if getattr(result, "status", None) == "OK":
                user_snapshot = getattr(result, "user", None)
                user_id = getattr(user_snapshot, "id", None)
                returned_session = getattr(result, "session", None)
                validated_sdk_metadata = None
                if request_config.email_change.get("retirement_mode", "enforce") in {"guard", "enforce"}:
                    marker = context.get("rowndPasswordlessConsumePostcheck")
                    marker_valid = (
                        isinstance(user_id, str)
                        and isinstance(returned_session, SessionContainer)
                        and isinstance(marker, _PasswordlessConsumePostcheck)
                        and isinstance(marker.owner_user_id, str)
                        and bool(marker.owner_user_id)
                        and isinstance(marker.recipe_user_id, str)
                        and bool(marker.recipe_user_id)
                        and isinstance(marker.tenant_id, str)
                        and bool(marker.tenant_id)
                        and marker.tenant_id == tenant_id
                    )
                    if marker_valid:
                        checked_marker = cast(_PasswordlessConsumePostcheck, marker)
                        checked_session = cast(SessionContainer, returned_session)
                        checked_user_id = cast(str, user_id)
                        try:
                            retains_session = (
                                request_config.email_change.get("retirement_mode", "enforce") == "enforce"
                                and session is not None
                                and checked_session.get_handle(context)
                                == session.get_handle(context)
                            )
                            marker_valid = (
                                checked_session.get_tenant_id(context) == checked_marker.tenant_id
                                and (
                                    checked_session.get_recipe_user_id(context).get_as_string()
                                    == checked_marker.recipe_user_id
                                    or retains_session
                                )
                                and await supertokens_repository.sdk_user_id_matches_internal_target(
                                    checked_user_id, checked_marker.owner_user_id, context
                                )
                            )
                            if marker_valid:
                                session_user_id = checked_session.get_user_id(context)
                                marker_valid = (
                                    isinstance(session_user_id, str)
                                    and bool(session_user_id)
                                    and await supertokens_repository.sdk_user_id_matches_internal_target(
                                        session_user_id, checked_marker.owner_user_id, context
                                    )
                                )
                            if marker_valid and checked_marker.email is not None:
                                # Recheck after session creation: a concurrent promotion may
                                # have committed between the recipe check and token minting.
                                issuance = (
                                    get_operation(context, PASSWORDLESS_ISSUANCE, PasswordlessIssuance)
                                    if request_config.metadata_mode == "canonical" and app_variant_id else None
                                )
                                if issuance:
                                    issuance.inspections = None
                                authorization = (
                                    await supertokens_repository.authorize_passwordless_email(
                                        tenant_id,
                                        checked_marker.email,
                                        context,
                                        checked_marker.recipe_user_id,
                                        checked_marker.owner_user_id,
                                    )
                                )
                                marker_valid = authorization.allowed
                                if marker_valid and issuance and issuance.inspections:
                                    validated = issuance.inspections.get(checked_user_id)
                                    if validated:
                                        validated_sdk_metadata = validated["sdk_metadata"]
                        except Exception:
                            marker_valid = False
                    if not marker_valid:
                        response_mutators = getattr(returned_session, "response_mutators", None)
                        mutator_count = (
                            len(response_mutators) if isinstance(response_mutators, list) else 0
                        )
                        cleanup = (
                            await _revoke_and_clear_returned_session(
                                request_config, returned_session, context
                            )
                            if returned_session is not None
                            else _PasswordlessSessionCleanup("unknown", False)
                        )
                        if cleanup.revocation == "unknown" or not cleanup.clear_queued:
                            if isinstance(user_id, str):
                                try:
                                    revoked_handles = (
                                        await session_asyncio.revoke_all_sessions_for_user(
                                            user_id, True, tenant_id, context
                                        )
                                    )
                                except Exception:
                                    log_warning(
                                        request_config,
                                        "Passwordless consume session cleanup: "
                                        "code=account_revoke_failed",
                                    )
                                else:
                                    if not revoked_handles:
                                        log_warning(
                                            request_config,
                                            "Passwordless consume session cleanup: "
                                            "code=account_revoke_unconfirmed",
                                        )
                            else:
                                log_warning(
                                    request_config,
                                    "Passwordless consume session cleanup: "
                                    "code=account_revoke_unavailable",
                                )
                        response_mutators = getattr(returned_session, "response_mutators", None)
                        if not cleanup.clear_queued and (
                            mutator_count > 0
                            or (isinstance(response_mutators, list) and len(response_mutators) > 0)
                        ):
                            raise RuntimeError(
                                "Passwordless consume session cleanup failed"
                            ) from None
                        return ConsumeCodePostRestartFlowError()
                if isinstance(user_id, str):
                    await record_rownd_app_variant_for_user(
                        request_config, user_id, app_variant_id, context,
                        user_snapshot=user_snapshot, tenant_id=tenant_id,
                        validated_sdk_metadata=validated_sdk_metadata,
                    )
                    if returned_session is not None:
                        async def inspect_policy(presence: PolicyPresence) -> None:
                            issuance = get_operation(context, PASSWORDLESS_ISSUANCE, PasswordlessIssuance)
                            actual_recipe = returned_session.get_recipe_user_id(context)
                            gate, _ = await check_sign_in_method_authentication(
                                user_id, actual_recipe, tenant_id, context, presence=presence,
                                previous=issuance.policy_gate if issuance else None,
                            )
                            if issuance and issuance.consumed and issuance.consumed.recipe_user_id != actual_recipe.get_as_string():
                                await check_sign_in_method_authentication(
                                    user_id, RecipeUserId(issuance.consumed.recipe_user_id), tenant_id,
                                    context, presence=presence, previous=gate,
                                )

                        await _refresh_rownd_session_claims_or_revoke(
                            request_config, returned_session, user_id, app_variant_id, context, True,
                            user_snapshot=user_snapshot, inspect_policy=inspect_policy,
                        )
            return result

        async def consume_code_post(
            pre_auth_session_id: str,
            user_input_code: Optional[str],
            device_id: Optional[str],
            link_code: Optional[str],
            session: Optional[SessionContainer],
            should_try_linking_with_session_user: Optional[bool],
            tenant_id: str,
            api_options: PasswordlessAPIOptions,
            user_context: UserContext,
        ):
            request_config = await rownd_config.resolve_plugin_config_snapshot(
                config, tenant_id, api_options.request, user_context,
            )
            app_variant_id = get_requested_app_variant_id_from_request(api_options.request)
            assert_app_variant_is_configured(request_config, app_variant_id)
            issuance = PasswordlessIssuance()
            context = create_derived_user_context(user_context, {
                "rowndAppVariantId": app_variant_id, PASSWORDLESS_ISSUANCE: issuance,
            })
            if should_try_linking_with_session_user is False:
                session = None
            if session is not None:
                try:
                    email = await supertokens_repository.resolve_passwordless_device_email(
                        tenant_id, pre_auth_session_id, context, device_id,
                    )
                    if email:
                        issuance.inspections = await supertokens_repository.inspect_passwordless_authentication_candidates(
                            tenant_id, email, context,
                        )
                except Exception:
                    api_options.request.set_session_as_none()
                    return GeneralErrorResponse("Unable to complete passwordless authentication.")
            session_owner = (issuance.inspections or {}).get(session.get_user_id(context)) if session is not None else None
            if session is not None and session_owner is not None:
                try:
                    gate, _ = await check_sign_in_method_authentication(
                        session.get_user_id(context), session.get_recipe_user_id(context), tenant_id, context,
                        presence=session_owner,
                    )
                    if gate.policy and not await session_asyncio.get_session_information(session.get_handle(context), context):
                        if should_try_linking_with_session_user is True:
                            api_options.request.set_session_as_none()
                            raise UnauthorisedError("Session was revoked", True)
                        session = None
                except DisconnectedSignInMethodError as error:
                    if should_try_linking_with_session_user is True or error.code != "SIGN_IN_METHOD_DISCONNECTED":
                        log_policy_event("rownd_disconnect_auth_denied", error.code, "passwordless_existing_session", error.owner_id)
                        api_options.request.set_session_as_none()
                        return SignInUpPostNotAllowedResponse(error.code)
                    session = None
            if session is None:
                api_options.request.set_session_as_none()
            issuance.linking_session = session
            buffered = BufferedAuthenticationResponse(api_options.response)
            options = copy(api_options)
            options.response = buffered
            try:
                with rownd_config.bind_request_config(request_config, tenant_id):
                    result = await consume_code_post_with_checks(
                        request_config, pre_auth_session_id, user_input_code, device_id, link_code, session,
                        should_try_linking_with_session_user, tenant_id, options, context,
                    )
                if getattr(result, "status", None) == "OK":
                    returned_session = getattr(result, "session", None)
                    if issuance.session and (
                        returned_session is None or returned_session.get_handle(context) != issuance.session.get_handle(context)
                    ):
                        sessions = [issuance.session, returned_session] if returned_session is not None else [issuance.session]
                        await _revoke_unpublished_sessions(sessions, session, context, _detach_unpublished_session(api_options.request))
                        return ConsumeCodePostRestartFlowError()
                    buffered.publish()
                else:
                    await _revoke_unpublished_sessions(
                        [issuance.session] if issuance.session else [], session, context, _detach_unpublished_session(api_options.request),
                    )
                return result
            except asyncio.CancelledError:
                _cleanup_cancelled_authentication([issuance.session] if issuance.session else [], session, context, api_options.request)
                raise
            except Exception as error:
                await _revoke_unpublished_sessions(
                    [issuance.session] if issuance.session else [], session, context, _detach_unpublished_session(api_options.request),
                )
                if isinstance(error, DisconnectedSignInMethodError):
                    log_policy_event("rownd_disconnect_auth_denied", error.code, "passwordless", error.owner_id)
                    return SignInUpPostNotAllowedResponse(error.code)
                raise

        original.create_code_post = create_code_post
        original.resend_code_post = resend_code_post
        original.consume_code_post = consume_code_post
        return original

    return override


def _passwordless_function_override(config: RowndPluginConfig):
    def override(original: PasswordlessRecipeInterface) -> PasswordlessRecipeInterface:
        original_consume_code = original.consume_code

        async def consume_code(
            pre_auth_session_id: str,
            user_input_code: Optional[str],
            device_id: Optional[str],
            link_code: Optional[str],
            session: Optional[SessionContainer],
            should_try_linking_with_session_user: Optional[bool],
            tenant_id: str,
            user_context: UserContext,
        ):
            issuance = get_operation(user_context, PASSWORDLESS_ISSUANCE, PasswordlessIssuance)
            recipe_context = (
                create_derived_user_context(user_context, {PASSWORDLESS_LINK_CANDIDATE: issuance})
                if issuance else user_context
            )
            guard_mode = config.email_change.get("retirement_mode", "enforce") in {
                "guard",
                "enforce",
            }
            user_context.pop("rowndPasswordlessConsumePostcheck", None)
            try:
                stored_email = await supertokens_repository.resolve_passwordless_device_email(
                    tenant_id, pre_auth_session_id, user_context, device_id
                )
            except Exception:
                _log_passwordless_authorization_diagnostic(
                    config, "consume", failure_code="email_resolution_exception"
                )
                if guard_mode:
                    return ConsumeCodeRestartFlowError()
                return await original_consume_code(
                    pre_auth_session_id,
                    user_input_code,
                    device_id,
                    link_code,
                    session,
                    should_try_linking_with_session_user,
                    tenant_id,
                    recipe_context,
                )
            if not guard_mode:
                if stored_email is None:
                    _log_passwordless_authorization_diagnostic(
                        config, "consume", failure_code="email_resolution_failed"
                    )
                if stored_email:
                    try:
                        authorization = await supertokens_repository.authorize_passwordless_email(
                            tenant_id, stored_email, user_context
                        )
                    except Exception:
                        _log_passwordless_authorization_diagnostic(
                            config, "consume", failure_code="classification_exception"
                        )
                    else:
                        _log_passwordless_authorization_diagnostic(
                            config, "consume", authorization
                        )
                result = await original_consume_code(
                    pre_auth_session_id,
                    user_input_code,
                    device_id,
                    link_code,
                    session,
                    should_try_linking_with_session_user,
                    tenant_id,
                    recipe_context,
                )
                issuance = get_operation(user_context, PASSWORDLESS_ISSUANCE, PasswordlessIssuance)
                if issuance and isinstance(result, ConsumeCodeOkResult) and result.consumed_device.email:
                    issuance.consumed = PasswordlessAuthentication(
                        result.recipe_user_id.get_as_string(), result.consumed_device.email, get_timestamp_ms(),
                    )
                return result
            if stored_email is None:
                return ConsumeCodeRestartFlowError()
            if (
                stored_email
                and session is None
                and is_verified_email_change_destination(tenant_id, stored_email)
            ):
                return await original_consume_code(
                    pre_auth_session_id,
                    user_input_code,
                    device_id,
                    link_code,
                    session,
                    should_try_linking_with_session_user,
                    tenant_id,
                    recipe_context,
                )
            if not stored_email:
                result = await original_consume_code(
                    pre_auth_session_id,
                    user_input_code,
                    device_id,
                    link_code,
                    session,
                    should_try_linking_with_session_user,
                    tenant_id,
                    recipe_context,
                )
                if isinstance(result, ConsumeCodeOkResult):
                    user_context["rowndPasswordlessConsumePostcheck"] = (
                        _PasswordlessConsumePostcheck(
                            result.user.id, result.recipe_user_id.get_as_string(), tenant_id
                        )
                    )
                return result
            try:
                before = await supertokens_repository.authorize_passwordless_email(
                    tenant_id, stored_email, user_context
                )
            except Exception:
                return ConsumeCodeRestartFlowError()
            if not before.allowed:
                return ConsumeCodeRestartFlowError()
            try:
                result = await original_consume_code(
                    pre_auth_session_id,
                    user_input_code,
                    device_id,
                    link_code,
                    session,
                    should_try_linking_with_session_user,
                    tenant_id,
                    recipe_context,
                )
            except Exception:
                raise
            if not isinstance(result, ConsumeCodeOkResult):
                return result
            try:
                after = await supertokens_repository.authorize_passwordless_email(
                    tenant_id,
                    stored_email,
                    user_context,
                    result.recipe_user_id.get_as_string(),
                    before.owner_user_id,
                )
            except Exception:
                return ConsumeCodeRestartFlowError()
            if not after.allowed:
                return ConsumeCodeRestartFlowError()
            user_context["rowndPasswordlessConsumePostcheck"] = _PasswordlessConsumePostcheck(
                cast(str, after.owner_user_id),
                result.recipe_user_id.get_as_string(),
                tenant_id,
                stored_email,
            )
            issuance = get_operation(user_context, PASSWORDLESS_ISSUANCE, PasswordlessIssuance)
            if issuance and result.consumed_device.email:
                issuance.consumed = PasswordlessAuthentication(
                    result.recipe_user_id.get_as_string(), result.consumed_device.email, get_timestamp_ms(),
                )
            return result

        original.consume_code = consume_code
        return original

    return override


async def _assert_thirdparty_identity_allowed(
    identity: tuple[str, str, str], session: Optional[SessionContainer],
    context: UserContext,
) -> None:
    if not real_provider(identity[1]):
        return
    await assert_sign_in_identity_not_indexed(*identity, context)
    if session is not None:
        owner_id = session.get_user_id(context)
        gate = await read_policy_gate(owner_id, context)
        if gate.policy:
            assert_identity_allowed_by_owner(*identity, gate.policy, gate.owner.id)


def _thirdparty_function_override():
    def override(original: ThirdPartyRecipeInterface) -> ThirdPartyRecipeInterface:
        original_sign_in_up = original.sign_in_up

        async def sign_in_up(
            third_party_id: str,
            third_party_user_id: str,
            email: str,
            is_verified: bool,
            oauth_tokens: UserContext,
            raw_user_info_from_provider: RawUserInfoFromProvider,
            session: Optional[SessionContainer],
            should_try_linking_with_session_user: Optional[bool],
            tenant_id: str,
            user_context: UserContext,
        ):
            operation = get_operation(user_context, THIRD_PARTY_AUTHENTICATION, ThirdPartyOperation)
            identity = (tenant_id, third_party_id, third_party_user_id)
            try:
                covered = reconnect_covers(user_context, identity=identity)
                if reconnect_authorization(user_context) and not reconnect_covers(
                    user_context, identity=identity, primary_id=session.get_user_id(user_context) if session else None,
                ):
                    reconnect_failure(CONFLICT)
                if not covered:
                    await _assert_thirdparty_identity_allowed(identity, session, user_context)
                if operation is not None:
                    operation.checked_identity = identity
                    if operation.actual is not None:
                        raise RowndSignInMethodError(
                            "SIGN_IN_METHOD_AUTHENTICATION_UNPROVEN", 403, "The authenticated sign-in method changed.",
                        )
                result = await original_sign_in_up(
                    third_party_id, third_party_user_id, email, is_verified, oauth_tokens,
                    raw_user_info_from_provider, session, should_try_linking_with_session_user,
                    tenant_id, user_context,
                )
                if covered and isinstance(result, LinkingToSessionUserFailedError):
                    # The Python API's SDK error map omits INPUT_USER_IS_NOT_A_PRIMARY_USER.
                    return SignInUpNotAllowed(CONFLICT)
                if isinstance(result, SignInUpOkResult):
                    if covered:
                        record_reconnect_link(result.user, result.recipe_user_id.get_as_string(), user_context)
                    elif result.created_new_recipe_user:
                        await assert_sign_in_identity_not_indexed(*identity, user_context)
                    if operation is None:
                        await check_sign_in_method_authentication(
                            result.user.id, result.recipe_user_id, tenant_id, user_context, user=result.user,
                        )
                    else:
                        operation.actual = ThirdPartyAuthentication(result.user, result.recipe_user_id, *identity)
                return result
            except DisconnectedSignInMethodError as error:
                if reconnect_authorization(user_context):
                    raise
                log_policy_event("rownd_disconnect_auth_denied", error.code, "thirdparty", error.owner_id)
                return SignInUpNotAllowed(error.code)
            finally:
                if operation:
                    operation.checked_identity = None
                    operation.automatic_link = None
                    operation.standalone_candidate = None

        original.sign_in_up = sign_in_up
        return original

    return override


def _thirdparty_api_override(config: RowndPluginConfig):
    def override(original: ThirdPartyAPIInterface) -> ThirdPartyAPIInterface:
        original_sign_in_up_post = original.sign_in_up_post

        async def sign_in_up_post(
            provider: Provider,
            redirect_uri_info: Optional[RedirectUriInfo],
            oauth_tokens: Optional[UserContext],
            session: Optional[SessionContainer],
            should_try_linking_with_session_user: Optional[bool],
            tenant_id: str,
            api_options: ThirdPartyAPIOptions,
            user_context: UserContext,
        ):
            app_variant_id = get_requested_app_variant_id_from_request(api_options.request)
            request_config = await rownd_config.resolve_plugin_config_snapshot(
                config, tenant_id, api_options.request, user_context,
            )
            assert_app_variant_is_configured(request_config, app_variant_id)
            with rownd_config.bind_request_config(request_config, tenant_id):
                return await sign_in_up_with_checks(
                    request_config, app_variant_id, provider, redirect_uri_info, oauth_tokens, session,
                    should_try_linking_with_session_user, tenant_id, api_options, user_context,
                )

        async def sign_in_up_with_checks(
            request_config: RowndPluginConfig,
            app_variant_id: Optional[str],
            provider: Provider,
            redirect_uri_info: Optional[RedirectUriInfo],
            oauth_tokens: Optional[UserContext],
            session: Optional[SessionContainer],
            should_try_linking_with_session_user: Optional[bool],
            tenant_id: str,
            api_options: ThirdPartyAPIOptions,
            user_context: UserContext,
        ):
            operation = ThirdPartyOperation()
            context = create_derived_user_context(user_context, {
                "rowndAppVariantId": app_variant_id, THIRD_PARTY_AUTHENTICATION: operation,
            })
            body = await api_options.request.json()
            marker = read_reconnect_marker(body)
            attempt = ReconnectAttempt.start(tenant_id, provider.id) if marker is not None else None
            if attempt is not None:
                reason = (
                    INVALID_REQUEST if marker == "invalid" or session is None
                    or should_try_linking_with_session_user is not True or provider.provider_type != "oauth2"
                    else UNAVAILABLE if not connected_sign_in_methods_are_available(request_config) else None
                )
                if reason:
                    attempt.denied(reason)
                    return SignInUpNotAllowed(reason)
                client_type = body.get("clientType") if isinstance(body, dict) else None
                # The SDK chooses the initial provider before learning the session tenant.
                try:
                    resolved_provider = await api_options.recipe_implementation.get_provider(
                        provider.id, client_type if isinstance(client_type, str) else None, tenant_id, context,
                    )
                except Exception:
                    resolved_provider = None
                if resolved_provider is None or resolved_provider.provider_type != "oauth2":
                    attempt.denied(INVALID_REQUEST)
                    return SignInUpNotAllowed(INVALID_REQUEST)
                provider = resolved_provider

            verified_identity: Optional[ReconnectIdentity] = None
            checking_final_state = False
            buffered = BufferedAuthenticationResponse(api_options.response)
            options = copy(api_options)
            options.response = buffered
            try:
                wrapped = with_apple_jwks_retry(provider, request_config)
                if attempt or (
                    session is not None and should_try_linking_with_session_user is not False
                    and real_provider(provider.id) and provider.provider_type == "oauth2"
                ):
                    wrapped = copy(wrapped)
                    original_get_user_info = wrapped.get_user_info

                    async def get_user_info(oauth_tokens: UserContext, user_context: UserContext) -> UserInfo:
                        nonlocal verified_identity
                        info = await original_get_user_info(oauth_tokens, user_context)
                        identity = (tenant_id, provider.id, info.third_party_user_id)
                        # The SDK can reject linking during preflight, before sign_in_up runs.
                        if attempt and isinstance(marker, ReconnectMarker):
                            await authorize_reconnect(
                                session, should_try_linking_with_session_user, identity, marker,
                                request_config, app_variant_id, context, attempt,
                            )
                            verified_identity = identity
                        else:
                            await assert_sign_in_identity_not_indexed(*identity, user_context)
                        return info

                    wrapped.get_user_info = get_user_info
                result = await original_sign_in_up_post(
                    wrapped, redirect_uri_info, oauth_tokens, session,
                    should_try_linking_with_session_user, tenant_id, options, context,
                )
                if isinstance(result, SignInUpPostOkResult):
                    user_snapshot = result.user
                    user_id = user_snapshot.id
                    returned_session = result.session
                    operation.sessions.append(returned_session)
                    actual = operation.actual
                    reconnect = reconnect_authorization(context)
                    if attempt and (not reconnect or not actual or not session
                                    or returned_session.get_handle(context) != session.get_handle(context)):
                        reconnect_failure(INCOMPLETE)
                    anonymous_provider = provider.id in (INSTANT_AUTH_METHOD_ID, GUEST_AUTH_METHOD_ID)
                    if (actual is None and not anonymous_provider) or (actual is not None and (
                        actual.tenant_id != tenant_id or actual.provider_id != provider.id
                        or actual.user.id != user_id or returned_session.get_user_id(context) != user_id
                        or returned_session.get_tenant_id(context) != tenant_id
                    )):
                        raise RowndSignInMethodError(
                            "SIGN_IN_METHOD_AUTHENTICATION_UNPROVEN", 403, "The authenticated sign-in method changed.",
                        )
                    if reconnect and actual and session:
                        await finish_reconnect(
                            session, request_config, app_variant_id, context, actual.recipe_user_id.get_as_string(),
                        )
                        checking_final_state = True
                    await record_rownd_app_variant_for_user(
                        request_config, user_id, app_variant_id, context,
                        user_snapshot=user_snapshot, tenant_id=tenant_id,
                    )

                    async def inspect_policy(presence: PolicyPresence) -> None:
                        if actual is None:
                            return
                        gate, method = await check_sign_in_method_authentication(
                            user_id, actual.recipe_user_id, tenant_id, context,
                            presence=presence, previous=operation.policy_gate,
                        )
                        if method and (
                            method.recipe_id != "thirdparty" or method.third_party is None
                            or method.third_party.id != actual.provider_id
                            or method.third_party.user_id != actual.provider_user_id
                        ):
                            raise RowndSignInMethodError(
                                "SIGN_IN_METHOD_AUTHENTICATION_UNPROVEN", 403, "The authenticated sign-in method changed.",
                            )
                        session_recipe = returned_session.get_recipe_user_id(context)
                        if session_recipe.get_as_string() != actual.recipe_user_id.get_as_string():
                            await check_sign_in_method_authentication(
                                user_id, session_recipe, tenant_id, context, presence=presence, previous=gate,
                            )

                    await refresh_rownd_session_claims(
                        request_config, returned_session, user_id, app_variant_id, context, real_provider(provider.id),
                        user_snapshot=user_snapshot, inspect_policy=inspect_policy,
                    )
                    if reconnect:
                        reconnect.attempt.log("rownd_reconnect_completed", "verify", "OK")
                    buffered.publish()
                else:
                    if verified_identity:
                        await cleanup_failed_reconnect(verified_identity, context)
                    if attempt and isinstance(result, SignInUpNotAllowed):
                        reconnect = reconnect_authorization(context)
                        (reconnect.attempt if reconnect else attempt).failed("link", CONFLICT)
                        result = SignInUpNotAllowed(CONFLICT)
                    await _revoke_unpublished_sessions(operation.sessions, session, context, _detach_unpublished_session(api_options.request))
                return result
            except asyncio.CancelledError:
                _cleanup_cancelled_authentication(operation.sessions, session, context, api_options.request)
                raise
            except Exception as error:
                await _revoke_unpublished_sessions(operation.sessions, session, context, _detach_unpublished_session(api_options.request))
                if attempt:
                    if verified_identity and not checking_final_state:
                        await cleanup_failed_reconnect(verified_identity, context)
                    if checking_final_state:
                        reconnect = reconnect_authorization(context)
                        (reconnect.attempt if reconnect else attempt).failed("verify", INCOMPLETE)
                        return SignInUpNotAllowed(INCOMPLETE)
                    reason = reconnect_failure_reason(error)
                    if reason:
                        return SignInUpNotAllowed(reason)
                if isinstance(error, DisconnectedSignInMethodError):
                    log_policy_event("rownd_disconnect_auth_denied", error.code, "thirdparty_post", error.owner_id)
                    return SignInUpNotAllowed(error.code)
                if isinstance(error, RowndSignInMethodError):
                    return SignInUpNotAllowed(error.error_code)
                raise

        original.sign_in_up_post = sign_in_up_post
        return original

    return override


class _EmailChangeGeneralErrorResponse(GeneralErrorResponse):
    def __init__(self, error: RowndEmailChangeError):
        super().__init__(str(error))
        self.error_code = error.error_code

    def to_json(self) -> dict[str, Any]:
        body = super().to_json()
        if self.error_code is not None:
            body["error_code"] = self.error_code
        return body


async def _assert_native_session_publication(
    user_id: str, recipe_user_id: str, user_context: UserContext,
) -> None:
    from .admin_core import AdministrativeCore
    from .admin_orphan import ORPHAN_KEY
    from .admin_planning import AdministrativePolicyError
    from .admin_publication import PUBLICATION_KEY, read_publication

    # Node native credentials do not depend on completed administrative checkpoints.
    # Only in-flight ID publication can make their otherwise valid binding unsafe.
    store = AdministrativeCore(user_context)
    store.fresh()
    ids = {user_id, recipe_user_id, await store.immutable(user_id), await store.immutable(recipe_user_id)}
    for identifier in ids:
        raw = await store.raw(identifier)
        if read_publication(raw.get(PUBLICATION_KEY)) is not None:
            raise AdministrativePolicyError("Fresh mapping publication is incomplete")
        orphan = raw.get(ORPHAN_KEY)
        if orphan is not None and (not isinstance(orphan, dict) or orphan.get("phase") != "COMPLETE"):
            raise AdministrativePolicyError("Orphan mapping recovery is incomplete")


async def _assert_native_session_binding(
    user_id: str, recipe_user_id: str, tenant_id: str, context: UserContext,
) -> None:
    from .provider_session import assert_provider_session_membership

    # Publication starts a fresh read phase. Membership can reuse its mapping and metadata reads.
    await _assert_native_session_publication(user_id, recipe_user_id, context)
    await assert_provider_session_membership(user_id, recipe_user_id, tenant_id, context)


def _session_function_override(config: RowndPluginConfig):
    def override(original: SessionRecipeInterface) -> SessionRecipeInterface:
        original_create_new_session = original.create_new_session

        async def create_new_session_override(
            user_id: str,
            recipe_user_id: RecipeUserId,
            access_token_payload: Optional[UserContext],
            session_data_in_database: Optional[UserContext],
            disable_anti_csrf: Optional[bool],
            tenant_id: str,
            user_context: UserContext,
        ):
            issuance = get_operation(user_context, PASSWORDLESS_ISSUANCE, PasswordlessIssuance)
            if issuance and issuance.session is not None:
                raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
            request_config = await rownd_config.resolve_plugin_config_snapshot(config, tenant_id, None, user_context)
            with rownd_config.bind_request_config(request_config, tenant_id):
                return await create_new_session_with_config(
                    request_config, issuance, user_id, recipe_user_id, access_token_payload,
                    session_data_in_database, disable_anti_csrf, tenant_id, user_context,
                )

        async def create_new_session_with_config(
            request_config: RowndPluginConfig,
            issuance: Optional[PasswordlessIssuance],
            user_id: str,
            recipe_user_id: RecipeUserId,
            access_token_payload: Optional[UserContext],
            session_data_in_database: Optional[UserContext],
            disable_anti_csrf: Optional[bool],
            tenant_id: str,
            user_context: UserContext,
        ):
            from .migration_plan import claim_session_evidence, finish_coordinated_session

            authentication = get_operation(user_context, THIRD_PARTY_AUTHENTICATION, ThirdPartyOperation)
            evidence = claim_session_evidence(request_config, user_id, user_context,
                                                recipe_user_id.get_as_string(), tenant_id)
            migration_request = bool(user_context.get(MIGRATION_REQUEST_ID))
            if evidence is None:
                try:
                    await _assert_native_session_binding(user_id, recipe_user_id.get_as_string(), tenant_id, user_context)
                except MigrationError:
                    # The immutable primary can survive without its retired credential.
                    try:
                        await check_sign_in_method_authentication(user_id, recipe_user_id, tenant_id, user_context)
                    except DisconnectedSignInMethodError as error:
                        if authentication or issuance or migration_request:
                            raise
                        raise UnauthorisedError(error.code, True) from error
                    raise
            payload = dict(access_token_payload or {})
            payload.pop("rownd_session_authentication", None)
            payload.pop(PASSWORDLESS_RECEIPT_BINDING, None)
            database_data = dict(session_data_in_database or {})
            database_data.pop(PASSWORDLESS_AUTHENTICATION_RECEIPT, None)
            app_variant_id = (
                user_context.get("rowndAppVariantId")
                if isinstance(user_context.get("rowndAppVariantId"), str)
                else None
            )
            async def inspect_policy(presence: PolicyPresence) -> None:
                try:
                    gate, _ = await check_sign_in_method_authentication(
                        user_id, recipe_user_id, tenant_id, user_context, presence=presence,
                        check_index=authentication is None,
                    )
                except DisconnectedSignInMethodError as error:
                    if authentication or issuance or evidence is not None or migration_request:
                        raise
                    log_policy_event("rownd_disconnect_auth_denied", error.code, "create_session", user_id)
                    raise UnauthorisedError(error.code, True) from error
                if gate.policy:
                    if authentication:
                        authentication.policy_gate = gate
                    if issuance:
                        issuance.policy_gate = gate
                if request_config.connected_sign_in_methods["enabled"] and issuance and issuance.consumed:
                    receipt = passwordless_session_receipt(
                        presence["user"], presence["combined_metadata"], recipe_user_id.get_as_string(),
                        tenant_id, issuance.consumed,
                    )
                    if receipt:
                        payload.update(receipt[0])
                        database_data.update(receipt[1])

            rownd_claims, is_anonymous_claim = await build_rownd_session_and_anonymous_claims(
                request_config, user_id, payload, app_variant_id, user_context,
                recipe_user_id.get_as_string(), True, inspect_policy=inspect_policy,
            )
            if reconnect_authorization(user_context):
                reconnect_failure(INCOMPLETE)
            payload = {**payload, **rownd_claims, **is_anonymous_claim}
            session = await original_create_new_session(
                user_id,
                recipe_user_id,
                payload,
                database_data if database_data or session_data_in_database is not None else None,
                disable_anti_csrf,
                tenant_id,
                user_context,
            )
            try:
                if evidence is None:
                    await _assert_native_session_binding(user_id, recipe_user_id.get_as_string(), tenant_id, user_context)
                else:
                    # The private coordinator owns the fresh post-hook phase, after
                    # this SDK call and any outer session hooks have returned.
                    finish_coordinated_session(request_config, evidence, user_context)
            except Exception:
                with suppress(Exception):
                    await session.revoke_session(user_context)
                raise
            if authentication:
                authentication.sessions.append(session)
            if issuance:
                issuance.session = session
            return session

        original.create_new_session = create_new_session_override
        original_refresh_session = original.refresh_session

        async def refresh_session_override(
            refresh_token: str, anti_csrf_token: Optional[str], disable_anti_csrf: bool,
            user_context: UserContext,
        ):
            from .provider_session import assert_provider_session_membership

            session = await original_refresh_session(refresh_token, anti_csrf_token, disable_anti_csrf, user_context)
            try:
                await check_sign_in_method_refresh(
                    session.get_user_id(user_context), session.get_recipe_user_id(user_context),
                    session.get_tenant_id(user_context), user_context,
                )
            except DisconnectedSignInMethodError as error:
                await session.revoke_session(user_context)
                log_policy_event("rownd_disconnect_auth_denied", error.code, "refresh_session",
                                 error.owner_id or session.get_user_id(user_context))
                raise UnauthorisedError(error.code, True) from error
            try:
                await _assert_native_session_publication(
                    session.get_user_id(), session.get_recipe_user_id().get_as_string(), user_context,
                )
                utils.clear_supertokens_core_call_cache(user_context)
                await assert_provider_session_membership(
                    session.get_user_id(), session.get_recipe_user_id().get_as_string(),
                    session.get_tenant_id(), user_context,
                )
            except Exception:
                with suppress(Exception):
                    await session.revoke_session(user_context)
                raise
            return session

        original.refresh_session = refresh_session_override
        return original

    return override


def _emailverification_config_override(config: RowndPluginConfig):
    def override(
        original_config: EmailVerificationOverrideableConfig,
    ) -> EmailVerificationOverrideableConfig:
        original_email_delivery = original_config.email_delivery
        original_get_email = original_config.get_email_for_recipe_user_id

        async def get_email_for_recipe_user_id(recipe_user_id: RecipeUserId, user_context: UserContext):
            from supertokens_python.asyncio import get_user

            if original_get_email is not None:
                supplied = await original_get_email(recipe_user_id, user_context)
                if not isinstance(supplied, UnknownUserIdError):
                    return supplied
            id_ = recipe_user_id.get_as_string()
            user = await get_user(id_, user_context)
            if user and not any(method.recipe_user_id.get_as_string() == id_ for method in user.login_methods):
                try:
                    await assert_not_retired_primary_recipe(id_, user, user_context)
                except DisconnectedSignInMethodError as error:
                    if error.code == "SIGN_IN_METHOD_DISCONNECTED":
                        raise UnauthorisedError(error.code, True) from error
                    raise
            return UnknownUserIdError()

        def email_override(
            original: EmailDeliveryInterface[EmailTemplateVars],
        ) -> EmailDeliveryInterface[EmailTemplateVars]:
            implementation = (
                original_email_delivery.override(original)
                if original_email_delivery and original_email_delivery.override
                else original
            )
            return RowndEmailDeliveryOverride(
                implementation, config, "email_verify_link", "account/verify-email"
            )

        original_config.email_delivery = EmailDeliveryConfig(
            service=original_email_delivery.service if original_email_delivery else None,
            override=email_override,
        )
        original_config.get_email_for_recipe_user_id = get_email_for_recipe_user_id
        return original_config

    return override


def _emailverification_api_override():
    def override(original: EmailVerificationAPIInterface) -> EmailVerificationAPIInterface:
        original_email_verify_post = original.email_verify_post

        async def email_verify_post(
            token: str,
            session: Optional[SessionContainer],
            tenant_id: str,
            api_options: EmailVerificationAPIOptions,
            user_context: UserContext,
        ):
            pending_token = await resolve_pending_email_verification_token(
                token,
                api_options.request.get_query_param(PENDING_EMAIL_VERIFICATION_QUERY_PARAM),
                tenant_id,
                session,
                user_context,
            )
            if pending_token["status"] == "INVALID_PENDING":
                return GeneralErrorResponse(
                    "email change verification requires the initiating session"
                )
            if (
                pending_token["status"] == "OK"
                and rownd_config.get_active_rownd_config().email_change.get(
                    "retirement_mode", "observe"
                )
                == "guard"
            ):
                return GeneralErrorResponse(
                    "email changes are disabled while email credential retirement guard mode is active"
                )
            result = await original_email_verify_post(
                cast(str, pending_token.get("core_token", token)),
                session,
                tenant_id,
                api_options,
                user_context,
            )
            if getattr(result, "status", None) == "OK" and pending_token["status"] == "OK":
                user = getattr(result, "user", None)
                recipe_user_id = getattr(user, "recipe_user_id", None)
                email = getattr(user, "email", None)
                if recipe_user_id is not None and isinstance(email, str):
                    try:
                        verification_result = await complete_pending_email_verification(
                            recipe_user_id,
                            email,
                            user_context,
                            tenant_id,
                            session.get_handle(user_context) if session is not None else None,
                            cast(str, pending_token["pending_verification_id"]),
                            cast(str, pending_token["user_id"]),
                        )
                    except RowndEmailChangeSessionsRevokedError as error:
                        if session is None or not await restore_session_after_failed_email_change(
                            error, session, api_options.request, api_options.response, user_context
                        ):
                            await _clear_email_change_client_session(
                                api_options, session, user_context
                            )
                        return _EmailChangeGeneralErrorResponse(error)
                    except RowndEmailChangeError as error:
                        return _EmailChangeGeneralErrorResponse(error)
                    if session is not None and verification_result is not None:
                        stage = "check-replacement-session"
                        authorized = True
                        try:
                            if session.get_handle(user_context) != verification_result[
                                "initiating_session_handle"
                            ]:
                                return result
                            stage = "replacement-tenant-lookup"
                            tenant_id = session.get_tenant_id(user_context)
                            verified_recipe_user_id = cast(
                                RecipeUserId, verification_result["recipe_user_id"]
                            )
                            stage = "authorize-replacement"
                            if (
                                rownd_config.get_active_rownd_config().email_change.get(
                                    "retirement_mode", "enforce"
                                )
                                == "enforce"
                            ):
                                authorization = (
                                    await supertokens_repository.authorize_passwordless_email(
                                        tenant_id,
                                        email,
                                        user_context,
                                        verified_recipe_user_id.get_as_string(),
                                        cast(str, verification_result["user_id"]),
                                    )
                                )
                                authorized = authorization.allowed
                        except Exception as error:
                            _log_email_change_session_failure(stage, error)
                            await _clear_email_change_client_session(
                                api_options, session, user_context
                            )
                            return GeneralErrorResponse(
                                EMAIL_CHANGE_REPLACEMENT_SESSION_FAILED_MESSAGE
                            )
                        if not authorized:
                            await _clear_email_change_client_session(
                                api_options, session, user_context
                            )
                            return GeneralErrorResponse("verified email is no longer authorized")
                        try:
                            cast(
                                Any, result
                            ).new_session = await session_asyncio.create_new_session(
                                api_options.request,
                                tenant_id,
                                verified_recipe_user_id,
                                {},
                                {},
                                user_context,
                            )
                        except Exception as error:
                            _log_email_change_session_failure("create-replacement-session", error)
                            # The original session is already revoked.
                            await _clear_email_change_client_session(
                                api_options, session, user_context
                            )
                            rollback = verification_result.get(
                                "rollback_on_session_replacement_failure"
                            )
                            if rollback is not None:
                                try:
                                    await cast(Callable[[], Any], rollback)()
                                except RowndEmailChangeError as rollback_error:
                                    return _EmailChangeGeneralErrorResponse(rollback_error)
                                except Exception as rollback_error:
                                    _log_email_change_session_failure(
                                        "rollback-replacement", rollback_error
                                    )
                                return GeneralErrorResponse(
                                    EMAIL_CHANGE_COMPLETION_FAILED_MESSAGE
                                )
                            try:
                                await session_asyncio.revoke_all_sessions_for_user(
                                    cast(str, verification_result["user_id"]),
                                    True,
                                    None,
                                    user_context,
                                )
                            except Exception as revoke_error:
                                _log_email_change_session_failure(
                                    "revoke-after-replacement-failure", revoke_error
                                )
                            return GeneralErrorResponse(
                                EMAIL_CHANGE_REPLACEMENT_SESSION_FAILED_MESSAGE
                            )
            return result

        original.email_verify_post = email_verify_post
        return original

    return override


def _accountlinking_config_override(config: RowndPluginConfig):
    def override(
        original_config: AccountLinkingOverrideableConfig,
    ) -> AccountLinkingOverrideableConfig:
        original_should_link = original_config.should_do_automatic_account_linking

        async def should_do_automatic_account_linking(
            new_account_info: AccountInfoWithRecipeIdAndUserId,
            user: Optional[User],
            session_: Optional[SessionContainer],
            tenant_id: str,
            user_context: UserContext,
        ):
            from supertokens_python.asyncio import get_user

            if user_context.get("rowndDisableAutomaticAccountLinking") is True:
                return ShouldNotAutomaticallyLink()
            candidate = new_account_info.third_party
            if candidate is not None and real_provider(candidate.id):
                identity = (tenant_id, candidate.id, candidate.user_id)
                if reconnect_covers(user_context, primary_id=user.id if user else None, identity=identity):
                    return ShouldAutomaticallyLink(should_require_verification=False)
                if user is not None and reconnect_covers(user_context, identity=identity):
                    return ShouldNotAutomaticallyLink()
            if candidate is not None and real_provider(candidate.id) and (user is not None or session_ is not None):
                owner_id = user.id if user is not None else cast(SessionContainer, session_).get_user_id(user_context)
                try:
                    gate = await read_policy_gate(owner_id, user_context, user=user)
                    if gate.policy:
                        assert_identity_allowed_by_owner(tenant_id, candidate.id, candidate.user_id, gate.policy, gate.owner.id)
                    operation = get_operation(user_context, THIRD_PARTY_AUTHENTICATION, ThirdPartyOperation)
                    if operation and operation.checked_identity == (tenant_id, candidate.id, candidate.user_id) and user is not None:
                        recipe = operation.standalone_candidate
                        supplied = new_account_info.recipe_user_id
                        if supplied is not None and supplied.get_as_string() != recipe:
                            await get_user(supplied.get_as_string(), user_context)
                            recipe = operation.standalone_candidate
                            if recipe != supplied.get_as_string():
                                recipe = None
                        if recipe is not None:
                            operation.automatic_link = (owner_id, recipe)
                except DisconnectedSignInMethodError as error:
                    log_policy_event("rownd_disconnect_auth_denied", error.code, "automatic_link", owner_id)
                    if error.code == "SIGN_IN_METHOD_DISCONNECTED":
                        return ShouldNotAutomaticallyLink()
                    raise
            if session_:
                current_user = await get_user(session_.get_user_id(user_context), user_context)
                if has_only_guest_login_methods(current_user):
                    return ShouldAutomaticallyLink(should_require_verification=False)
                if current_user is not None and not is_guest_account_info(new_account_info):
                    if does_account_info_match_auth_method(
                        current_user, new_account_info, tenant_id
                    ):
                        return ShouldAutomaticallyLink(should_require_verification=True)
            elif new_account_info.email and not is_guest_account_info(new_account_info):
                matching_users = (
                    [user]
                    if user is not None
                    else await list_email_account_link_candidates(
                        new_account_info, tenant_id, user_context, canonical=config.metadata_mode == "canonical",
                    )
                )
                if any(
                    has_verified_matching_email_login_method(
                        matching_user, new_account_info, tenant_id
                    )
                    for matching_user in matching_users
                ):
                    return ShouldAutomaticallyLink(should_require_verification=True)

            if original_should_link:
                return await original_should_link(
                    new_account_info, user, session_, tenant_id, user_context
                )
            return ShouldNotAutomaticallyLink()

        original_config.should_do_automatic_account_linking = should_do_automatic_account_linking
        return original_config

    return override


def _accountlinking_function_override(config: RowndPluginConfig):
    def override(original: AccountLinkingRecipeInterface) -> AccountLinkingRecipeInterface:
        original_link = original.link_accounts
        original_delete = original.delete_user
        original_get_user = original.get_user
        original_list = original.list_users_by_account_info

        async def list_users_by_account_info(
            tenant_id: str, account_info: AccountInfoInput, do_union_of_account_info: bool, user_context: UserContext,
        ):
            # Match the SDK preflight cache key only for a single provider subject.
            provider = account_info.third_party
            operation = get_operation(user_context, THIRD_PARTY_AUTHENTICATION, ThirdPartyOperation)
            if (
                provider and account_info.email is None and account_info.phone_number is None and account_info.webauthn is None
                and operation and operation.checked_identity == (tenant_id, provider.id, provider.user_id)
                and not reconnect_authorization(user_context)
            ):
                do_union_of_account_info = True
            return await original_list(tenant_id, account_info, do_union_of_account_info, user_context)

        async def get_user_snapshot(user_id: str, user_context: UserContext):
            user = await original_get_user(user_id, user_context)
            operation = get_operation(user_context, THIRD_PARTY_AUTHENTICATION, ThirdPartyOperation)
            if operation and operation.checked_identity and user and not user.is_primary_user and len(user.login_methods) == 1:
                # The SDK drops tenant membership (and, for session linking, the
                # recipe ID) from its hook input. Keep the matching Core snapshot.
                tenant, provider, subject = operation.checked_identity
                method = user.login_methods[0]
                if (
                    method.recipe_id == "thirdparty" and method.tenant_ids == [tenant] and method.third_party is not None
                    and (method.third_party.id, method.third_party.user_id) == (provider, subject)
                    and user_id == method.recipe_user_id.get_as_string()
                ):
                    operation.standalone_candidate = user_id
            return user

        async def link_accounts(recipe_user_id: RecipeUserId, primary_user_id: str, user_context: UserContext):
            from supertokens_python.asyncio import get_user

            id_ = recipe_user_id.get_as_string()

            async def consolidate(result: LinkAccountsOkResult, donor_metadata: Optional[JsonDict]) -> None:
                mode = config.metadata_mode
                if mode == "compatibility" or result.accounts_already_linked or id_ == result.user.id:
                    return
                if donor_metadata is None:
                    donor_metadata = await supertokens_repository.get_raw_user_metadata(id_, user_context)
                if not donor_metadata:
                    return
                if mode == "canonical":
                    await merge_donor_metadata_into_canonical_owner(result.user.id, donor_metadata, user_context)
                else:
                    await republish_after_migration(
                        result.user.id, user_context, rownd_config.get_request_config(config),
                    )

            try:
                reconnect = reconnect_authorization(user_context)
                if reconnect:
                    try:
                        if not await verify_reconnect_link_candidate(user_context, primary_user_id, id_):
                            raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED", reconnect.owner_id)
                        await assert_standalone_link_candidate_has_no_policy(id_, user_context)
                        result = await original_link(recipe_user_id, primary_user_id, user_context)
                        if isinstance(result, LinkAccountsOkResult):
                            verify_reconnect_link_result(result.user, id_, user_context)
                        return result
                    except Exception as error:
                        reconnect.attempt.failed("link", reconnect_failure_reason(error) or INCOMPLETE)
                        raise
                donor_metadata = None
                issuance = get_operation(user_context, PASSWORDLESS_LINK_CANDIDATE, PasswordlessIssuance)
                if issuance is not None:
                    for owner, presence in (issuance.inspections or {}).items():
                        candidate = presence["user"]
                        if candidate and any(
                            method.recipe_user_id.get_as_string() == id_ for method in candidate.login_methods
                        ):
                            donor_metadata = presence["combined_metadata"]
                            if owner != primary_user_id and (await read_policy_gate(owner, user_context, presence=presence)).policy:
                                raise DisconnectedSignInMethodError("DISCONNECT_RESTORATION_BLOCKED")
                    if donor_metadata is None:
                        checked = await assert_standalone_link_candidate_has_no_policy(id_, user_context)
                        donor_metadata = {} if issuance.inspections is not None else checked
                    session = issuance.linking_session
                    if session is not None and session.get_user_id(user_context) == primary_user_id:
                        user = await get_user(primary_user_id, user_context)
                        recipe = session.get_recipe_user_id(user_context)
                        method = next((
                            method for method in user.login_methods if method.recipe_user_id.get_as_string() == recipe.get_as_string()
                        ), None) if user else None
                        if not method or not method.third_party or method.third_party.id not in (GUEST_AUTH_METHOD_ID, INSTANT_AUTH_METHOD_ID):
                            gate, _ = await check_sign_in_method_authentication(
                                primary_user_id, recipe, session.get_tenant_id(user_context), user_context, user=user,
                            )
                            if gate.policy and not await session_asyncio.get_session_information(session.get_handle(user_context), user_context):
                                raise UnauthorisedError("Session was revoked", True)
                    result = await original_link(recipe_user_id, primary_user_id, user_context)
                else:
                    operation = get_operation(user_context, THIRD_PARTY_AUTHENTICATION, ThirdPartyOperation)
                    if operation and operation.automatic_link == (primary_user_id, id_):
                        donor_metadata = await assert_standalone_link_candidate_has_no_policy(id_, user_context)
                        result = await original_link(recipe_user_id, primary_user_id, user_context)
                    else:
                        policy_check = await assert_sign_in_method_link_allowed(primary_user_id, recipe_user_id, user_context)
                        result = await original_link(recipe_user_id, primary_user_id, user_context)
                        if policy_check:
                            donor_metadata = policy_check.donor_metadata
                            if policy_check.confirm and isinstance(result, LinkAccountsOkResult):
                                await policy_check.confirm(result.user)
                if isinstance(result, LinkAccountsOkResult):
                    await consolidate(result, donor_metadata)
                return result
            except DisconnectedSignInMethodError as error:
                log_policy_event("rownd_disconnect_auth_denied", error.code, "link_accounts", primary_user_id)
                raise

        async def delete_user(user_id: str, remove_all_linked_accounts: bool, user_context: UserContext):
            return await delete_user_and_sign_in_method_policy(
                user_id, remove_all_linked_accounts, user_context, original_delete,
            )

        original.link_accounts = link_accounts
        original.delete_user = delete_user
        original.get_user = get_user_snapshot
        original.list_users_by_account_info = list_users_by_account_info
        return original

    return override


def _multitenancy_function_override():
    def override(original: MultitenancyRecipeInterface) -> MultitenancyRecipeInterface:
        original_associate = original.associate_user_to_tenant

        async def associate_user_to_tenant(tenant_id: str, recipe_user_id: RecipeUserId, user_context: UserContext):
            try:
                await assert_sign_in_method_tenant_association_allowed(recipe_user_id, tenant_id, user_context)
                result = await original_associate(tenant_id, recipe_user_id, user_context)
                if isinstance(result, AssociateUserToTenantOkResult):
                    await assert_sign_in_method_tenant_association_allowed(
                        recipe_user_id, tenant_id, create_uncached_user_context(user_context),
                    )
                return result
            except DisconnectedSignInMethodError as error:
                log_policy_event("rownd_disconnect_auth_denied", error.code, "associate_tenant", recipe_user_id.get_as_string())
                raise

        original.associate_user_to_tenant = associate_user_to_tenant
        return original

    return override


def _normalise_path(path: str) -> str:
    if not path.startswith("/"):
        path = "/" + path
    return path.rstrip("/") or "/"


def _validate_config(config: RowndPluginConfig) -> None:
    config.connected_sign_in_methods = rownd_config.normalise_connected_sign_in_methods(config.connected_sign_in_methods)

    app_id = config.rownd_app_id
    # RFC 3986 path-segment characters, excluding escapes and dot-segment traversal.
    if app_id is not None and (
        not isinstance(app_id, str)
        or re.fullmatch(r"[A-Za-z0-9._~!$&'()*+,;=:@-]+", app_id) is None
        or app_id in {".", ".."}
    ):
        raise ValueError("rownd_app_id must be a nonempty string safe as a URL path segment")

    for field_name, field_config in config.schema.items():
        resolve_session_claim_name(field_name, field_config)

    telemetry = config.telemetry
    if isinstance(telemetry, dict):
        provider = telemetry.get("provider")
        if provider == "axiom" and (not telemetry.get("token") or not telemetry.get("dataset")):
            raise ValueError("Missing telemetry axiom token or dataset in plugin config")
        if provider == "custom" and not callable(telemetry.get("factory")):
            raise ValueError("Missing telemetry custom factory function in plugin config")
    elif telemetry is not None:
        if telemetry.provider == "axiom" and (not telemetry.token or not telemetry.dataset):
            raise ValueError("Missing telemetry axiom token or dataset in plugin config")
        if telemetry.provider == "custom" and telemetry.factory is None:
            raise ValueError("Missing telemetry custom factory function in plugin config")

    max_session_age = config.email_change.get("max_session_age_seconds", 600)
    if max_session_age is not None and (
        not isinstance(max_session_age, (int, float))
        or isinstance(max_session_age, bool)
        or not math.isfinite(max_session_age)
        or max_session_age <= 0
    ):
        raise ValueError("email_change.max_session_age_seconds must be a positive number or None")
    config.email_change["max_session_age_seconds"] = max_session_age
    retirement_mode = config.email_change.get("retirement_mode", "enforce")
    if retirement_mode not in {"observe", "guard", "enforce"}:
        raise ValueError("email_change.retirement_mode must be 'observe', 'guard', or 'enforce'")
    config.email_change["retirement_mode"] = retirement_mode

    for key, value in config.client_domains.items():
        parsed = urlparse(value) if isinstance(value, str) else None
        if (
            parsed is None
            or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value) is None
            or (parsed.scheme in {"http", "https"} and not parsed.netloc)
        ):
            raise ValueError("Invalid client_domains.%s in plugin config" % key)
