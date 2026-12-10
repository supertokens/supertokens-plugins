from __future__ import annotations

from dataclasses import dataclass
from typing import NoReturn, Optional

from supertokens_python import asyncio as core, is_recipe_initialized
from supertokens_python.interfaces import GetUserIdMappingOkResult
from supertokens_python.recipe.multitenancy import asyncio as multitenancy
from supertokens_python.recipe.passwordless.recipe import PasswordlessRecipe
from supertokens_python.recipe.session import SessionContainer, asyncio as session_api
from supertokens_python.recipe.thirdparty import asyncio as thirdparty
from supertokens_python.recipe.thirdparty.exceptions import ClientTypeNotFoundError
from supertokens_python.recipe.thirdparty.providers.config_utils import merge_providers_from_core_and_static
from supertokens_python.recipe.thirdparty.recipe import ThirdPartyRecipe
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.types import LoginMethod, User
from supertokens_python.types.base import UserContext
from supertokens_python.utils import get_timestamp_ms

from .config import is_email_sign_in_enabled
from .constants import PUBLIC_TENANT_ID
from .disconnected_sign_in_identities import (
    DisconnectedSignInMethod,
    complete_disconnected_sign_in_method,
    get_disconnected_sign_in_methods,
    hash_sign_in_identity_parts,
    read_reconnect_state,
    real_provider,
    record_disconnected_sign_in_method,
    sign_in_identity_hash,
)
from .errors import DisconnectedSignInMethodError, RowndSignInMethodError
from .rownd_compatibility import is_supertokens_fake_email, resolve_canonical_email_for_tenant
from .session_authentication import (
    SIGN_IN_METHOD_AUTHENTICATION_MAX_AGE_MS,
    assert_retained_passwordless_authentication,
    assert_retained_passwordless_authentication_fresh,
    immutable_recipe_user_id,
)
from .sign_in_method_policy_log import log_policy_event
from .supertokens_repository import get_primary_email_metadata
from .types import JsonDict, JsonList, RowndPluginConfig
from .utils import clear_supertokens_core_call_cache


@dataclass(frozen=True)
class _RetainedEmail:
    email: str
    recipe_user_id: str


@dataclass(frozen=True)
class _State:
    user: User
    owner: str
    mapping: Optional[tuple[str, str, Optional[str]]]
    tenant_id: str
    retained: Optional[_RetainedEmail]
    pending_email: bool
    records: list[DisconnectedSignInMethod]

    def sso_id(self, identity_hash: str) -> str:
        return hash_sign_in_identity_parts(self.owner, self.tenant_id, "thirdparty", identity_hash)

    def contact_id(self, method: LoginMethod, kind: str) -> str:
        return hash_sign_in_identity_parts(
            self.owner, self.tenant_id, method.recipe_id, method.recipe_user_id.get_as_string(), kind,
        )

    def sso_hash(self, provider: ThirdPartyInfo) -> str:
        return sign_in_identity_hash(self.tenant_id, provider.id, provider.user_id)

    def checkpoint_for(self, provider: ThirdPartyInfo) -> Optional[DisconnectedSignInMethod]:
        identity = self.sso_hash(provider)
        return next((record for record in self.records if record["identityHash"] == identity), None)


def _conflict(message: str = "The account changed. Reload your sign-in methods before retrying.") -> NoReturn:
    raise RowndSignInMethodError("SIGN_IN_METHOD_ACCOUNT_CHANGED", 409, message)


def _real_sso(method: LoginMethod) -> Optional[ThirdPartyInfo]:
    provider = method.third_party
    return provider if method.recipe_id == "thirdparty" and provider and real_provider(provider.id) else None


def connected_sign_in_methods_are_available(config: RowndPluginConfig) -> bool:
    return config.connected_sign_in_methods["enabled"] and all(
        is_recipe_initialized(recipe)
        for recipe in ("session", "usermetadata", "passwordless", "accountlinking", "multitenancy")
    )


def assert_connected_sign_in_methods_enabled(config: RowndPluginConfig) -> None:
    if not connected_sign_in_methods_are_available(config):
        raise RowndSignInMethodError(
            "SIGN_IN_METHODS_UNAVAILABLE", 404, "Connected sign-in methods are not available.",
        )


