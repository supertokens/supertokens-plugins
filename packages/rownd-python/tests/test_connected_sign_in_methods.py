from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from supertokens_python.interfaces import GetUserIdMappingOkResult
from supertokens_python.recipe.session import SessionContainer
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.types import LoginMethod, RecipeUserId

from supertokens_rownd import connected_sign_in_methods as management
from supertokens_rownd import session_authentication as authentication
from supertokens_rownd.errors import RowndSignInMethodError
from supertokens_rownd.types import JsonDict, RowndPluginConfig

pytestmark = pytest.mark.asyncio

OWNER, ALIAS, TENANT = "owner\n🦊\ud800", "rownd", "public"
RETAINED, EMAIL = "pwl-é\u2028", "retained@example.com"
SSO_ID = "dc79532fe4a23301a6ea09c53553485b764ff3bab4ec4b56bccd5b77183600be"
EMAIL_ID = "09347f08f0231dcbafd2c18cd3a3cd5b7eba3e56329bdb838bcd2096c6347556"
PHONE_ID = "dbf793bf4194a36de141a6180871e06b85b62354e81a3410d879c96e4a483d8f"
NOW = 1_795_998_241_000


@pytest.fixture
def account(monkeypatch):
    sso = LoginMethod("thirdparty", ALIAS, [TENANT], "sso@example.com", None,
                      ThirdPartyInfo("subject-🦊\udc00", "google"), None, NOW, False)
    retained = LoginMethod("passwordless", RETAINED, [TENANT], EMAIL, "+15550100100", None, None, NOW, True)
    user = SimpleNamespace(id=ALIAS, is_primary_user=True, login_methods=[sso, retained])
    state = SimpleNamespace(
        now=NOW, events=[], records=[], metadata={"rownd_email_recipe_user_ids": {TENANT: RETAINED}},
        tenant=SimpleNamespace(first_factors=["link-email"]), passwordless=SimpleNamespace(
            contact_config=SimpleNamespace(contact_method="EMAIL"), flow_type="MAGIC_LINK",
        ),
    )
    config = RowndPluginConfig(
        connected_sign_in_methods={"enabled": True}, app_config={"signInMethods": [{"method": "email"}]},
    )

    async def current_user(id_, _):
        return user if id_ in (OWNER, ALIAS, *(method.recipe_user_id.get_as_string() for method in user.login_methods)) else None

    async def immutable(id_, _):
        return OWNER if id_ == ALIAS else id_

    async def clear_session(_):
        state.events.append(("clear_session",))

    session = cast(SessionContainer, SimpleNamespace(
        get_user_id=lambda _: ALIAS, get_tenant_id=lambda _: TENANT, revoke_session=clear_session,
    ))

    async def record(*, before_commit, **target):
        state.events.append(("record",))
        await before_commit()
        if not state.records:
            state.records.append({
                "version": 1, "userId": target["user_id"], "tenantId": target["tenant_id"],
                "recipeUserId": target["recipe_user_id"], "providerId": target["provider_id"],
                "identityHash": target["identity_hash"],
            })

    async def complete(**_):
        state.events.append(("complete",))
        state.records[0]["completed"] = True

    async def revoke(id_, linked, **_):
        state.events.append(("revoke", id_, linked))
        return []

    async def handles(id_, linked, **_):
        state.events.append(("handles", id_, linked))
        return []

    async def disassociate(tenant, recipe, _):
        state.events.append(("disassociate", tenant, recipe.get_as_string()))
        sso.tenant_ids = []
        return SimpleNamespace(status="OK")

    async def delete(id_, *, remove_all_linked_accounts, **_):
        state.events.append(("delete", id_, remove_all_linked_accounts))
        user.login_methods.remove(sso)

    async def list_methods(variant=None, *, include_disconnected=False):
        return await management.list_connected_sign_in_methods(
            session, config, variant, {}, include_disconnected=include_disconnected,
        )

    body: JsonDict = {"method_id": SSO_ID, "expected_user_id": ALIAS, "expected_tenant_id": TENANT}

    async def disconnect(variant=None):
        return await management.disconnect_connected_sign_in_method(session, config, variant, {}, body)

    state.proof = AsyncMock(return_value=authentication.ValidatedPasswordlessAuthentication(
        OWNER, TENANT, RETAINED, "session", EMAIL, NOW - 10_000, NOW + 720_000,
    ))
    monkeypatch.setattr(management, "is_recipe_initialized", lambda _: True)
    monkeypatch.setattr(management, "_reconnect_provider_available", AsyncMock(return_value=True))
    monkeypatch.setattr(management, "read_reconnect_state", AsyncMock(
        side_effect=lambda _, records, __: SimpleNamespace(
            records=records, attempts=[], indexed={entry["identityHash"] for entry in records},
        ),
    ))
    monkeypatch.setattr(management.core, "get_user", current_user)
    monkeypatch.setattr(management.core, "get_user_id_mapping", AsyncMock(return_value=GetUserIdMappingOkResult(OWNER, ALIAS)))
    monkeypatch.setattr(management, "immutable_recipe_user_id", immutable)
    monkeypatch.setattr(management, "get_primary_email_metadata", AsyncMock(side_effect=lambda *_: state.metadata))
    monkeypatch.setattr(management.PasswordlessRecipe, "get_instance", lambda: SimpleNamespace(config=state.passwordless))
    monkeypatch.setattr(management.multitenancy, "get_tenant", AsyncMock(side_effect=lambda *_: state.tenant))
    monkeypatch.setattr(management, "get_disconnected_sign_in_methods", AsyncMock(side_effect=lambda *_: state.records))
    monkeypatch.setattr(management, "record_disconnected_sign_in_method", record)
    monkeypatch.setattr(management, "complete_disconnected_sign_in_method", complete)
    monkeypatch.setattr(management, "assert_retained_passwordless_authentication", state.proof)
    monkeypatch.setattr(management, "get_timestamp_ms", lambda: state.now)
    monkeypatch.setattr(authentication, "get_timestamp_ms", lambda: state.now)
    monkeypatch.setattr(management.session_api, "revoke_all_sessions_for_user", revoke)
    monkeypatch.setattr(management.session_api, "get_all_session_handles_for_user", handles)
    monkeypatch.setattr(management.multitenancy, "disassociate_user_from_tenant", disassociate)
    monkeypatch.setattr(management.core, "delete_user", delete)
    return SimpleNamespace(user=user, state=state, sso=sso, retained=retained, config=config, body=body,
                           list_methods=list_methods, disconnect=disconnect)


