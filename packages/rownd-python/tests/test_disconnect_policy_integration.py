from __future__ import annotations

from contextvars import ContextVar
from hashlib import sha256
from typing import Any
from uuid import uuid4

import httpx
import pytest
from supertokens_python import SupertokensConfig
from supertokens_python.asyncio import create_user_id_mapping, delete_user, get_user, get_user_id_mapping
from unittest.mock import AsyncMock
from supertokens_python.interfaces import CreateUserIdMappingOkResult, GetUserIdMappingOkResult
from supertokens_python.recipe.accountlinking import asyncio as linking
from supertokens_python.recipe.multitenancy import asyncio as multitenancy
from supertokens_python.recipe.passwordless import asyncio as passwordless
from supertokens_python.recipe.session import asyncio as sessions
from supertokens_python.recipe.session.exceptions import UnauthorisedError
from supertokens_python.recipe.session.recipe import SessionRecipe
from supertokens_python.recipe.thirdparty import asyncio as thirdparty
from supertokens_python.recipe.thirdparty.interfaces import ManuallyCreateOrUpdateUserOkResult
from supertokens_python.recipe.thirdparty.types import UserInfo, UserInfoEmail
from supertokens_python.recipe.usermetadata import asyncio as metadata

from conftest import auth_headers, make_client, session_headers
from supertokens_rownd.disconnected_sign_in_identities import (
    POLICY_PREFIX, assert_sign_in_identity_not_indexed, complete_disconnected_sign_in_method,
    read_policy_gate, record_disconnected_sign_in_method, sign_in_identity_hash,
)
from supertokens_rownd.errors import DisconnectedSignInMethodError
from supertokens_rownd.reconcile_user import reconcile_user
from supertokens_rownd import supertokens_repository as repo
from supertokens_rownd.session_authentication import (
    PASSWORDLESS_AUTHENTICATION_RECEIPT, assert_retained_passwordless_authentication,
)

pytestmark = pytest.mark.asyncio


async def _email_sign_in(client, email, headers=None, should_link=None):
    challenge = await passwordless.create_code("public", email=email)
    return client.post(
        "/auth/signinup/code/consume",
        headers={**session_headers(), **(headers or {}), "rid": "passwordless"},
        json={"preAuthSessionId": challenge.pre_auth_session_id, "linkCode": challenge.link_code,
              **({"shouldTryLinkingWithSessionUser": should_link} if should_link is not None else {})},
    )


def _google_sign_in(client, headers=None, should_link=None):
    return client.post(
        "/auth/signinup",
        headers={**session_headers(), **(headers or {}), "rid": "thirdparty"},
        json={"thirdPartyId": "google",
              **({"shouldTryLinkingWithSessionUser": should_link} if should_link is not None else {}), "redirectURIInfo": {
            "redirectURIOnProviderDashboard": "http://website.example.com/callback",
            "redirectURIQueryParams": {"code": "local-code"},
        }},
    )


