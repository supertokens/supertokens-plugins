from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Literal, Mapping, NoReturn, Optional, TypedDict, cast
from uuid import uuid4

from supertokens_python import asyncio as core
from supertokens_python.interfaces import GetUserIdMappingOkResult
from supertokens_python.recipe.session import SessionContainer, asyncio as session_api
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.recipe.usermetadata import asyncio as metadata_api
from supertokens_python.types import User
from supertokens_python.types.base import AccountInfoInput, UserContext
from typing_extensions import Unpack

from .connected_sign_in_methods import (
    _read_state,
    _retained_factor_block_reason,
    _RetainedEmail,
    _State,
    connected_sign_in_methods_are_available,
)
from .disconnected_sign_in_identities import (
    DisconnectedSignInMethod,
    assert_reconnect_index_allowed,
    lift_reconnect_policy,
    read_reconnect_state,
    sign_in_identity_hash,
    write_reconnect_record,
)
from .errors import DisconnectedSignInMethodError, RowndSignInMethodError
from .session_authentication import (
    assert_retained_passwordless_authentication,
    assert_retained_passwordless_authentication_fresh,
)
from .sign_in_method_policy_log import log_policy_event
from .types import RowndPluginConfig
from .utils import clear_supertokens_core_call_cache, create_uncached_user_context

_RECONNECT = object()
_JS_TRIM = "\t\n\v\f\r \xa0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff" + "".join(map(chr, range(0x2000, 0x200B)))
INVALID_REQUEST = "SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST"
UNAVAILABLE = "SIGN_IN_METHOD_RECONNECT_UNAVAILABLE"
CONFLICT = "SIGN_IN_METHOD_RECONNECT_CONFLICT"
INCOMPLETE = "SIGN_IN_METHOD_OPERATION_INCOMPLETE"
_ACCOUNT_CHANGED = "SIGN_IN_METHOD_ACCOUNT_CHANGED"
_NOT_FOUND = "SIGN_IN_METHOD_RECONNECT_NOT_FOUND"
_REASONS = {
    INVALID_REQUEST, UNAVAILABLE, CONFLICT, INCOMPLETE, _ACCOUNT_CHANGED, _NOT_FOUND,
    "SIGN_IN_METHOD_DISCONNECT_PENDING", "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED",
    "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING", "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED",
    "SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH", "DISCONNECT_OWNER_CHANGED", "DISCONNECT_POLICY_INVALID",
}

ReconnectIdentity = tuple[str, str, str]


@dataclass(frozen=True)
class ReconnectMarker:
    method_id: str
    expected_user_id: str


@dataclass(frozen=True)
class ReconnectAttempt:
    attempt_id: str
    tenant_id: str
    provider_id: str
    owner_id: Optional[str] = None

    @classmethod
    def start(cls, tenant_id: str, provider_id: str) -> ReconnectAttempt:
        return cls(str(uuid4()), tenant_id, provider_id)

    def log(self, event: str, step: str, code: str) -> None:
        log_policy_event(event, code, step, self.owner_id, tenant_id=self.tenant_id,
                         provider_id=self.provider_id, attempt_id=self.attempt_id)

    def denied(self, code: str) -> None:
        self.log("rownd_reconnect_denied", "authorize", code)

    def failed(self, step: str, code: str) -> None:
        self.log("rownd_reconnect_step_failed", step, code)


@dataclass(frozen=True)
class ReconnectAuthorization:
    attempt: ReconnectAttempt
    owner_id: str
    sdk_user_id: str
    identity_hash: str
    record: Mapping[str, Any]
    mapping: Optional[tuple[str, str, Optional[str]]]
    retained: _RetainedEmail
    existing_recipe_user_id: Optional[str]
    created_recipe_user_id: Optional[str] = None


class _Coverage(TypedDict, total=False):
    owner_id: Optional[str]
    primary_id: Optional[str]
    recipe_user_id: Optional[str]
    identity: Optional[ReconnectIdentity]


def read_reconnect_marker(body: object) -> Optional[ReconnectMarker | Literal["invalid"]]:
    if not isinstance(body, dict) or "reconnect" not in body:
        return None
    marker = body["reconnect"]
    if not isinstance(marker, dict) or set(marker) != {"method_id", "expected_user_id"}:
        return "invalid"
    method_id, owner = marker["method_id"], marker["expected_user_id"]
    if not isinstance(method_id, str) or not method_id.strip(_JS_TRIM) or not isinstance(owner, str) or not owner.strip(_JS_TRIM):
        return "invalid"
    return ReconnectMarker(method_id, owner)