async def test_lists_visible_methods_with_node_wire_ids_and_proof_expiry(account):
    for provider in ("guest", "instant"):
        account.user.login_methods.append(LoginMethod(
            "thirdparty", provider, [TENANT], None, None, ThirdPartyInfo("anonymous", provider), None, NOW, False,
        ))
    account.user.login_methods.append(LoginMethod(
        "passwordless", "fake", [TENANT], "fake@stfakeemail.supertokens.com", None, None, None, NOW, False,
    ))
    account.user.login_methods.append(LoginMethod(
        "thirdparty", "other", ["other"], "other@example.com", None, ThirdPartyInfo("other", "apple"), None, NOW, True,
    ))
    # Hashes computed in Node with createHash("sha256").update(JSON.stringify(parts)).
    expected = [
        {"id": SSO_ID, "kind": "sso", "provider": "google", "identifier": "sso@example.com",
         "verified": False, "can_disconnect": True},
        {"id": EMAIL_ID, "kind": "email", "identifier": EMAIL, "verified": True, "can_disconnect": False,
         "disconnect_block_reason": "SIGN_IN_METHOD_READ_ONLY"},
        {"id": PHONE_ID, "kind": "phone", "identifier": "+15550100100", "verified": True, "can_disconnect": False,
         "disconnect_block_reason": "SIGN_IN_METHOD_READ_ONLY"},
    ]
    assert await account.list_methods() == {
        "status": "OK", "user_id": ALIAS, "tenant_id": TENANT, "methods": expected,
        "reauthentication": {"method": "email", "identifier": EMAIL},
        "reauthentication_valid_until": NOW + 590_000, "reauthentication_valid_for_ms": 590_000,
    }
    account.state.now += 590_000
    result = await account.list_methods()
    assert "reauthentication_valid_until" not in result and "reauthentication_valid_for_ms" not in result
    assert result["methods"][0]["disconnect_block_reason"] == "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"