@pytest.mark.parametrize("mode", ["compatibility", "canonical"])
async def test_shared_core_policy_denies_sso_preserves_retained_email_and_erases_on_account_delete(
    core_url, rownd_client, mode,
):
    suffix = uuid4().hex
    subject = "ผู้ใช้🦊-" + suffix
    old_email, retained_email = f"sso-{suffix}@example.com", f"retained-{suffix}@example.com"
    alias = "rownd-" + suffix

    def provider_override(provider):
        async def exchange(redirect_uri_info, user_context):
            return {"access_token": "fixture-oauth-token"}

        async def user_info(oauth_tokens, user_context):
            return UserInfo(subject, UserInfoEmail(old_email, True))

        provider.exchange_auth_code_for_oauth_tokens = exchange
        provider.get_user_info = user_info
        return provider

    client = make_client(core_url, rownd_client, provider_override=provider_override, plugin_config={
        "metadata_mode": mode, "disable_rownd_user_migration": mode == "canonical",
        "connected_sign_in_methods": {"enabled": True},
    })
    provider = await thirdparty.manually_create_or_update_user("public", "google", subject, old_email, True)
    assert isinstance(provider, ManuallyCreateOrUpdateUserOkResult)
    sso_recipe = provider.recipe_user_id
    owner = sso_recipe.get_as_string()
    assert (await linking.create_primary_user(sso_recipe)).status == "OK"
    retained = await passwordless.signinup("public", email=retained_email, phone_number=None)
    assert (await linking.link_accounts(retained.recipe_user_id, owner)).status == "OK"
    assert isinstance(await create_user_id_mapping(owner, alias, force=True), CreateUserIdMappingOkResult)
    await metadata.update_user_metadata(owner, {"rownd_email_recipe_user_ids": {"public": retained.recipe_user_id.get_as_string()}})

    ordinary = _google_sign_in(client)
    assert ordinary.json()["status"] == "OK", ordinary.text
    kwargs: dict[str, Any] = {"user_id": alias, "recipe_user_id": owner, "tenant_id": "public",
                             "provider_id": "google", "provider_user_id": subject}
    await record_disconnected_sign_in_method(**kwargs)
    await complete_disconnected_sign_in_method(**kwargs)
    with pytest.raises(DisconnectedSignInMethodError, match="disconnected from this account"):
        await linking.link_accounts(sso_recipe, alias)
    with pytest.raises(DisconnectedSignInMethodError, match="disconnected from this account"):
        await multitenancy.associate_user_to_tenant("public", sso_recipe)
    with pytest.raises(UnauthorisedError, match="SIGN_IN_METHOD_DISCONNECTED"):
        await sessions.create_new_session_without_request_response("public", sso_recipe, {}, {}, True)

    blocked = _google_sign_in(client)
    assert blocked.json() == {"status": "SIGN_IN_UP_NOT_ALLOWED", "reason": "SIGN_IN_METHOD_DISCONNECTED"}, blocked.text
    assert "st-access-token" not in blocked.headers and "st-refresh-token" not in blocked.headers
    retained_response = await _email_sign_in(client, retained_email)
    assert retained_response.json()["status"] == "OK", retained_response.text
    retained_session = await sessions.get_session_without_request_response(retained_response.headers["st-access-token"])
    assert retained_session is not None
    assert retained_session.get_user_id() == alias
    info = await sessions.get_session_information(retained_session.get_handle())
    assert info is not None and info.session_data_in_database[PASSWORDLESS_AUTHENTICATION_RECEIPT]["version"] == 2
    await assert_retained_passwordless_authentication(
        retained_session, alias, "public", retained.recipe_user_id.get_as_string(), retained_email, {},
    )
    denied_link = _google_sign_in(client, auth_headers(retained_response.headers["st-access-token"]))
    assert denied_link.json() == {"status": "SIGN_IN_UP_NOT_ALLOWED", "reason": "SIGN_IN_METHOD_DISCONNECTED"}
    assert "st-access-token" not in denied_link.headers
    assert await sessions.get_session_information(retained_session.get_handle()) is not None

    if mode != "canonical":
        rownd_client.user_id = alias
        rownd_client.user_info = {
            "data": {"user_id": alias, "email": old_email, "google_id": subject},
            "verified_data": {"email": True, "google_id": True},
        }
        migrated = client.post(
            "/auth/plugin/rownd/migrate", headers={**session_headers(), "Authorization": "Bearer rownd-fixture"},
        )
        assert migrated.json() == {"status": "OK"}, migrated.text
        migrated_session = await sessions.get_session_without_request_response(migrated.headers["st-access-token"])
        assert migrated_session is not None
        assert migrated_session.get_recipe_user_id().get_as_string() == retained.recipe_user_id.get_as_string()
        result = await reconcile_user(rownd_user_id=alias, dry_run=True)
        assert result["status"] == "BLOCKED" and result["error_code"] == "DISCONNECT_RESTORATION_BLOCKED"

    await delete_user(alias, remove_all_linked_accounts=True)
    assert await get_user(alias) is None
    await assert_sign_in_identity_not_indexed("public", "google", subject)
    assert (await metadata.get_user_metadata("rownd_dsi:" + sign_in_identity_hash("public", "google", subject))).metadata == {}


async def test_policy_gate_uses_existing_canonical_metadata_without_followup_core_calls(
    core_url, rownd_client, monkeypatch,
):
    make_client(core_url, rownd_client, plugin_config={"metadata_mode": "canonical", "disable_rownd_user_migration": True})
    seed = await passwordless.signinup("public", email=f"budget-{uuid4().hex}@example.com", phone_number=None)
    owner = seed.user.id
    from supertokens_rownd import disconnected_sign_in_identities as policy
    from supertokens_rownd import supertokens_repository as repo

    reads = []
    get_raw = repo.get_raw_user_metadata

    async def counted(id_, context):
        reads.append(id_)
        return await get_raw(id_, context)

    monkeypatch.setattr(repo, "get_raw_user_metadata", counted)
    presence = await repo.inspect_user_presentation_metadata(owner, user_override=seed.user)
    assert (await read_policy_gate(owner, presence=presence)).policy is None
    assert reads == [owner]
    await metadata.update_user_metadata(owner, {POLICY_PREFIX + "invalid": False})
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.read_policy_gate(owner, user=seed.user)
    assert error.value.code == "DISCONNECT_POLICY_INVALID"