async def _retained_email_is_enabled(
    config: RowndPluginConfig, tenant_id: str, app_variant_id: Optional[str], context: UserContext,
) -> bool:
    if not is_email_sign_in_enabled(config, app_variant_id):
        return False
    passwordless = PasswordlessRecipe.get_instance().config
    if passwordless.contact_config.contact_method == "PHONE":
        return False
    tenant = await multitenancy.get_tenant(tenant_id, context)
    if tenant is None:
        return False
    factors = {
        "MAGIC_LINK": {"link-email"},
        "USER_INPUT_CODE": {"otp-email"},
        "USER_INPUT_CODE_AND_MAGIC_LINK": {"link-email", "otp-email"},
    }[passwordless.flow_type]
    return tenant.first_factors is None or not factors.isdisjoint(tenant.first_factors)


async def _read_state(
    session: SessionContainer, config: RowndPluginConfig, app_variant_id: Optional[str], context: UserContext,
) -> _State:
    clear_supertokens_core_call_cache(context)
    user = await core.get_user(session.get_user_id(context), context)
    if user is None:
        _conflict()
    owner = await immutable_recipe_user_id(user.id, context)
    mapping = await core.get_user_id_mapping(owner, "SUPERTOKENS", context)
    mapping_snapshot = None
    if isinstance(mapping, GetUserIdMappingOkResult):
        if mapping.supertokens_user_id != owner or mapping.external_user_id != user.id:
            _conflict()
        mapping_snapshot = (mapping.supertokens_user_id, mapping.external_user_id, mapping.external_user_info)
    tenant_id = session.get_tenant_id(context)
    metadata = await get_primary_email_metadata(user, context, tenant_id)
    canonical = resolve_canonical_email_for_tenant(user, metadata, tenant_id, passwordless_only=True)
    retained = None
    if canonical["status"] == "SELECTED" and len(canonical["recipe_user_ids"]) == 1:
        (canonical_id,) = canonical["recipe_user_ids"]
        canonical_methods = [
            method for method in user.login_methods
            if method.recipe_user_id.get_as_string() == canonical_id and method.recipe_id == "passwordless"
            and method.verified and tenant_id in method.tenant_ids
            and method.email and not is_supertokens_fake_email(method.email)
        ]
        if len(canonical_methods) == 1 and await _retained_email_is_enabled(config, tenant_id, app_variant_id, context):
            email = canonical_methods[0].email
            if email:
                retained = _RetainedEmail(email, await immutable_recipe_user_id(canonical_id, context))
    pending = metadata.get("rownd_pending_verification")
    pending_email = "rownd_pending_verification" in metadata and (
        not isinstance(pending, list) or any(
            not isinstance(entry, dict)
            or (
                (entry.get("tenantId") == tenant_id
                 or (entry.get("tenantId") is None and tenant_id == PUBLIC_TENANT_ID))
                and entry.get("field") == "email"
            )
            for entry in pending
        )
    )
    records = [
        record for record in await get_disconnected_sign_in_methods(owner, context)
        if record["tenantId"] == tenant_id
    ]
    return _State(user, owner, mapping_snapshot, tenant_id, retained, pending_email, records)


def _retained_factor_block_reason(state: _State) -> Optional[str]:
    if state.pending_email:
        return "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING"
    if state.retained is None or not state.user.is_primary_user:
        return "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"
    return None


def _block_reason(state: _State, method: LoginMethod) -> Optional[str]:
    provider = _real_sso(method)
    if provider is None:
        return "SIGN_IN_METHOD_READ_ONLY"
    checkpoint = state.checkpoint_for(provider)
    if checkpoint and checkpoint["providerId"] == provider.id and checkpoint.get("completed"):
        return "SIGN_IN_METHOD_ALREADY_DISCONNECTED"
    if method.tenant_ids != [state.tenant_id] and not (checkpoint and not method.tenant_ids):
        return "SIGN_IN_METHOD_MULTIPLE_TENANTS"
    return _retained_factor_block_reason(state)


def _is_visible(state: _State, method: LoginMethod) -> bool:
    if state.tenant_id in method.tenant_ids:
        return True
    provider = _real_sso(method)
    return not method.tenant_ids and provider is not None and state.checkpoint_for(provider) is not None


