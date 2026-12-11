from __future__ import annotations

import base64
import hmac
import json
import time
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from supertokens_python.asyncio import create_user_id_mapping, get_user
from supertokens_python.interfaces import CreateUserIdMappingOkResult
from supertokens_python.recipe.accountlinking import asyncio as linking
from supertokens_python.recipe.emailverification import asyncio as verification
from supertokens_python.recipe.emailverification.interfaces import CreateEmailVerificationTokenOkResult
from supertokens_python.recipe.multitenancy import asyncio as tenants
from supertokens_python.recipe.passwordless import asyncio as passwordless
from supertokens_python.recipe.session import asyncio as sessions
from supertokens_python.recipe.thirdparty import asyncio as thirdparty
from supertokens_python.recipe.thirdparty.interfaces import ManuallyCreateOrUpdateUserOkResult
from supertokens_python.recipe.thirdparty.types import UserInfo, UserInfoEmail
from supertokens_python.recipe.totp import asyncio as totp
from supertokens_python.recipe.totp.types import CreateDeviceOkResult
from supertokens_python.recipe.usermetadata import asyncio as metadata
from supertokens_python.recipe.userroles import asyncio as roles
from supertokens_python.querier import Querier

from conftest import auth_headers, make_client
from test_disconnect_policy_integration import _email_sign_in, _google_sign_in
from supertokens_rownd import connected_sign_in_methods as management
from supertokens_rownd import session_authentication as authentication
from supertokens_rownd.constants import PASSWORDLESS_RECEIPT_BINDING
from supertokens_rownd.disconnected_sign_in_identities import get_disconnected_sign_in_methods
from supertokens_rownd.errors import DisconnectedSignInMethodError

pytestmark = pytest.mark.asyncio

APP_CONFIG = "/auth/plugin/rownd/app-config"
METHODS = "/auth/plugin/rownd/user/sign-in-methods"
DISCONNECT = METHODS + "/disconnect"


@pytest.fixture
async def connected_account(rownd_client, request):
    primary_sso, mode, with_totp = getattr(request, "param", (True, "compatibility", False))
    core_url = request.getfixturevalue("memory_core_url" if with_totp else "core_url")
    suffix = uuid4().hex
    subject, alias = "subject-" + suffix, "rownd-" + suffix
    sso_email, email = f"sso-{suffix}@example.com", f"retained-{suffix}@example.com"
    enabled = True

    async def resolve_config(context):
        return {"connected_sign_in_methods": {"enabled": enabled and context["tenant_id"] == "public"}}

    def disable():
        nonlocal enabled
        enabled = False

    client = make_client(
        core_url, rownd_client, provider_override=_provider(subject, sso_email), raise_server_exceptions=True,
        enable_user_roles=True, enable_email_verification=True, enable_totp=with_totp,
        plugin_config={
            "app_config": {"signInMethods": [{"method": "email"}]}, "resolve_config": resolve_config,
            "metadata_mode": mode, "disable_rownd_user_migration": mode == "canonical",
            "connected_sign_in_methods": {"enabled": mode == "canonical"},
        },
    )
    sso = await thirdparty.manually_create_or_update_user("public", "google", subject, sso_email, True)
    assert isinstance(sso, ManuallyCreateOrUpdateUserOkResult)
    retained = await passwordless.signinup("public", email=email, phone_number=None)
    primary, secondary = (sso, retained) if primary_sso else (retained, sso)
    owner = primary.recipe_user_id.get_as_string()
    assert (await linking.create_primary_user(primary.recipe_user_id)).status == "OK"
    assert (await linking.link_accounts(secondary.recipe_user_id, owner)).status == "OK"
    assert isinstance(await create_user_id_mapping(owner, alias, force=True), CreateUserIdMappingOkResult)
    user = await get_user(alias)
    assert user is not None
    kept_recipe = next(method.recipe_user_id for method in user.login_methods if method.recipe_id == "passwordless")
    token = await verification.create_email_verification_token("public", kept_recipe, email)
    if isinstance(token, CreateEmailVerificationTokenOkResult):
        await verification.verify_email_using_token("public", token.token, attempt_account_linking=False)
    assert await verification.is_email_verified(kept_recipe, email)
    await metadata.update_user_metadata(owner, {
        "rownd_email_recipe_user_ids": {"public": kept_recipe.get_as_string()},
        "profile_fixture": "preserved",
    })
    return client, owner, alias, email, sso.recipe_user_id, kept_recipe, disable