async def test_passwordless_policy_race_never_publishes_queued_sdk_tokens(core_url, rownd_client, monkeypatch):
    client = make_client(core_url, rownd_client, plugin_config={
        "metadata_mode": "canonical", "disable_rownd_user_migration": True,
    })
    email = f"race-{uuid4().hex}@example.com"
    initial = await _email_sign_in(client, email)
    assert initial.json()["status"] == "OK", initial.text
    prior = await sessions.get_session_without_request_response(initial.headers["st-access-token"])
    assert prior is not None
    implementation = SessionRecipe.get_instance().recipe_implementation
    create = implementation.create_new_session

    async def publish_policy_during_issuance(*args, **kwargs):
        created = await create(*args, **kwargs)
        await metadata.update_user_metadata(created.get_user_id(), {POLICY_PREFIX + "invalid": False})
        return created

    monkeypatch.setattr(implementation, "create_new_session", publish_policy_during_issuance)
    denied = await _email_sign_in(client, email)
    assert denied.json() == {"status": "SIGN_IN_UP_NOT_ALLOWED", "reason": "DISCONNECT_POLICY_INVALID"}, denied.text
    assert all(header not in denied.headers for header in ("st-access-token", "st-refresh-token", "front-token", "set-cookie"))
    assert await sessions.get_all_session_handles_for_user(prior.get_user_id()) == [prior.get_handle()]


async def test_phone_passwordless_cannot_link_standalone_anchor_with_disconnect_policy(core_url, rownd_client):
    client = make_client(core_url, rownd_client, configure_account_linking=True, plugin_config={
        "app_config": {"signInMethods": [{"method": "anonymous", "type": "guest"}]},
    })
    phone = "+14155550129"
    anchor = await passwordless.signinup("public", email=None, phone_number=phone)
    owner_id = anchor.recipe_user_id.get_as_string()
    identity_hash = sign_in_identity_hash("public", "google", uuid4().hex)
    await metadata.update_user_metadata(owner_id, {POLICY_PREFIX + identity_hash: {
        "version": 1, "userId": owner_id, "recipeUserId": "detached-provider",
        "tenantId": "public", "providerId": "google", "identityHash": identity_hash,
    }})
    guest = client.post("/auth/plugin/rownd/guest", json={}, headers=session_headers())
    assert guest.json()["status"] == "OK", guest.text
    challenge = await passwordless.create_code("public", phone_number=phone)
    response = client.post(
        "/auth/signinup/code/consume",
        headers={**auth_headers(guest.headers["st-access-token"]), "rid": "passwordless"},
        json={
            "preAuthSessionId": challenge.pre_auth_session_id,
            "linkCode": challenge.link_code,
            "shouldTryLinkingWithSessionUser": True,
        },
    )
    still_standalone = await get_user(owner_id)
    assert still_standalone is not None and still_standalone.id == owner_id
    assert response.json() == {"status": "SIGN_IN_UP_NOT_ALLOWED", "reason": "DISCONNECT_RESTORATION_BLOCKED"}, response.text
    assert "st-access-token" not in response.headers