def _method_rows(state: _State, reauth_reason: Optional[str], hidden: set[str]) -> list[JsonDict]:
    methods: list[JsonDict] = []
    for method in state.user.login_methods:
        if not _is_visible(state, method):
            continue
        reason = _block_reason(state, method) or reauth_reason
        row: JsonDict = {"verified": method.verified, "can_disconnect": reason is None}
        if reason:
            row["disconnect_block_reason"] = reason
        email = method.email if method.email and not is_supertokens_fake_email(method.email) else None
        provider = _real_sso(method)
        if provider:
            if state.sso_hash(provider) in hidden:
                continue
            checkpoint = state.checkpoint_for(provider)
            if checkpoint and not checkpoint.get("completed"):
                row.update(verified=True, pending_disconnect=True)
            row.update(id=state.sso_id(state.sso_hash(provider)), kind="sso", provider=provider.id)
            if email:
                row["identifier"] = email
            methods.append(row)
        else:
            if method.recipe_id in {"passwordless", "emailpassword"} and email:
                methods.append({**row, "id": state.contact_id(method, "email"), "kind": "email", "identifier": email})
            if method.recipe_id == "passwordless" and method.phone_number:
                methods.append({
                    **row, "id": state.contact_id(method, "phone"), "kind": "phone", "identifier": method.phone_number,
                })
    for record in state.records:
        method_id = state.sso_id(record["identityHash"])
        if record.get("completed") or any(row["id"] == method_id for row in methods):
            continue
        live = next((method for method in state.user.login_methods
                     if (provider := _real_sso(method)) and state.sso_hash(provider) == record["identityHash"]), None)
        reason = (_block_reason(state, live) if live else _retained_factor_block_reason(state)) or reauth_reason
        # A deleted recipe can still owe revocation or final verification.
        row = {
            "id": method_id, "kind": "sso", "provider": record["providerId"],
            "verified": True, "pending_disconnect": True, "can_disconnect": reason is None,
        }
        if reason:
            row["disconnect_block_reason"] = reason
        methods.append(row)
    return methods


async def list_connected_sign_in_methods(
    session: SessionContainer, config: RowndPluginConfig, app_variant_id: Optional[str], context: UserContext,
    *, include_disconnected: bool = False,
) -> JsonDict:
    assert_connected_sign_in_methods_enabled(config)
    state = await _read_state(session, config, app_variant_id, context)
    reconnect = await read_reconnect_state(state.owner, state.records, context)
    disconnected = [record for record in reconnect.records
                    if record["tenantId"] == state.tenant_id and record.get("completed")]
    valid_until = None
    if state.retained:
        try:
            proof = await assert_retained_passwordless_authentication(
                session, state.owner, state.tenant_id, state.retained.recipe_user_id, state.retained.email, context,
            )
            valid_until = min(proof.authenticated_at + SIGN_IN_METHOD_AUTHENTICATION_MAX_AGE_MS, proof.session_expires_at)
        except RowndSignInMethodError as error:
            if error.error_code != "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED":
                raise
    valid_for = max(0, valid_until - get_timestamp_ms()) if valid_until is not None else 0
    reauth_reason = None if valid_for > 0 else "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"
    methods: JsonList = [*_method_rows(state, reauth_reason, {record["identityHash"] for record in disconnected})]
    if include_disconnected:
        providers: dict[str, bool] = {}
        linked = {state.sso_hash(provider) for method in state.user.login_methods
                  if state.tenant_id in method.tenant_ids and (provider := _real_sso(method))}
        pending = {entry["identityHash"] for entry in reconnect.attempts}
        for record in disconnected:
            hash_, provider_id = record["identityHash"], record["providerId"]
            reason = _retained_factor_block_reason(state) or reauth_reason
            if reason is None:
                if provider_id not in providers:
                    providers[provider_id] = await _reconnect_provider_available(state.tenant_id, provider_id, context)
                if not providers[provider_id]:
                    reason = "SIGN_IN_METHOD_PROVIDER_UNAVAILABLE"
            row: JsonDict = {
                "id": state.sso_id(hash_), "kind": "sso", "provider": provider_id, "verified": True,
                "can_disconnect": False, "disconnect_block_reason": "SIGN_IN_METHOD_ALREADY_DISCONNECTED",
                "disconnected": True, "can_reconnect": reason is None,
            }
            if reason is not None:
                row["reconnect_block_reason"] = reason
            if hash_ in linked or hash_ in pending or hash_ not in reconnect.indexed:
                row["pending_reconnect"] = True
            methods.append(row)
    result: JsonDict = {
        "status": "OK", "user_id": state.user.id, "tenant_id": state.tenant_id,
        "methods": methods,
        "reauthentication": {"method": "email", "identifier": state.retained.email} if state.retained else None,
    }
    if valid_for > 0:
        result.update(reauthentication_valid_until=valid_until, reauthentication_valid_for_ms=valid_for)
    return result