async def test_direct_management_calls_require_opt_in(account, monkeypatch):
    read_user = AsyncMock()
    monkeypatch.setattr(management.core, "get_user", read_user)
    account.config.connected_sign_in_methods = {"enabled": False}
    for operation in (account.list_methods, account.disconnect):
        with pytest.raises(RowndSignInMethodError) as error:
            await operation()
        assert (error.value.error_code, error.value.http_status) == ("SIGN_IN_METHODS_UNAVAILABLE", 404)
    read_user.assert_not_awaited()


@pytest.mark.parametrize(("field", "value", "code"), [
    ("expected_user_id", "other", "SIGN_IN_METHOD_ACCOUNT_CHANGED"),
    ("expected_tenant_id", "other", "SIGN_IN_METHOD_ACCOUNT_CHANGED"),
    ("expected_user_id", "", "SIGN_IN_METHOD_INVALID_REQUEST"),
    ("method_id", "other", "SIGN_IN_METHOD_NOT_FOUND"),
    ("method_id", EMAIL_ID, "SIGN_IN_METHOD_READ_ONLY"),
    ("method_id", PHONE_ID, "SIGN_IN_METHOD_READ_ONLY"),
])
async def test_rejects_invalid_or_read_only_targets_without_writes(account, field, value, code):
    account.body[field] = value
    with pytest.raises(RowndSignInMethodError) as error:
        await account.disconnect()
    assert (error.value.error_code, error.value.http_status) == (code, 409)
    assert not account.state.events


@pytest.mark.parametrize(("condition", "code"), [
    ("unverified", "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"),
    ("ambiguous", "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"),
    ("not primary", "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"),
    ("pending", "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING"),
    ("malformed pending", "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING"),
    ("many tenants", "SIGN_IN_METHOD_MULTIPLE_TENANTS"),
    ("wrong factor", "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"),
    ("phone only", "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"),
    ("variant disables email", "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"),
])
async def test_reports_eligibility_before_proof_or_writes(account, condition, code):
    variant = None
    if condition == "unverified":
        account.retained.verified = False
    elif condition == "ambiguous":
        account.state.metadata = {}
        account.user.login_methods.append(LoginMethod(
            "passwordless", "also", [TENANT], EMAIL, None, None, None, NOW, True,
        ))
    elif condition == "not primary":
        account.user.is_primary_user = False
    elif condition == "pending":
        account.state.metadata["rownd_pending_verification"] = [{"field": "email"}]
    elif condition == "malformed pending":
        account.state.metadata["rownd_pending_verification"] = [None]
    elif condition == "many tenants":
        account.sso.tenant_ids.append("other")
    elif condition == "wrong factor":
        account.state.tenant.first_factors = ["otp-email"]
    elif condition == "phone only":
        account.state.passwordless.contact_config.contact_method = "PHONE"
    else:
        variant = "no-email"
        account.config.sub_brands[variant] = {"signInMethods": [{"method": "google"}]}
    with pytest.raises(RowndSignInMethodError) as error:
        await account.disconnect(variant)
    assert (error.value.error_code, error.value.http_status) == (code, 409)
    account.state.proof.assert_not_awaited()
    assert not account.state.events
    row = (await account.list_methods(variant))["methods"][0]
    assert not row["can_disconnect"] and row["disconnect_block_reason"] == code


@pytest.mark.parametrize("at_commit", [False, True])
async def test_requires_fresh_proof_at_intent_commit(account, at_commit):
    proof = account.state.proof.return_value
    denied = RowndSignInMethodError("SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED", 403, "Sign in again")
    account.state.proof.side_effect = [proof, denied] if at_commit else [denied]
    with pytest.raises(RowndSignInMethodError) as error:
        await account.disconnect()
    assert error.value.http_status == 403
    assert account.state.events == ([("record",)] if at_commit else [])
    assert account.state.records == []