@pytest.mark.parametrize("factor", ["email", "google"])
async def test_guest_upgrade_core_policy_budget(core_url, rownd_client, monkeypatch, factor):
    from supertokens_rownd import plugin, provider_session

    suffix = uuid4().hex
    subject, email = f"guest-upgrade-{suffix}", f"{suffix}@example.com"

    def provider_override(provider):
        provider.exchange_auth_code_for_oauth_tokens = AsyncMock(return_value={"access_token": "fixture"})
        provider.get_user_info = AsyncMock(return_value=UserInfo(subject, UserInfoEmail(email, True)))
        return provider

    client = make_client(core_url, rownd_client, provider_override=provider_override, configure_account_linking=True,
                         plugin_config={"app_config": {"signInMethods": [{"method": "anonymous", "type": "guest"}]}})
    guest = client.post("/auth/plugin/rownd/guest", json={}, headers=session_headers())
    assert guest.json()["status"] == "OK", guest.text
    session = await sessions.get_session_without_request_response(guest.headers["st-access-token"])
    assert session is not None
    headers = auth_headers(guest.headers["st-access-token"])
    probe = AsyncMock(wraps=plugin.assert_sign_in_method_link_allowed)
    monkeypatch.setattr(plugin, "assert_sign_in_method_link_allowed", probe)
    challenge = await passwordless.create_code("public", email=email) if factor == "email" else None
    origin = httpx.URL(core_url)
    calls = []
    standalone_calls = []
    legacy_checks = ContextVar("legacy_checks", default=False)
    standalone_check = ContextVar("standalone_check", default=False)
    send = httpx.AsyncClient.send

    def track_core_calls(check, flag=legacy_checks):
        async def counted(*args, **kwargs):
            token = flag.set(True)
            try:
                return await check(*args, **kwargs)
            finally:
                flag.reset(token)
        return counted

    standalone = AsyncMock(wraps=track_core_calls(plugin.assert_standalone_link_candidate_has_no_policy, standalone_check))
    monkeypatch.setattr(plugin, "assert_standalone_link_candidate_has_no_policy", standalone)
    monkeypatch.setattr(plugin, "_assert_native_session_publication", track_core_calls(plugin._assert_native_session_publication))
    monkeypatch.setattr(provider_session, "assert_provider_session_membership", track_core_calls(provider_session.assert_provider_session_membership))
    monkeypatch.setattr(repo, "authorize_passwordless_email", track_core_calls(repo.authorize_passwordless_email))

    async def record(self, request, *args, **kwargs):
        if (request.url.host, request.url.port) == (origin.host, origin.port):
            calls.append((request.method, request.url.path, request.url.params.get("userId", ""), legacy_checks.get()))
            if standalone_check.get():
                standalone_calls.append((request.method, request.url.path))
        return await send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", record)
    if challenge:
        response = client.post("/auth/signinup/code/consume", headers={**headers, "rid": "passwordless"}, json={
            "preAuthSessionId": challenge.pre_auth_session_id, "linkCode": challenge.link_code,
            "shouldTryLinkingWithSessionUser": True,
        })
    else:
        response = _google_sign_in(client, headers, True)
    assert response.json()["status"] == "OK", response.text
    assert response.json()["user"]["id"] == session.get_user_id()
    assert all(not (method == "GET" and path == "/recipe/session") for method, path, _, _ in calls)
    index_reads = sum(method == "GET" and id_.startswith("rownd_dsi:") for method, _, id_, _ in calls)
    ordinary_reads = sum(method == "GET" for method, _, _, _ in calls) - index_reads
    writes = sum(method != "GET" for method, _, _, _ in calls)
    prior_reads = sum(method == "GET" and native for method, _, _, native in calls)
    probe.assert_not_awaited()
    standalone.assert_awaited_once()
    assert (ordinary_reads, writes, index_reads) == (21, 4, 0 if factor == "email" else 3), calls
    if factor == "email":
        # Node's compatibility budget is 12 reads, four writes, and no
        # index reads. Python checks the new donor's metadata and mapping before
        # linking and also runs its pre-existing retirement checks.
        assert sorted(standalone_calls) == [("GET", "/recipe/user/metadata"), ("GET", "/recipe/userid/map")]
        assert prior_reads == 11
        assert ordinary_reads - prior_reads <= 12
    else:
        # Python promotes the guest between the index preflight and recipe
        # check, invalidating the SDK GET cache before the recheck.
        assert prior_reads == 0