async def _reconnect_provider_available(tenant_id: str, provider_id: str, context: UserContext) -> bool:
    if not is_recipe_initialized("thirdparty"):
        return False
    try:
        provider = await thirdparty.get_provider(tenant_id, provider_id, user_context=context)
        return provider is not None and provider.provider_type == "oauth2"
    except ClientTypeNotFoundError as error:
        if error.message != "please provide exactly one client config or pass clientType or tenantId":
            raise
        # Both OAuth2 and SAML can require a client type; resolve one configured client.
        tenant = await multitenancy.get_tenant(tenant_id, context)
        if tenant is None:
            return False
        providers = merge_providers_from_core_and_static(
            tenant.third_party_providers, ThirdPartyRecipe.get_instance().providers, tenant_id == PUBLIC_TENANT_ID,
        )
        clients = next((provider.config.clients for provider in providers if provider.config.third_party_id == provider_id), None)
        client_type = next((client.client_type for client in clients or [] if client.client_type is not None), None)
        if client_type is None:
            return False
        provider = await thirdparty.get_provider(tenant_id, provider_id, client_type, context)
        return provider is not None and provider.provider_type == "oauth2"


def _matches_method_id(state: _State, method: LoginMethod, method_id: str) -> bool:
    provider = _real_sso(method)
    if provider:
        return state.sso_id(state.sso_hash(provider)) == method_id
    return bool(
        (method.email and state.contact_id(method, "email") == method_id)
        or (method.phone_number and state.contact_id(method, "phone") == method_id)
    )