def _provider(subject, email):
    def override(provider):
        async def exchange(redirect_uri_info, user_context):
            return {"access_token": "fixture-oauth-token"}

        async def user_info(oauth_tokens, user_context):
            return UserInfo(oauth_tokens.get("fixture_subject", subject),
                            UserInfoEmail(oauth_tokens.get("fixture_email", email), True))

        provider.exchange_auth_code_for_oauth_tokens = exchange
        provider.get_user_info = user_info
        return provider

    return override


def _listed(client, headers):
    response = client.get(METHODS, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def _disconnect(client, headers, alias, method_id, *, tenant="public"):
    response = client.post(DISCONNECT, headers=headers, json={
        "method_id": method_id, "expected_user_id": alias, "expected_tenant_id": tenant,
    })
    assert response.headers["cache-control"] == "no-store"
    return response


async def _email_headers(client, email, stale_headers=None):
    response = await _email_sign_in(client, email, stale_headers)
    assert response.json()["status"] == "OK", response.text
    return auth_headers(response.headers["st-access-token"])


@pytest.mark.parametrize("connected_account", [
    pytest.param((primary, mode, False), id=f"{mode}-{'primary' if primary else 'secondary'}")
    for mode in ("compatibility", "dual-write", "canonical") for primary in (True, False)
], indirect=True)
async def test_removes_only_the_sso_recipe_and_preserves_account(connected_account):
    client, owner, alias, email, sso_recipe, retained_recipe, disable = connected_account
    role = f"profile-reader-{uuid4().hex}"
    await roles.create_new_role_or_add_permissions(role, ["profile:read"])
    await roles.add_role_to_user("public", alias, role)
    other_tenant = f"other-{uuid4().hex}"
    await tenants.create_or_update_tenant(other_tenant, None)
    await tenants.associate_user_to_tenant(other_tenant, retained_recipe)
    email_headers = await _email_headers(client, email)
    unrelated = await passwordless.signinup(other_tenant, email=f"{uuid4().hex}@example.com", phone_number=None)
    other_session = await sessions.create_new_session_without_request_response(other_tenant, retained_recipe)
    unrelated_session = await sessions.create_new_session_without_request_response(other_tenant, unrelated.recipe_user_id)
    capability = client.get(APP_CONFIG)
    assert capability.headers["cache-control"] == "no-store"
    assert capability.json()["plugin_capabilities"] == {
        "connected_sign_in_methods": {"version": 1, "reconnect": {"version": 1}},
    }
    native = _google_sign_in(client)
    assert native.json()["status"] == "OK", native.text
    sso_headers = auth_headers(native.headers["st-access-token"])
    listed = _listed(client, sso_headers)
    assert listed["user_id"] == alias and listed["tenant_id"] == "public"
    assert listed["reauthentication"] == {"method": "email", "identifier": email}
    sso = next(method for method in listed["methods"] if method["kind"] == "sso")
    assert sso["provider"] == "google"
    assert sso["disconnect_block_reason"] == "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"
    denied = _disconnect(client, sso_headers, alias, sso["id"])
    assert denied.status_code == 403
    assert denied.json() == {
        "status": "ERROR", "code": 403, "error_code": "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED",
        "message": "Sign out and sign in with the retained email before disconnecting this method.",
        "reauthentication": {"method": "email", "identifier": email},
    }
    assert not await get_disconnected_sign_in_methods(owner)

    listed = _listed(client, email_headers)
    assert 0 < listed["reauthentication_valid_for_ms"] <= 600_000
    assert next(row for row in listed["methods"] if row["id"] == sso["id"])["can_disconnect"]
    response = _disconnect(client, email_headers, alias, sso["id"])
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "OK", "signed_out": True}
    assert response.headers["front-token"] == "remove"
    assert not await sessions.get_all_session_handles_for_user(alias)
    assert not await sessions.get_all_session_handles_for_user(sso_recipe.get_as_string(), False)
    assert await sessions.get_session_information(other_session.get_handle()) is None
    assert await sessions.get_session_information(unrelated_session.get_handle()) is not None
    assert client.get(METHODS, headers=sso_headers).status_code == 401
    assert client.get(METHODS, headers=email_headers).status_code == 401
    user = await get_user(alias)
    assert user is not None and user.id == alias and user.is_primary_user
    assert [method.recipe_user_id for method in user.login_methods] == [retained_recipe]
    assert (await metadata.get_user_metadata(owner)).metadata["profile_fixture"] == "preserved"
    assert (await roles.get_roles_for_user("public", alias)).roles == [role]
    assert (await get_disconnected_sign_in_methods(owner))[0].get("completed") is True

    disable()
    assert "plugin_capabilities" not in client.get(APP_CONFIG).json()
    signed_in = await _email_headers(client, email, sso_headers)
    retained_session = await sessions.get_session_without_request_response(signed_in["Authorization"].split(" ", 1)[1])
    assert retained_session is not None
    assert PASSWORDLESS_RECEIPT_BINDING not in retained_session.get_access_token_payload()
    session_db = await sessions.get_session_information(retained_session.get_handle())
    assert session_db is not None
    assert authentication.PASSWORDLESS_AUTHENTICATION_RECEIPT not in session_db.session_data_in_database
    for unavailable in (client.get(METHODS, headers=signed_in), _disconnect(client, signed_in, alias, sso["id"])):
        assert unavailable.status_code == 404
        assert unavailable.headers["cache-control"] == "no-store"
        assert unavailable.json() == {
            "status": "ERROR", "code": 404, "error_code": "SIGN_IN_METHODS_UNAVAILABLE",
            "message": "Connected sign-in methods are not available.",
        }
    for blocked in (_google_sign_in(client), _google_sign_in(client, signed_in, True)):
        assert blocked.json() == {"status": "SIGN_IN_UP_NOT_ALLOWED", "reason": "SIGN_IN_METHOD_DISCONNECTED"}
        assert "st-access-token" not in blocked.headers