async def test_mapped_migration_keeps_stable_policy_denial_if_it_arrives_during_session_creation(
    core_url, rownd_client, monkeypatch,
):
    from supertokens_rownd.authentication_operation import MIGRATION_REQUEST_ID

    client = make_client(core_url, rownd_client)
    suffix = uuid4().hex
    alias, subject, email = "mapped-" + suffix, "subject-" + suffix, f"{suffix}@example.com"
    seed = await thirdparty.manually_create_or_update_user("public", "google", subject, email, True)
    assert isinstance(seed, ManuallyCreateOrUpdateUserOkResult)
    owner_id = seed.recipe_user_id.get_as_string()
    assert isinstance(await create_user_id_mapping(owner_id, alias, force=True), CreateUserIdMappingOkResult)
    old_hash = sign_in_identity_hash("public", "google", "previous-account-subject")
    await metadata.update_user_metadata(owner_id, {POLICY_PREFIX + old_hash: {
        "version": 1, "userId": owner_id, "tenantId": "public", "providerId": "google",
        "recipeUserId": "previous-recipe", "identityHash": old_hash,
    }})
    rownd_client.user_id = alias
    rownd_client.user_info = {
        "data": {"user_id": alias, "email": email, "google_id": subject},
        "verified_data": {"email": True, "google_id": True},
    }
    original = sessions.create_new_session

    async def disconnect_at_issuance(request, tenant, recipe, payload, data, context):
        assert context.get(MIGRATION_REQUEST_ID)
        await record_disconnected_sign_in_method(
            user_id=alias, recipe_user_id=owner_id, tenant_id="public", provider_id="google", provider_user_id=subject,
        )
        return await original(request, tenant, recipe, payload, data, context)

    monkeypatch.setattr(sessions, "create_new_session", disconnect_at_issuance)
    response = client.post(
        "/auth/plugin/rownd/migrate", headers={**session_headers(), "Authorization": "Bearer rownd-fixture"},
    )
    assert response.json()["error_code"] == "SIGN_IN_METHOD_DISCONNECTED", response.text
    assert "st-access-token" not in response.headers


async def test_account_delete_clears_only_the_deleted_owners_index_entry(core_url, rownd_client):
    make_client(core_url, rownd_client)
    subject = uuid4().hex
    owners = [
        (await passwordless.signinup("public", f"{uuid4().hex}@example.com", None)).user.id
        for _ in range(2)
    ]
    identity_hash = sign_in_identity_hash("public", "google", subject)
    index_id = "rownd_dsi:" + identity_hash
    entries = {}
    for owner in owners:
        await metadata.update_user_metadata(owner, {POLICY_PREFIX + identity_hash: {
            "version": 1, "userId": owner, "recipeUserId": "deleted-provider-recipe",
            "tenantId": "public", "providerId": "google", "identityHash": identity_hash,
        }})
        entries[f"{POLICY_PREFIX}index:{sha256(owner.encode()).hexdigest()}"] = {
            "version": 1, "ownerId": owner, "tenantId": "public", "providerId": "google",
        }
    await metadata.update_user_metadata(index_id, entries)
    await delete_user(owners[0], remove_all_linked_accounts=True)
    assert list((await metadata.get_user_metadata(index_id)).metadata.values()) == [list(entries.values())[1]]
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await assert_sign_in_identity_not_indexed("public", "google", subject)
    assert error.value.owner_id == owners[1]


@pytest.mark.parametrize("when", ["before", "during"])
async def test_bulk_import_does_not_restore_disconnect_policy_at_real_core(core_url, rownd_client, monkeypatch, when):
    make_client(core_url, rownd_client)
    alias, email, subject = "bulk-" + uuid4().hex, f"{uuid4().hex}@example.com", uuid4().hex
    identity_hash = sign_in_identity_hash("public", "google", subject)

    async def save_policy(internal_id):
        await metadata.update_user_metadata(alias, {POLICY_PREFIX + identity_hash: {
            "version": 1, "userId": internal_id, "tenantId": "public", "providerId": "google",
            "recipeUserId": "retired-recipe", "identityHash": identity_hash,
        }})

    if when == "before":
        await save_policy(alias)
    send = httpx.AsyncClient.send
    requests = []

    async def write_during_import(self, request, *args, **kwargs):
        if request.url.path != "/bulk-import/import":
            return await send(self, request, *args, **kwargs)
        requests.append(request)
        response = await send(self, request, *args, **kwargs)
        if when == "during":
            await response.aread()
            assert response.json()["status"] == "OK", response.text
            mapping = await get_user_id_mapping(alias, "EXTERNAL")
            assert isinstance(mapping, GetUserIdMappingOkResult)
            await save_policy(mapping.supertokens_user_id)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", write_during_import)
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await repo.import_user({"externalUserId": alias, "loginMethods": [{
            "recipeId": "passwordless", "email": email, "isVerified": True, "isPrimary": True,
        }]}, SupertokensConfig(core_url), {})
    assert error.value.code == "DISCONNECT_RESTORATION_BLOCKED"
    assert len(requests) == int(when == "during")