async def disconnect_connected_sign_in_method(
    session: SessionContainer, config: RowndPluginConfig, app_variant_id: Optional[str],
    context: UserContext, body: JsonDict,
) -> JsonDict:
    assert_connected_sign_in_methods_enabled(config)
    method_id, expected_user, expected_tenant = (
        body.get("method_id"), body.get("expected_user_id"), body.get("expected_tenant_id"),
    )
    if (
        not isinstance(method_id, str) or not method_id
        or not isinstance(expected_user, str) or not expected_user
        or not isinstance(expected_tenant, str) or not expected_tenant
    ):
        raise RowndSignInMethodError(
            "SIGN_IN_METHOD_INVALID_REQUEST", 409, "Method and expected account and tenant are required.",
        )
    state = await _read_state(session, config, app_variant_id, context)
    if (expected_user, expected_tenant) != (state.user.id, state.tenant_id):
        _conflict()
    selected = next((
        method for method in state.user.login_methods
        if _is_visible(state, method) and _matches_method_id(state, method, method_id)
    ), None)
    reconnect = await read_reconnect_state(state.owner, state.records, context)
    checkpoint = next((record for record in reconnect.records if record["tenantId"] == state.tenant_id
                       and state.sso_id(record["identityHash"]) == method_id), None)
    if selected is None and checkpoint is None:
        raise RowndSignInMethodError(
            "SIGN_IN_METHOD_NOT_FOUND", 409, "This sign-in method does not belong to the current account.",
        )
    if checkpoint and checkpoint.get("completed"):
        raise RowndSignInMethodError(
            "SIGN_IN_METHOD_ALREADY_DISCONNECTED", 409, "This sign-in method was already disconnected.",
        )
    reason = _block_reason(state, selected) if selected else _retained_factor_block_reason(state)
    if reason:
        raise RowndSignInMethodError(reason, 409, "This sign-in method cannot be disconnected.")
    retained = state.retained
    if retained is None:
        _conflict()
    proof_args = (session, state.owner, state.tenant_id, retained.recipe_user_id, retained.email, context)
    proof = await assert_retained_passwordless_authentication(*proof_args)
    if checkpoint:
        recipe_id, provider_id, identity_hash = (
            checkpoint["recipeUserId"], checkpoint["providerId"], checkpoint["identityHash"],
        )
    else:
        provider = _real_sso(selected) if selected else None
        if selected is None or provider is None:
            _conflict()
        recipe_id = await immutable_recipe_user_id(selected.recipe_user_id.get_as_string(), context)
        provider_id, identity_hash = provider.id, state.sso_hash(provider)

    async def verify() -> Optional[LoginMethod]:
        fresh = await _read_state(session, config, app_variant_id, context)
        if (
            fresh.owner != state.owner or fresh.user.id != state.user.id or not fresh.user.is_primary_user
            or fresh.mapping != state.mapping or fresh.retained != retained or fresh.pending_email
        ):
            _conflict()
        matching = [
            method for method in fresh.user.login_methods
            if (provider := _real_sso(method)) and fresh.sso_hash(provider) == identity_hash
        ]
        if len(matching) > 1:
            _conflict()
        method = matching[0] if matching else None
        if method and (
            any(tenant != state.tenant_id for tenant in method.tenant_ids)
            or await immutable_recipe_user_id(method.recipe_user_id.get_as_string(), context) != recipe_id
        ):
            _conflict()
        target_owner = await core.get_user(recipe_id, context)
        if target_owner and await immutable_recipe_user_id(target_owner.id, context) != state.owner:
            _conflict()
        return method

    async def before_intent_commit() -> None:
        nonlocal proof
        await verify()
        proof = await assert_retained_passwordless_authentication(*proof_args)

    owner_ids = {state.owner, state.user.id}
    session_ids = dict.fromkeys((
        state.owner, state.user.id, recipe_id,
        *(method.recipe_user_id.get_as_string() for method in state.user.login_methods),
    ))

    async def revoke_account_sessions() -> None:
        # Only owner IDs may fan out to linked recipes; literal sessions need separate cleanup.
        for id_ in session_ids:
            await session_api.revoke_all_sessions_for_user(id_, id_ in owner_ids, user_context=context)

    step = "intent"
    try:
        await record_disconnected_sign_in_method(
            user_id=state.owner, tenant_id=state.tenant_id, recipe_user_id=recipe_id,
            provider_id=provider_id, identity_hash=identity_hash, context=context, before_commit=before_intent_commit,
        )
        step = "revoke_before_removal"
        assert_retained_passwordless_authentication_fresh(proof)
        await revoke_account_sessions()
        step = "disassociate"
        method = await verify()
        if recipe_id != state.owner:
            if method and state.tenant_id in method.tenant_ids:
                assert_retained_passwordless_authentication_fresh(proof)
                removed = await multitenancy.disassociate_user_from_tenant(state.tenant_id, method.recipe_user_id, context)
                if removed.status != "OK":
                    _conflict("Credential tenant removal did not complete; retry after signing in with email.")
            method = await verify()
            if method and state.tenant_id in method.tenant_ids:
                _conflict("Credential tenant removal is incomplete.")
        step = "delete_recipe"
        if method:
            # Recipe-only deletion preserves the primary anchor's roles and TOTP.
            assert_retained_passwordless_authentication_fresh(proof)
            await core.delete_user(recipe_id, remove_all_linked_accounts=False, user_context=context)
        if await verify():
            _conflict("Credential removal is incomplete.")
        step = "revoke_after_removal"
        assert_retained_passwordless_authentication_fresh(proof)
        await revoke_account_sessions()
        # The request-bound SDK session clears cookies or header tokens even if already revoked.
        await session.revoke_session(context)
        clear_supertokens_core_call_cache(context)
        for id_ in session_ids:
            if await session_api.get_all_session_handles_for_user(id_, id_ in owner_ids, user_context=context):
                _conflict("Account session revocation is incomplete; retry after signing in with email.")
        step = "complete"
        if await verify():
            _conflict("Credential removal is incomplete.")
        await complete_disconnected_sign_in_method(
            user_id=state.owner, tenant_id=state.tenant_id, recipe_user_id=recipe_id,
            provider_id=provider_id, identity_hash=identity_hash, context=context,
        )
    except Exception as error:
        code = (
            error.code if isinstance(error, DisconnectedSignInMethodError) else
            error.error_code if isinstance(error, RowndSignInMethodError) else "SIGN_IN_METHOD_OPERATION_INCOMPLETE"
        )
        log_policy_event("rownd_disconnect_step_failed", code, step, state.owner,
                         tenant_id=state.tenant_id, provider_id=provider_id)
        raise
    log_policy_event("rownd_disconnect_completed", "OK", step, state.owner,
                     tenant_id=state.tenant_id, provider_id=provider_id)
    return {"status": "OK", "signed_out": True}