def reconnect_failure(reason: str) -> NoReturn:
    raise RowndSignInMethodError(reason, 409, "This sign-in method could not be reconnected.")


def reconnect_failure_reason(error: Exception) -> Optional[str]:
    code = (error.code if isinstance(error, DisconnectedSignInMethodError) else
            error.error_code if isinstance(error, RowndSignInMethodError) else None)
    if code in ("SIGN_IN_METHOD_DISCONNECTED", "DISCONNECT_RESTORATION_BLOCKED"):
        return CONFLICT
    if code == "SIGN_IN_METHOD_AUTHENTICATION_UNPROVEN":
        return INCOMPLETE
    return code if code in _REASONS else None


def reconnect_authorization(context: UserContext) -> Optional[ReconnectAuthorization]:
    value = cast(dict[object, Any], context).get(_RECONNECT)
    return value if isinstance(value, ReconnectAuthorization) else None


def reconnect_covers(context: UserContext, **query: Unpack[_Coverage]) -> bool:
    auth = reconnect_authorization(context)
    if not auth or not query:
        return False
    identity = query.get("identity")
    recipe_id = query.get("recipe_user_id")
    return (
        ("owner_id" not in query or query["owner_id"] == auth.owner_id)
        and ("primary_id" not in query or query["primary_id"] == auth.sdk_user_id)
        and ("recipe_user_id" not in query or recipe_id is not None
             and recipe_id == (auth.existing_recipe_user_id or auth.created_recipe_user_id))
        and ("identity" not in query or identity is not None
             and identity[:2] == (auth.attempt.tenant_id, auth.attempt.provider_id)
             and sign_in_identity_hash(*identity) == auth.identity_hash)
    )


def _exact_recipe(user: User, target: Mapping[str, Any]) -> Optional[str]:
    tenant = target["tenantId"]
    methods = [
        method for method in user.login_methods
        if method.recipe_id == "thirdparty" and method.third_party and method.third_party.id == target["providerId"]
        and sign_in_identity_hash(tenant, method.third_party.id, method.third_party.user_id) == target["identityHash"]
    ]
    if len(methods) == 1 and methods[0].tenant_ids == [tenant]:
        return methods[0].recipe_user_id.get_as_string()
    return None


def _is_standalone(user: User, recipe_id: str) -> bool:
    return not user.is_primary_user and user.id == recipe_id and len(user.login_methods) == 1


async def _find_subject(identity: ReconnectIdentity, context: UserContext) -> list[User]:
    tenant, provider, subject = identity
    return await core.list_users_by_account_info(
        tenant, AccountInfoInput(third_party=ThirdPartyInfo(third_party_id=provider, third_party_user_id=subject)),
        False, create_uncached_user_context(context),
    )


async def _standalone_state(id_: str, context: UserContext) -> tuple[bool, bool, str]:
    mapping = await core.get_user_id_mapping(id_, "EXTERNAL", context)
    internal = mapping.supertokens_user_id if isinstance(mapping, GetUserIdMappingOkResult) else id_

    async def read(user_id: str) -> tuple[bool, bool]:
        handles = await session_api.get_all_session_handles_for_user(user_id, False, user_context=context)
        metadata = (await metadata_api.get_user_metadata(user_id, context)).metadata
        return bool(handles), bool(metadata)

    states = await asyncio.gather(*(read(user_id) for user_id in dict.fromkeys((id_, internal))))
    return any(sessions for sessions, _ in states), any(metadata for _, metadata in states), internal


async def _candidate(
    identity: ReconnectIdentity, state: _State, record: Mapping[str, Any], context: UserContext,
) -> tuple[Optional[str], Optional[str]]:
    users = await _find_subject(identity, context)
    if not users:
        return None, None
    user = users[0]
    recipe_id = _exact_recipe(user, record)
    if len(users) != 1 or recipe_id is None:
        reconnect_failure(CONFLICT)
    if user.id == state.user.id and user.is_primary_user and _exact_recipe(state.user, record) == recipe_id:
        return recipe_id, None
    if not _is_standalone(user, recipe_id):
        reconnect_failure(CONFLICT)
    sessions, metadata, _ = await _standalone_state(recipe_id, create_uncached_user_context(context))
    if sessions:
        reconnect_failure(CONFLICT)
    return (None, recipe_id) if metadata else (recipe_id, None)