@pytest.mark.parametrize("primary", [True, False])
async def test_orders_intent_and_account_scoped_revocation_around_recipe_removal(account, primary):
    target = OWNER if primary else "secondary"
    if not primary:
        account.sso.recipe_user_id = RecipeUserId(target)
    assert await account.disconnect() == {"status": "OK", "signed_out": True}
    aliases = [(OWNER, True), (ALIAS, True)]
    recipes = [(RETAINED, False)] if primary else [(target, False), (RETAINED, False)]
    ids = aliases + recipes
    revokes = [("revoke", *entry) for entry in ids]
    assert account.state.events == [
        ("record",), *revokes,
        *([] if primary else [("disassociate", TENANT, target)]),
        ("delete", target, False), *revokes, ("clear_session",),
        *(("handles", *entry) for entry in ids), ("complete",),
    ]
    assert account.state.records[0]["completed"]


@pytest.mark.parametrize("change", ["expired", "retained email", "target tenant"])
async def test_rechecks_eligibility_and_proof_after_initial_revocation(account, monkeypatch, change):
    revoke = management.session_api.revoke_all_sessions_for_user

    async def revoke_and_change(*args, **kwargs):
        if change == "expired":
            account.state.now = NOW + 590_000
        elif change == "retained email":
            account.retained.email = "changed@example.com"
        else:
            account.sso.tenant_ids = [TENANT, "other"]
        return await revoke(*args, **kwargs)

    monkeypatch.setattr(management.session_api, "revoke_all_sessions_for_user", revoke_and_change)
    with pytest.raises(RowndSignInMethodError) as error:
        await account.disconnect()
    assert error.value.http_status == (403 if change == "expired" else 409)
    assert not account.state.records[0].get("completed")
    assert {event[0] for event in account.state.events} == {"record", "revoke"}


@pytest.mark.parametrize("failure", ["delete", "verification", "completion"])
async def test_keeps_recovery_checkpoint_until_all_steps_succeed(account, monkeypatch, failure):
    account.sso.recipe_user_id = RecipeUserId("secondary")
    failing = AsyncMock(side_effect=RuntimeError("interrupted"))
    with monkeypatch.context() as patch:
        if failure == "delete":
            patch.setattr(management.core, "delete_user", failing)
        elif failure == "verification":
            patch.setattr(management.session_api, "get_all_session_handles_for_user", AsyncMock(return_value=["racing-session"]))
        else:
            patch.setattr(management, "complete_disconnected_sign_in_method", failing)
        with pytest.raises(RowndSignInMethodError if failure == "verification" else RuntimeError):
            await account.disconnect()
    assert not account.state.records[0].get("completed")
    pending = next(row for row in (await account.list_methods())["methods"] if row["kind"] == "sso")
    assert pending["id"] == SSO_ID and pending["pending_disconnect"] and pending["can_disconnect"] and pending["verified"]
    if failure == "delete":
        assert account.sso.tenant_ids == []
    else:
        assert "identifier" not in pending
    assert await account.disconnect() == {"status": "OK", "signed_out": True}
    assert SSO_ID not in [row["id"] for row in (await account.list_methods())["methods"]]
    assert [event for event in account.state.events if event[0] == "delete"] == [("delete", "secondary", False)]
    with pytest.raises(RowndSignInMethodError) as error:
        await account.disconnect()
    assert error.value.error_code == "SIGN_IN_METHOD_ALREADY_DISCONNECTED"

    # Core returning a live suppressed method does not reopen a completed operation.
    account.sso.tenant_ids = [TENANT]
    account.user.login_methods.append(account.sso)
    assert not any(row["kind"] == "sso" for row in (await account.list_methods())["methods"])
    row = next(row for row in (await account.list_methods(include_disconnected=True))["methods"] if row["kind"] == "sso")
    assert row["disconnect_block_reason"] == "SIGN_IN_METHOD_ALREADY_DISCONNECTED"
    assert row["disconnected"] and row["pending_reconnect"] and row["can_reconnect"]
    assert "pending_disconnect" not in row and "identifier" not in row