async def test_deleted_recipe_recovery_survives_failed_final_revoke(connected_account, monkeypatch, caplog):
    client, owner, alias, email, _, retained_recipe, _ = connected_account
    headers = await _email_headers(client, email)
    sso = next(method for method in _listed(client, headers)["methods"] if method["kind"] == "sso")
    revoke = sessions.revoke_all_sessions_for_user

    async def fail_after_removal(*args, **kwargs):
        user = await get_user(alias)
        if user is not None and [method.recipe_user_id for method in user.login_methods] == [retained_recipe]:
            raise RuntimeError("final revoke failed")
        return await revoke(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(management.session_api, "revoke_all_sessions_for_user", fail_after_removal)
        interrupted = _disconnect(client, headers, alias, sso["id"])
    assert interrupted.status_code == 409, interrupted.text
    assert interrupted.json() == {
        "status": "ERROR", "code": 409, "error_code": "SIGN_IN_METHOD_OPERATION_INCOMPLETE",
        "message": "The operation did not complete. Reload your sign-in methods and retry after signing in with email.",
    }
    assert [
        json.loads(record.getMessage()) for record in caplog.records
        if record.name == "supertokens_rownd" and record.getMessage().startswith("{")
    ] == [
        {"event": "rownd_disconnect_step_failed", "code": "SIGN_IN_METHOD_OPERATION_INCOMPLETE",
         "step": "revoke_after_removal", "owner_hash": sha256(owner.encode()).hexdigest(),
         "tenantId": "public", "providerId": "google"},
        {"event": "rownd_sign_in_methods_request_failed", "code": "SIGN_IN_METHOD_OPERATION_INCOMPLETE",
         "step": "disconnect", "owner_hash": sha256(alias.encode()).hexdigest()},
    ]
    assert not (await get_disconnected_sign_in_methods(owner))[0].get("completed")

    headers = await _email_headers(client, email)
    pending = next(method for method in _listed(client, headers)["methods"] if method["kind"] == "sso")
    assert pending == {
        "id": sso["id"], "provider": "google", "kind": "sso", "verified": True,
        "can_disconnect": True, "pending_disconnect": True,
    }
    assert _disconnect(client, headers, alias, sso["id"]).json() == {"status": "OK", "signed_out": True}
    headers = await _email_headers(client, email)
    assert all(row["kind"] != "sso" for row in _listed(client, headers)["methods"])
    repeated = _disconnect(client, headers, alias, sso["id"])
    assert repeated.status_code == 409
    assert repeated.json()["error_code"] == "SIGN_IN_METHOD_ALREADY_DISCONNECTED"


@pytest.mark.parametrize("mode", ["compatibility", "dual-write", "canonical"])
async def test_cannot_move_detached_passwordless_anchor_with_disconnect_policy(core_url, rownd_client, mode):
    client = make_client(core_url, rownd_client, enable_email_verification=True, plugin_config={
        "metadata_mode": mode, "disable_rownd_user_migration": mode == "canonical",
        "connected_sign_in_methods": {"enabled": True},
    })
    email, recipient_email, sso_email = [f"{uuid4().hex}@example.com" for _ in range(3)]
    donor = await passwordless.signinup("public", email, None)
    recipient = await passwordless.signinup("public", recipient_email, None)
    sso = await thirdparty.manually_create_or_update_user("public", "google", uuid4().hex, sso_email, True)
    assert isinstance(sso, ManuallyCreateOrUpdateUserOkResult)
    for recipe_id in (donor.recipe_user_id, recipient.recipe_user_id):
        assert (await linking.create_primary_user(recipe_id)).status == "OK"
    assert (await linking.link_accounts(sso.recipe_user_id, donor.user.id)).status == "OK"

    headers = await _email_headers(client, email)
    row = next(row for row in _listed(client, headers)["methods"] if row["kind"] == "sso")
    assert _disconnect(client, headers, donor.user.id, row["id"]).json() == {"status": "OK", "signed_out": True}
    assert (await get_disconnected_sign_in_methods(donor.user.id))[0].get("completed") is True
    assert (await linking.unlink_account(donor.recipe_user_id)).status == "OK"
    detached = await get_user(donor.user.id)
    assert detached is not None and not detached.is_primary_user
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await linking.link_accounts(donor.recipe_user_id, recipient.user.id)
    assert error.value.code == "DISCONNECT_RESTORATION_BLOCKED"
    for id_, sign_in_email in ((donor.user.id, email), (recipient.user.id, recipient_email)):
        listed = _listed(client, await _email_headers(client, sign_in_email))
        assert listed["user_id"] == id_
        assert [row["kind"] for row in listed["methods"]] == ["email"]


async def test_email_consumption_that_keeps_sso_session_does_not_authorize_disconnect(connected_account):
    client, owner, alias, email, _, _, _ = connected_account
    native = _google_sign_in(client)
    assert native.json()["status"] == "OK", native.text
    headers = auth_headers(native.headers["st-access-token"])
    consumed = await _email_sign_in(client, email, headers, True)
    assert consumed.json()["status"] == "OK", consumed.text
    if "st-access-token" in consumed.headers:
        headers = auth_headers(consumed.headers["st-access-token"])
    sso = next(row for row in _listed(client, headers)["methods"] if row["kind"] == "sso")
    response = _disconnect(client, headers, alias, sso["id"])
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"
    assert not await get_disconnected_sign_in_methods(owner)


@pytest.mark.parametrize("change", ["revoked", "expired"])
async def test_session_lost_during_precommit_graph_check_cannot_record_intent(connected_account, monkeypatch, change):
    client, owner, alias, email, _, _, _ = connected_account
    headers = await _email_headers(client, email)
    session = await sessions.get_session_without_request_response(headers["Authorization"].split(" ", 1)[1])
    assert session is not None
    sso = next(method for method in _listed(client, headers)["methods"] if method["kind"] == "sso")
    record = management.record_disconnected_sign_in_method
    read_metadata = management.get_primary_email_metadata
    info = await sessions.get_session_information(session.get_handle())
    assert info is not None
    expires_at = info.expiry
    interrupted = False

    async def interrupt_after_graph_lookup(*args, **kwargs):
        nonlocal interrupted
        interrupted = True
        if change == "revoked":
            await sessions.revoke_session(session.get_handle())
        else:
            monkeypatch.setattr(authentication, "get_timestamp_ms", lambda: expires_at)
        return await read_metadata(*args, **kwargs)

    async def record_after_interrupt(**kwargs):
        monkeypatch.setattr(management, "get_primary_email_metadata", interrupt_after_graph_lookup)
        await record(**kwargs)

    monkeypatch.setattr(management, "record_disconnected_sign_in_method", record_after_interrupt)
    denied = _disconnect(client, headers, alias, sso["id"])
    assert interrupted
    assert denied.status_code == 403, denied.text
    assert denied.json()["error_code"] == "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"
    assert not await get_disconnected_sign_in_methods(owner)
    user = await get_user(alias)
    assert user is not None and len(user.login_methods) == 2


@pytest.mark.parametrize("connected_account", [(True, "compatibility", True)], indirect=True)
async def test_primary_sso_disconnect_preserves_verified_totp_device(connected_account):
    client, _, alias, email, _, _, _ = connected_account
    device = await totp.create_device(alias, email, "retained-device")
    assert isinstance(device, CreateDeviceOkResult)
    secret = base64.b32decode(device.secret.upper() + "=" * (-len(device.secret) % 8))
    counter = int(time.time()) // 30
    digest = hmac.digest(secret, counter.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 15
    code = (int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff) % 1_000_000
    assert (await totp.verify_device("public", alias, device.device_name, f"{code:06d}")).status == "OK"
    before = [item.to_json() for item in (await totp.list_devices(alias)).devices]
    assert len(before) == 1 and before[0]["verified"] is True
    headers = await _email_headers(client, email)
    sso = next(row for row in _listed(client, headers)["methods"] if row["kind"] == "sso")
    assert _disconnect(client, headers, alias, sso["id"]).json() == {"status": "OK", "signed_out": True}
    assert [item.to_json() for item in (await totp.list_devices(alias)).devices] == before


@pytest.mark.parametrize("enabled", [False, True])
async def test_returning_sso_read_budget(core_url, rownd_client, monkeypatch, enabled, record_property):
    subject, email = uuid4().hex, f"{uuid4().hex}@example.com"
    client = make_client(core_url, rownd_client, provider_override=_provider(subject, email),
                         enable_email_verification=True, plugin_config={
        "connected_sign_in_methods": {"enabled": enabled},
        "app_config": {"signInMethods": [{"method": "email"}, {"method": "google"}]},
    })
    seed = await thirdparty.manually_create_or_update_user("public", "google", subject, email, True)
    assert isinstance(seed, ManuallyCreateOrUpdateUserOkResult)
    assert (await linking.create_primary_user(seed.recipe_user_id)).status == "OK"
    assert _google_sign_in(client).json()["status"] == "OK"

    queried, wire = [], []
    core_origin = httpx.URL(core_url)
    query = Querier.send_get_request
    send = httpx.AsyncClient.send

    async def record_query(self, path, *args, **kwargs):
        queried.append(path)
        return await query(self, path, *args, **kwargs)

    async def record_wire(self, request, *args, **kwargs):
        if request.method == "GET" and (request.url.host, request.url.port) == (core_origin.host, core_origin.port):
            wire.append(request.url.path)
        return await send(self, request, *args, **kwargs)

    monkeypatch.setattr(Querier, "send_get_request", record_query)
    monkeypatch.setattr(httpx.AsyncClient, "send", record_wire)
    response = _google_sign_in(client)
    assert response.json()["status"] == "OK" and response.json()["user"]["id"] == seed.user.id
    assert response.headers["st-access-token"]
    record_property("sdk_logical_gets", len(queried))
    record_property("wire_core_gets", len(wire))
    assert len(queried) <= 64, queried
    assert 0 < len(wire) <= 32, wire