async def authorize_reconnect(
    session: Optional[SessionContainer], should_link: Optional[bool], identity: ReconnectIdentity,
    marker: ReconnectMarker, config: RowndPluginConfig, app_variant_id: Optional[str], context: UserContext,
    attempt: ReconnectAttempt,
) -> ReconnectAuthorization:
    tenant, provider, _ = identity
    try:
        if not connected_sign_in_methods_are_available(config):
            reconnect_failure(UNAVAILABLE)
        if session is None or should_link is not True or session.get_tenant_id(context) != tenant:
            reconnect_failure(INVALID_REQUEST)
        state = await _read_state(session, config, app_variant_id, context)
        attempt = replace(attempt, owner_id=state.owner)
        if marker.expected_user_id != state.user.id or state.user.id != session.get_user_id(context):
            reconnect_failure(_ACCOUNT_CHANGED)
        reconnect = await read_reconnect_state(state.owner, state.records, context)
        record = next((entry for entry in reconnect.records if entry["tenantId"] == tenant
                       and state.sso_id(entry["identityHash"]) == marker.method_id), None)
        if not record:
            reconnect_failure(_NOT_FOUND)
        if not record.get("completed"):
            reconnect_failure("SIGN_IN_METHOD_DISCONNECT_PENDING")
        reason = _retained_factor_block_reason(state)
        if reason:
            reconnect_failure(reason)
        retained = state.retained
        assert retained is not None
        proof = await assert_retained_passwordless_authentication(
            session, state.owner, tenant, retained.recipe_user_id, retained.email, context,
        )
        if provider != record["providerId"]:
            reconnect_failure(INVALID_REQUEST)
        hash_ = sign_in_identity_hash(*identity)
        if hash_ != record["identityHash"]:
            reconnect_failure("SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH")
        if not await assert_reconnect_index_allowed(record, context):
            reconnect_failure(CONFLICT)
        # A diagnostic attempt can recover an index-only state only with an independently proven live link.
        if not any(entry["identityHash"] == hash_ for entry in state.records) and not _exact_recipe(state.user, record):
            reconnect_failure(CONFLICT)
        existing, remove = await _candidate(identity, state, record, context)
        auth = ReconnectAuthorization(
            attempt, state.owner, state.user.id, hash_, MappingProxyType(dict(record)), state.mapping, retained, existing,
        )
        fresh = await _assert_owner_unchanged(session, config, app_variant_id, context, auth)
        if not any(entry["identityHash"] == hash_ for entry in fresh.records) and hash_ not in (
            await read_reconnect_state(state.owner, [], context)
        ).indexed:
            reconnect_failure(_NOT_FOUND)
        assert_retained_passwordless_authentication_fresh(proof)
        await write_reconnect_record(record, attempt.attempt_id, context)
        if remove:
            await _delete_standalone(identity, auth, remove, context, allow_metadata=True)
            if await _find_subject(identity, context):
                reconnect_failure(CONFLICT)
            clear_supertokens_core_call_cache(context)
        cast(dict[object, Any], context)[_RECONNECT] = auth
        attempt.log("rownd_reconnect_authorized", "authorize", "OK")
        return auth
    except Exception as error:
        code = reconnect_failure_reason(error)
        if code:
            attempt.denied(code)
        else:
            attempt.failed("authorize", INCOMPLETE)
        raise


async def _assert_owner_unchanged(
    session: SessionContainer, config: RowndPluginConfig, app_variant_id: Optional[str],
    context: UserContext, auth: ReconnectAuthorization,
) -> _State:
    state = await _read_state(session, config, app_variant_id, create_uncached_user_context(context))
    if (
        state.owner != auth.owner_id or state.user.id != auth.sdk_user_id or state.tenant_id != auth.attempt.tenant_id
        or not state.user.is_primary_user or state.mapping != auth.mapping or state.retained != auth.retained
        or state.pending_email or session.get_user_id(context) != auth.sdk_user_id
    ):
        reconnect_failure(_ACCOUNT_CHANGED)
    record = next((entry for entry in state.records if entry["identityHash"] == auth.identity_hash), None)
    if record and record != auth.record:
        reconnect_failure(_ACCOUNT_CHANGED)
    return state