async def test_recovery_is_tenant_scoped_and_still_requires_retained_email(account, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(management, "complete_disconnected_sign_in_method", AsyncMock(side_effect=RuntimeError))
        with pytest.raises(RuntimeError):
            await account.disconnect()
    account.state.records.append({**account.state.records[0], "tenantId": "other", "identityHash": "other"})
    account.retained.verified = False
    rows = (await account.list_methods())["methods"]
    assert [row for row in rows if row["kind"] == "sso"] == [{
        "id": SSO_ID, "kind": "sso", "provider": "google", "verified": True, "pending_disconnect": True,
        "can_disconnect": False, "disconnect_block_reason": "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED",
    }]


@pytest.mark.parametrize(("pending", "retained", "fresh", "reason"), [
    (True, False, False, "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING"),
    (False, False, False, "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"),
    (False, True, False, "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"),
    (False, True, True, "SIGN_IN_METHOD_PROVIDER_UNAVAILABLE"),
])
async def test_disconnected_list_checks_reconnect_eligibility_in_order(
    account, monkeypatch, pending, retained, fresh, reason,
):
    await account.disconnect()
    account.retained.verified = retained
    if pending:
        account.state.metadata["rownd_pending_verification"] = [{"tenantId": TENANT, "field": "email"}]
    if not fresh:
        account.state.now += 600_000
    provider = AsyncMock(return_value=False)
    monkeypatch.setattr(management, "_reconnect_provider_available", provider)
    row = next(row for row in (await account.list_methods(include_disconnected=True))["methods"] if row["kind"] == "sso")
    assert not row["can_reconnect"] and row["reconnect_block_reason"] == reason
    assert provider.await_count == int(pending is False and retained and fresh)


@pytest.mark.parametrize("linked_tenants", [["other"], [TENANT]], ids=["other-tenant", "session-tenant"])
async def test_pending_reconnect_requires_linked_method_in_session_tenant(account, linked_tenants):
    await account.disconnect()
    account.sso.tenant_ids = linked_tenants
    account.user.login_methods.append(account.sso)
    row = next(row for row in (await account.list_methods(include_disconnected=True))["methods"] if row["kind"] == "sso")
    assert row["disconnected"] and row["can_reconnect"]
    assert ("pending_reconnect" in row) is (TENANT in linked_tenants)


@pytest.mark.parametrize("provider_type,available", [("oauth2", True), ("saml", False)])
async def test_ambiguous_client_reconnect_availability_checks_provider_type(monkeypatch, provider_type, available):
    from supertokens_python.recipe.thirdparty import ProviderClientConfig, ProviderConfig, ProviderInput, ThirdPartyRecipe
    from supertokens_python.recipe.thirdparty.exceptions import ClientTypeNotFoundError

    provider_id = "custom-provider"
    static = ProviderInput(ProviderConfig(third_party_id=provider_id, clients=[
        ProviderClientConfig(client_type="web", client_id="web-id"),
        ProviderClientConfig(client_type="native", client_id="native-id"),
    ]))
    monkeypatch.setattr(ThirdPartyRecipe, "get_instance", lambda: SimpleNamespace(providers=[static]))
    monkeypatch.setattr(management, "is_recipe_initialized", lambda _: True)
    monkeypatch.setattr(management.multitenancy, "get_tenant", AsyncMock(
        return_value=SimpleNamespace(third_party_providers=[]),
    ))
    get_provider = AsyncMock(side_effect=[
        ClientTypeNotFoundError("please provide exactly one client config or pass clientType or tenantId"),
        SimpleNamespace(provider_type=provider_type),
    ])
    monkeypatch.setattr(management.thirdparty, "get_provider", get_provider)
    assert await management._reconnect_provider_available(TENANT, provider_id, {}) is available
    assert get_provider.await_count == 2