async def verify_reconnect_link_candidate(context: UserContext, primary_id: str, recipe_id: str) -> bool:
    auth = reconnect_authorization(context)
    if not auth or not reconnect_covers(context, primary_id=primary_id) or (
        auth.existing_recipe_user_id is not None and not reconnect_covers(context, recipe_user_id=recipe_id)
    ):
        return False
    user = await core.get_user(recipe_id, create_uncached_user_context(context))
    return bool(user and _exact_recipe(user, auth.record) == recipe_id and (
        _is_standalone(user, recipe_id) or (user.id == primary_id and user.is_primary_user)
    ))


def verify_reconnect_link_result(user: User, recipe_id: str, context: UserContext) -> ReconnectAuthorization:
    auth = reconnect_authorization(context)
    if (
        not auth or user.id != auth.sdk_user_id or not user.is_primary_user or _exact_recipe(user, auth.record) != recipe_id
        or (auth.existing_recipe_user_id is not None and not reconnect_covers(context, recipe_user_id=recipe_id))
    ):
        reconnect_failure(CONFLICT)
    return auth


def record_reconnect_link(user: User, recipe_id: str, context: UserContext) -> None:
    auth = verify_reconnect_link_result(user, recipe_id, context)
    if not auth.existing_recipe_user_id:
        cast(dict[object, Any], context)[_RECONNECT] = replace(auth, created_recipe_user_id=recipe_id)


async def finish_reconnect(
    session: SessionContainer, config: RowndPluginConfig, app_variant_id: Optional[str],
    context: UserContext, recipe_id: str,
) -> None:
    auth = reconnect_authorization(context)
    assert auth is not None
    step = "verify"

    def set_step(next_step: str) -> None:
        nonlocal step
        step = next_step

    async def verify() -> None:
        state = await _assert_owner_unchanged(session, config, app_variant_id, context, auth)
        if _exact_recipe(state.user, auth.record) != recipe_id or not reconnect_covers(context, recipe_user_id=recipe_id):
            reconnect_failure(CONFLICT)

    try:
        await verify()
        await lift_reconnect_policy(
            cast(DisconnectedSignInMethod, dict(auth.record)), auth.attempt.attempt_id, context, verify, set_step,
        )
        clear_supertokens_core_call_cache(context)
    except Exception:
        auth.attempt.failed(step, INCOMPLETE)
        reconnect_failure(INCOMPLETE)


async def cleanup_failed_reconnect(identity: ReconnectIdentity, context: UserContext) -> None:
    auth = reconnect_authorization(context)
    if not auth or auth.existing_recipe_user_id:
        return
    try:
        users = await _find_subject(identity, context)
        if len(users) != 1:
            return
        user = users[0]
        recipe_id = _exact_recipe(user, auth.record)
        if not recipe_id or not _is_standalone(user, recipe_id) or (
            auth.created_recipe_user_id is not None and auth.created_recipe_user_id != recipe_id
        ):
            return
        await _delete_standalone(identity, auth, recipe_id, context, allow_metadata=False)
    except Exception:
        _log_cleanup_failure(auth.attempt)


async def _delete_standalone(
    identity: ReconnectIdentity, auth: ReconnectAuthorization, recipe_id: str, context: UserContext,
    *, allow_metadata: bool,
) -> None:
    state = await read_reconnect_state(auth.owner_id, [], context)
    attempts = [entry for entry in state.attempts if entry["identityHash"] == auth.identity_hash]
    if not attempts or any(entry["attemptId"] != auth.attempt.attempt_id for entry in attempts):
        return
    fresh = create_uncached_user_context(context)
    sessions, metadata, internal = await _standalone_state(recipe_id, fresh)
    if sessions or (metadata and not allow_metadata):
        return
    users = await _find_subject(identity, fresh)
    if len(users) != 1 or not _is_standalone(users[0], recipe_id) or _exact_recipe(users[0], auth.record) != recipe_id:
        return
    try:
        await core.delete_user(internal, False, fresh)
        auth.attempt.log("rownd_reconnect_cleanup", "cleanup", "OK")
    except Exception:
        _log_cleanup_failure(auth.attempt)


def _log_cleanup_failure(attempt: ReconnectAttempt) -> None:
    attempt.failed("cleanup", CONFLICT)
    attempt.log("rownd_reconnect_cleanup", "cleanup", CONFLICT)
