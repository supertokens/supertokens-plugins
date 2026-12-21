from __future__ import annotations

import asyncio
from contextvars import ContextVar
from importlib import import_module
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from supertokens_python.asyncio import get_user, get_user_id_mapping
from supertokens_python.interfaces import GetUserIdMappingOkResult
from supertokens_python.recipe.accountlinking import asyncio as linking
from supertokens_python.recipe.passwordless import asyncio as passwordless
from supertokens_python.recipe.session import asyncio as sessions
from supertokens_python.recipe.thirdparty import asyncio as thirdparty
from supertokens_python.recipe.thirdparty.interfaces import ManuallyCreateOrUpdateUserOkResult
from supertokens_python.recipe.thirdparty.types import UserInfo, UserInfoEmail
from supertokens_python.recipe.usermetadata import asyncio as metadata
from supertokens_python.types import RecipeUserId

from conftest import auth_headers, make_client, reset_st, session_headers
from supertokens_rownd import reconcile_user
from supertokens_rownd import migration_plan, plugin, provider_session
from supertokens_rownd import rownd_compatibility as compatibility
from supertokens_rownd import supertokens_repository as repo
from supertokens_rownd.admin_finalization import FINAL_KEY
from supertokens_rownd.canonical_republish import (
    CanonicalRepublishRefusal, plan_canonical_republish, project_presentation, republish_canonical_presentation,
)
from supertokens_rownd.config import get_active_rownd_config
from test_disconnect_policy_integration import _email_sign_in, _google_sign_in
from test_profile_read_integration import METADATA, PROFILE, core_calls as core_calls


MIGRATE = "/auth/plugin/rownd/migrate"
MIGRATE_SESSION = "/auth/plugin/migrate-session"


def rownd_profile(client):
    user_id = "republish-" + uuid4().hex
    email = f"{user_id}@example.com"
    client.user_id = user_id
    client.user_info = {
        "state": "enabled",
        "auth_level": "verified",
        "data": {"user_id": user_id, "email": email, "first_name": "Migrated", "custom": {"nested": None}},
        "verified_data": {"email": email},
        "meta": {"first_sign_in": "2026-01-02T03:04:05.000Z"},
    }
    return user_id, email


async def projection_pair(user_id: str):
    user = await get_user(user_id)
    assert user is not None
    config = get_active_rownd_config()
    compat = await repo.get_user_metadata(user_id)
    sdk = (await metadata.get_user_metadata(user_id)).metadata
    return (
        project_presentation(user, compat, config, "compatibility"),
        project_presentation(user, sdk, config, "canonical"),
    )


async def assert_session(response, user_id: str):
    assert response.status_code == 200 and response.json() == {"status": "OK"}, response.text
    access_token = response.headers["st-access-token"]
    session = await sessions.get_session_without_request_response(access_token)
    assert session is not None and session.get_user_id() == user_id
    return access_token


async def test_republish_copies_literal_disconnect_policy_and_refuses_unsafe_rows(core_url, rownd_client):
    from supertokens_rownd.disconnected_sign_in_identities import POLICY_PREFIX, sign_in_identity_hash

    client = make_client(core_url, rownd_client, plugin_config={"metadata_mode": "dual-write"})
    user_id, _ = rownd_profile(rownd_client)
    await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    mapping = await get_user_id_mapping(user_id, "EXTERNAL")
    assert isinstance(mapping, GetUserIdMappingOkResult)
    owner = mapping.supertokens_user_id
    hash_ = sign_in_identity_hash("public", "google", "subject")
    key = POLICY_PREFIX + hash_
    record = {"version": 1, "userId": owner, "recipeUserId": "retired-recipe", "tenantId": "public",
              "providerId": "google", "identityHash": hash_}
    await metadata.update_user_metadata(owner, {key: record})
    result = await republish_canonical_presentation(user_id, {}, get_active_rownd_config())
    assert result["status"] == "PUBLISHED", result
    assert (await metadata.get_user_metadata(user_id)).metadata[key] == record
    inspection = await repo.inspect_linked_user_metadata(user_id)
    destination = (await metadata.get_user_metadata(user_id)).metadata
    for reason, changes in (
        ("linked-sign-in-method-policy", {"linked_metadata": [*inspection["linked_metadata"], ("donor", {key: {**record, "userId": "donor"}})]}),
        ("unrepresentable-sign-in-method-policy", {"primary_metadata": {**inspection["primary_metadata"], POLICY_PREFIX + "null": None}}),
        ("unrepresentable-sign-in-method-policy", {"primary_metadata": {**inspection["primary_metadata"], POLICY_PREFIX + "legacy": {"providerUserId": "raw-subject"}}}),
        ("conflicting-sign-in-method-policy", {"primary_metadata": {**inspection["primary_metadata"], key: {**record, "tenantId": "other"}}}),
    ):
        candidate = cast(repo.LinkedMetadataInspection, {**inspection, **changes})
        if "primary_metadata" in changes and candidate["rownd_metadata_source_user_id"] == owner:
            candidate["rownd_metadata_source_metadata"] = candidate["primary_metadata"]
        with pytest.raises(CanonicalRepublishRefusal, match=reason):
            plan_canonical_republish(candidate, destination)


@pytest.mark.parametrize("mode", ["dual-write", "canonical"])
@pytest.mark.parametrize("existing", [False, True])
async def test_migration_publishes_to_literal_sdk_owner(core_url, rownd_client, core_calls, existing, mode):
    config = {"metadata_mode": mode}
    client = make_client(core_url, rownd_client, plugin_config=config, enable_email_verification=True)
    user_id, email = rownd_profile(rownd_client)
    if existing:
        native = await passwordless.signinup("public", email, None)

    route = MIGRATE_SESSION if existing else MIGRATE
    token = await assert_session(client.post(route, headers=auth_headers("rownd-jwt")), user_id)
    if existing:
        mapping = await get_user_id_mapping(user_id, "EXTERNAL")
        assert isinstance(mapping, GetUserIdMappingOkResult)
        assert mapping.supertokens_user_id == native.user.id
    literal = (await metadata.get_user_metadata(user_id)).metadata
    assert literal["first_name"] == "Migrated"
    assert literal["original_rownd_user"]["data"]["custom"] == {"nested": None}
    assert not any(key.startswith(("rownd_profile_authority:", "rownd_pending_")) or key == "rownd_app_variants"
                   for key in literal)
    compat, canonical = await projection_pair(user_id)
    assert compat == canonical

    core_calls.clear()
    await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    assert core_calls["PUT", METADATA] == 0

    reset_st()
    client = make_client(core_url, rownd_client, enable_email_verification=True, plugin_config={
        **config, "rownd_app_key": None, "rownd_app_secret": None,
    })
    core_calls.clear()
    await assert_session(client.post(MIGRATE_SESSION, headers=auth_headers("rownd-jwt")), user_id)
    assert core_calls["PUT", METADATA] == 0
    assert await projection_pair(user_id) == (compat, canonical)

    reset_st()
    with pytest.warns(UserWarning, match="migration is disabled"):
        client = make_client(core_url, rownd_client, enable_email_verification=True, plugin_config={
            "metadata_mode": "canonical", "disable_rownd_user_migration": True,
        })
    assert client.get(PROFILE, headers=auth_headers(token)).json() == {"status": "OK", **compat["profiles"]["public"]}


async def test_canonical_migration_publishes_claims_and_preserves_noop_edits(core_url, rownd_client, core_calls):
    client = make_client(core_url, rownd_client, enable_email_verification=True, plugin_config={
        "metadata_mode": "canonical", "sub_brands": {"added": {}},
        "schema": {"first_name": {"type": "string", "include_in_session_claims": True}},
    })
    user_id, email = rownd_profile(rownd_client)
    assert rownd_client.user_info is not None
    rownd_client.user_info["attributes"] = {"rownd:app_variants": ["existing"]}
    await passwordless.signinup("public", email, None)
    token = await assert_session(client.post(MIGRATE + "?app_variant_id=added", headers=auth_headers("rownd-jwt")), user_id)
    session = await sessions.get_session_without_request_response(token)
    assert session is not None and session.get_access_token_payload()["first_name"] == "Migrated"
    core_calls.clear()
    profile = client.get(PROFILE, headers=auth_headers(token)).json()
    assert profile["attributes"]["rownd:app_variants"] == ["existing", "added"]
    assert core_calls["GET", "/recipe/userid/map"] == 0

    await repo.update_canonical_presentation_metadata(user_id, {"first_name": "PostMigrationEdit"}, {})
    core_calls.clear()
    token = await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    assert core_calls["PUT", METADATA] == 0
    assert client.get(PROFILE, headers=auth_headers(token)).json()["data"]["first_name"] == "PostMigrationEdit"


async def test_canonical_migration_republishes_after_settling_a_provider_checkpoint(
    core_url, rownd_client, monkeypatch,
):
    client = make_client(core_url, rownd_client, plugin_config={"metadata_mode": "canonical"})
    user_id, _ = rownd_profile(rownd_client)
    rownd_client.user_info = {
        "data": {"user_id": user_id, "google_id": user_id},
        "verified_data": {"google_id": True},
    }
    await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    assert "original_rownd_user" in (await metadata.get_user_metadata(user_id)).metadata
    mapping = await get_user_id_mapping(user_id, "EXTERNAL")
    assert isinstance(mapping, GetUserIdMappingOkResult)
    target = mapping.supertokens_user_id
    retired_recipe = str(uuid4())
    ledger = provider_session._ledger_id(target, "public")
    await metadata.update_user_metadata(ledger, {
        "pending": {
            "target": target, "rownd_id": user_id, "tenant": "public", "kind": "retirement", "state": "removing",
            "provider": "google", "subject": "old-" + user_id, "recipe": retired_recipe,
            "internal_recipe": retired_recipe, "joined": 1,
        },
    })
    implementation = import_module("supertokens_rownd.plugin_implementation")
    publish = implementation.republish_after_migration

    async def publish_after_settlement(*args, **kwargs):
        assert (await metadata.get_user_metadata(ledger)).metadata["pending"]["state"] == "complete"
        return await publish(*args, **kwargs)

    republish = AsyncMock(side_effect=publish_after_settlement)
    monkeypatch.setattr(implementation, "republish_after_migration", republish)
    await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    assert (await metadata.get_user_metadata(ledger)).metadata["pending"]["state"] == "complete"
    republish.assert_awaited_once()


async def seed_unpublished_mapped_owner(core_url, rownd_client):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    user_id, email = rownd_profile(rownd_client)
    native = await passwordless.signinup("public", email, None)
    await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    assert "original_rownd_user" in (await metadata.get_user_metadata(native.user.id)).metadata
    assert "original_rownd_user" not in (await metadata.get_user_metadata(user_id)).metadata
    reset_st()
    return user_id, email, native.user.id


async def test_canonical_completed_plan_publishes_before_validating_and_issuing(core_url, rownd_client, monkeypatch):
    user_id, _, _ = await seed_unpublished_mapped_owner(core_url, rownd_client)
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"metadata_mode": "canonical"})
    create = migration_plan.create_completed_session

    async def create_after_publish(*args, **kwargs):
        assert (await metadata.get_user_metadata(user_id)).metadata["first_name"] == "Migrated"
        return await create(*args, **kwargs)

    completed = AsyncMock(side_effect=create_after_publish)
    validate = AsyncMock(wraps=migration_plan._validate_session_binding)
    monkeypatch.setattr(migration_plan, "create_completed_session", completed)
    monkeypatch.setattr(migration_plan, "_validate_session_binding", validate)
    await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    completed.assert_awaited_once()
    assert validate.await_count == 2


async def test_canonical_consolidated_alias_publishes_the_resolved_owner_before_session(
    core_url, rownd_client, monkeypatch,
):
    user_id, email, target = await seed_unpublished_mapped_owner(core_url, rownd_client)
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"metadata_mode": "canonical"})
    user = await get_user(user_id)
    assert user is not None
    alias = rownd_client.user_id = "consolidated-" + uuid4().hex
    rownd_client.user_info = {"data": {"user_id": alias, "email": email}, "verified_data": {"email": True}}
    implementation = import_module("supertokens_rownd.plugin_implementation")
    resolve_alias = AsyncMock(return_value={
        "canonical_rownd_id": user_id, "target": target, "recipe_user_id": user.login_methods[0].recipe_user_id,
    })
    monkeypatch.setattr(implementation, "resolve_consolidated_token_owner", resolve_alias)
    create = sessions.create_new_session

    async def create_after_publish(*args, **kwargs):
        assert (await metadata.get_user_metadata(user_id)).metadata["first_name"] == "Migrated"
        return await create(*args, **kwargs)

    monkeypatch.setattr(sessions, "create_new_session", create_after_publish)
    await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    assert resolve_alias.await_count == 3
    assert not (await metadata.get_user_metadata(alias)).metadata


@pytest.mark.parametrize(("failure", "reason", "code"), [
    (RuntimeError, "INTERNAL_ERROR", 500),
    (ConnectionError, "CORE_UNAVAILABLE", 503),
])
async def test_canonical_republish_failure_precedes_session_creation_and_retry_converges(
    core_url, rownd_client, monkeypatch, core_calls, caplog, failure, reason, code,
):
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"metadata_mode": "canonical"})
    user_id, email = rownd_profile(rownd_client)
    await passwordless.signinup("public", email, None)
    update = metadata.update_user_metadata

    async def fail_republish(selector, patch, context=None):
        if selector == user_id and "original_rownd_user" in patch:
            raise failure("Private Core write failure")
        return await update(selector, patch, context)

    with monkeypatch.context() as mocks:
        mocks.setattr(metadata, "update_user_metadata", fail_republish)
        core_calls.clear()
        response = client.post(MIGRATE, headers=auth_headers("rownd-jwt"))
        assert response.status_code == code, response.text
        assert response.json()["reason"] == reason and response.json()["retryable"] is True
        assert response.json()["stage"] == "canonical_republish"
        assert "st-access-token" not in response.headers
        assert core_calls["POST", "/public/recipe/session"] == 0
        assert await sessions.get_all_session_handles_for_user(user_id) == []
    assert f"canonical_republish_failed ({failure.__name__})" in caplog.text
    assert "Private Core write failure" not in caplog.text
    await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    assert (await metadata.get_user_metadata(user_id)).metadata["first_name"] == "Migrated"


async def test_canonical_republish_refusal_is_non_retryable_and_issues_no_session(
    core_url, rownd_client, core_calls, caplog,
):
    user_id, _, _ = await seed_unpublished_mapped_owner(core_url, rownd_client)
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"metadata_mode": "canonical"})
    await metadata.update_user_metadata(user_id, {"rownd_app_variants": {"public": "invalid"}})
    core_calls.clear()
    response = client.post(MIGRATE, headers=auth_headers("rownd-jwt"))
    assert response.status_code == 422, response.text
    assert response.json()["reason"] == "MIGRATION_STATE_INVALID" and response.json()["retryable"] is False
    assert response.json()["stage"] == "canonical_republish"
    assert "canonical_republish_skipped:reserved-metadata-collision" in caplog.text
    assert "st-access-token" not in response.headers
    assert core_calls["POST", "/public/recipe/session"] == 0


async def test_dual_write_sdk_link_republishes_mapped_owner_when_donor_has_metadata(core_url, rownd_client):
    user_id, _, _ = await seed_unpublished_mapped_owner(core_url, rownd_client)
    make_client(core_url, rownd_client, enable_email_verification=True, plugin_config={"metadata_mode": "dual-write"})
    donor = await passwordless.signinup("public", f"donor-{uuid4().hex}@example.com", None)
    await metadata.update_user_metadata(donor.user.id, {"preference": "donor-owned"})
    assert (await linking.link_accounts(donor.recipe_user_id, user_id)).status == "OK"
    published = (await metadata.get_user_metadata(user_id)).metadata
    assert published["preference"] == "donor-owned" and published["first_name"] == "Migrated"


@pytest.mark.parametrize("mode", ["canonical", "dual-write"])
async def test_guest_upgrade_consolidates_existing_donor_presentation(core_url, rownd_client, core_calls, mode):
    subject = uuid4().hex
    email = f"{subject}@example.com"

    def provider_override(provider):
        provider.exchange_auth_code_for_oauth_tokens = AsyncMock(return_value={"access_token": "fixture"})
        provider.get_user_info = AsyncMock(return_value=UserInfo(subject, UserInfoEmail(email, True)))
        return provider

    client = make_client(core_url, rownd_client, provider_override=provider_override, configure_account_linking=True,
                         plugin_config={"metadata_mode": mode, "app_config": {
                             "signInMethods": [{"method": "anonymous", "type": "guest"}],
                         }})
    donor = await thirdparty.manually_create_or_update_user("public", "google", subject, email, True)
    assert isinstance(donor, ManuallyCreateOrUpdateUserOkResult)
    donor_id = donor.recipe_user_id.get_as_string()
    await metadata.update_user_metadata(donor_id, {"preference": "donor-owned", "first_name": "Donor"})
    guest = client.post("/auth/plugin/rownd/guest", json={}, headers=session_headers())
    guest_session = await sessions.get_session_without_request_response(guest.headers["st-access-token"])
    assert guest_session is not None
    owner = guest_session.get_user_id()
    await metadata.update_user_metadata(owner, {"first_name": "Owner"})

    signed_in = _google_sign_in(client, auth_headers(guest.headers["st-access-token"]), True)
    assert signed_in.json()["status"] == "OK", signed_in.text
    assert signed_in.json()["user"]["id"] == owner
    user = await get_user(owner)
    assert user is not None and {method.recipe_user_id.get_as_string() for method in user.login_methods} == {owner, donor_id}
    assert (await metadata.get_user_metadata(donor_id)).metadata["preference"] == "donor-owned"
    assert (await metadata.get_user_metadata(owner)).metadata == {"first_name": "Owner", "preference": "donor-owned"}
    core_calls.clear()
    assert client.get(PROFILE, headers=auth_headers(signed_in.headers["st-access-token"])).json()["meta"]["preference"] == "donor-owned"
    if mode == "canonical":
        assert core_calls["GET", "/recipe/userid/map"] == 0


@pytest.mark.parametrize("mode", ["canonical", "compatibility"])
async def test_passwordless_signin_links_to_verified_provider(core_url, rownd_client, mode):
    client = make_client(core_url, rownd_client, enable_email_verification=True, plugin_config={"metadata_mode": mode})
    subject = uuid4().hex
    email = f"{subject}@example.com"
    seed = await thirdparty.manually_create_or_update_user("public", "google", subject, email, True)
    assert isinstance(seed, ManuallyCreateOrUpdateUserOkResult)
    owner = seed.user.id
    assert (await linking.create_primary_user(seed.recipe_user_id)).status == "OK"
    signed_in = await _email_sign_in(client, email)
    assert signed_in.json()["status"] == "OK", signed_in.text
    assert signed_in.json()["user"]["id"] == owner
    user = await get_user(owner)
    assert user is not None and len(user.login_methods) == 2


async def test_canonical_automatic_provider_link_and_returning_signin_budget(
    core_url, rownd_client, core_calls, monkeypatch,
):
    subject = uuid4().hex
    email = f"{subject}@example.com"

    def provider_override(provider):
        provider.exchange_auth_code_for_oauth_tokens = AsyncMock(return_value={"access_token": "fixture"})
        provider.get_user_info = AsyncMock(return_value=UserInfo(subject, UserInfoEmail(email, True)))
        return provider

    client = make_client(core_url, rownd_client, provider_override=provider_override, enable_email_verification=True,
                         plugin_config={"metadata_mode": "canonical"})
    existing = await _email_sign_in(client, email)
    assert existing.json()["status"] == "OK", existing.text
    owner = existing.json()["user"]["id"]
    await repo.update_canonical_presentation_metadata(owner, {"first_name": "PrimaryEdit"}, {})
    guard = ContextVar("native_publication_guard", default=False)
    linking_mappings = []
    send = httpx.AsyncClient.send

    def observe_guard(check):
        async def observe(*args, **kwargs):
            token = guard.set(True)
            try:
                return await check(*args, **kwargs)
            finally:
                guard.reset(token)
        return observe

    async def record(self, request, *args, **kwargs):
        if str(request.url).startswith(core_url + "/recipe/userid/map") and not guard.get():
            linking_mappings.append(request.url.params.get("userId"))
        return await send(self, request, *args, **kwargs)

    monkeypatch.setattr(plugin, "_assert_native_session_publication", observe_guard(plugin._assert_native_session_publication))
    monkeypatch.setattr(provider_session, "assert_provider_session_membership", observe_guard(provider_session.assert_provider_session_membership))
    monkeypatch.setattr(httpx.AsyncClient, "send", record)
    core_calls.clear()
    first = _google_sign_in(client)
    assert first.json()["status"] == "OK", first.text
    assert first.json()["user"]["id"] == owner and first.json()["createdNewRecipeUser"] is True
    assert core_calls["PUT", METADATA] == 0
    linked = await get_user(owner)
    assert linked is not None
    donor = next(method for method in linked.login_methods if method.recipe_id == "thirdparty")
    assert linking_mappings == [donor.recipe_user_id.get_as_string()]
    # Publication and membership share mapping reads within each pre- and post-issuance phase.
    assert core_calls["GET", "/recipe/userid/map"] == 9
    linking_mappings.clear()
    core_calls.clear()
    returning = _google_sign_in(client)
    assert returning.json()["status"] == "OK", returning.text
    assert returning.json()["user"]["id"] == owner and returning.json()["createdNewRecipeUser"] is False
    assert not linking_mappings
    assert core_calls["GET", "/recipe/userid/map"] == 8
    assert core_calls["PUT", METADATA] == 0
    core_calls.clear()
    profile = client.get(PROFILE, headers=auth_headers(returning.headers["st-access-token"])).json()
    assert profile["data"]["first_name"] == "PrimaryEdit"
    assert sum(core_calls.values()) == 3, core_calls


async def test_migration_session_survives_failed_republish_and_retry_converges(core_url, rownd_client, monkeypatch, caplog):
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"metadata_mode": "dual-write"})
    user_id, email = rownd_profile(rownd_client)
    await passwordless.signinup("public", email, None)
    update = metadata.update_user_metadata

    async def fail_republish(selector, patch, context=None):
        if selector == user_id and "original_rownd_user" in patch:
            raise RuntimeError(f"Sensitive {user_id}")
        return await update(selector, patch, context)

    with monkeypatch.context() as mocks:
        mocks.setattr(metadata, "update_user_metadata", fail_republish)
        await assert_session(client.post(MIGRATE, headers=auth_headers("rownd-jwt")), user_id)
    assert "dual-write canonical republish failed (RuntimeError)" in caplog.text
    assert user_id not in next(line for line in caplog.messages if "canonical republish" in line)
    compat, canonical = await projection_pair(user_id)
    assert compat != canonical
    await assert_session(client.post(MIGRATE_SESSION, headers=auth_headers("rownd-jwt")), user_id)
    assert await projection_pair(user_id) == (compat, compat)


async def test_migration_republishes_changes_even_if_session_creation_fails(core_url, rownd_client, monkeypatch):
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"metadata_mode": "dual-write"})
    user_id, email = rownd_profile(rownd_client)
    await passwordless.signinup("public", email, None)

    async def fail_session(*args, **kwargs):
        raise RuntimeError("session creation failed")

    monkeypatch.setattr(sessions, "create_new_session", fail_session)
    response = client.post(MIGRATE, headers=auth_headers("rownd-jwt"))
    assert response.status_code == 503 and response.json()["reason"] == "SESSION_CREATION_FAILED", response.text
    assert (await metadata.get_user_metadata(user_id)).metadata["first_name"] == "Migrated"
    compat, canonical = await projection_pair(user_id)
    assert compat == canonical


class CompletedReceiptRefused(AssertionError):
    pass


@pytest.mark.xfail(
    strict=True, raises=CompletedReceiptRefused,
    reason="Republish rejects Python's completed administrative finalization receipt",
)
async def test_real_dual_write_reconciliation_publishes_owner(core_url, rownd_client, monkeypatch):
    make_client(core_url, rownd_client, enable_email_verification=True,
                plugin_config={"metadata_mode": "dual-write"})
    user_id, _ = rownd_profile(rownd_client)
    reconciliation = import_module("supertokens_rownd.reconcile_user")
    republish = reconciliation.republish_after_migration
    publications = []

    async def observe(*args, **kwargs):
        result = await republish(*args, **kwargs)
        publications.append(result)
        return result

    spy = AsyncMock(side_effect=observe)
    monkeypatch.setattr(reconciliation, "republish_after_migration", spy)
    result = await reconcile_user(rownd_user_id=user_id)
    assert result["status"] == "OK" and result["changed"] is True, result
    spy.assert_awaited_once()
    [publication] = publications
    if publication == {"status": "SKIPPED", "reason": "unsupported-checkpoint"}:
        native_id = result["supertokens_user_id"]
        assert isinstance(native_id, str)
        saved = (await metadata.get_user_metadata(native_id)).metadata[FINAL_KEY]
        assert saved["status"] == "COMPLETE" and saved["cursor"] == len(saved["operations"])
        raise CompletedReceiptRefused(publication)
    assert publication["status"] == "PUBLISHED", publication
    assert (await metadata.get_user_metadata(user_id)).metadata["first_name"] == "Migrated"


async def test_dual_write_meta_put_mirrors_dropped_authoritative_values_so_owner_republishes(core_url, rownd_client):
    user_id, _, native_id = await seed_unpublished_mapped_owner(core_url, rownd_client)
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"metadata_mode": "dual-write"})
    # Pre-2.0 Hub clients echoed derived meta, making activity keys authority on the internal record.
    await metadata.update_user_metadata(native_id, {
        "first_name": "Live first", "last_active": "2026-01-02T00:00:00.000Z", "created": "2025-01-01T00:00:00.000Z",
        "rownd_profile_authoritative_fields": ["deleted", "last_active", "created"], "rownd_migration_complete": True,
    })
    await metadata.update_user_metadata(user_id, {"last_active": "Stale", "created": "Stale", "deleted": "Stale"})

    session = await sessions.create_new_session_without_request_response("public", RecipeUserId(user_id))
    response = client.put(PROFILE + "/meta", headers=auth_headers(session.get_access_token()),
                          json={"meta": {"preference": "Edited", "last_active": "Client echo"}})
    assert response.status_code == 200, response.text
    primary = (await metadata.get_user_metadata(native_id)).metadata
    sdk = (await metadata.get_user_metadata(user_id)).metadata
    assert primary["last_active"] == "2026-01-02T00:00:00.000Z"
    assert sdk["rownd_profile_authoritative_fields"] == primary["rownd_profile_authoritative_fields"]
    assert {key: sdk.get(key) for key in ("preference", "last_active", "created")} == {
        "preference": "Edited", "last_active": primary["last_active"], "created": primary["created"],
    }
    assert "deleted" not in sdk

    # Without the value mirror, this refused the owner as conflicting authority.
    assert (await republish_canonical_presentation(user_id, {}, get_active_rownd_config()))["status"] in {
        "PUBLISHED", "UNCHANGED",
    }
    compat, canonical = await projection_pair(user_id)
    assert compat == canonical


async def test_dual_write_overlapping_profile_writes_converge_on_real_core(core_url, rownd_client, monkeypatch):
    user_id, _, native_id = await seed_unpublished_mapped_owner(core_url, rownd_client)
    make_client(core_url, rownd_client, enable_email_verification=True, plugin_config={"metadata_mode": "dual-write"})

    def edit(patch):
        return repo.update_primary_user_metadata(user_id, patch, {}, profile_update=True)

    async def assert_converged():
        primary = (await metadata.get_user_metadata(native_id)).metadata
        sdk = (await metadata.get_user_metadata(user_id)).metadata
        for key in ("first_name", "last_name", "preference", "rownd_profile_authoritative_fields"):
            assert sdk.get(key) == primary.get(key), key
        return sdk

    await edit({"first_name": "First", "last_name": "Last", "preference": "Initial"})

    # Deterministic overlap: the older mirror reaches Core after the newer one.
    reached, released = asyncio.Event(), asyncio.Event()
    put = repo.usermetadata_asyncio.update_user_metadata

    async def hold_first_mirror(selector, patch, context=None):
        if selector == user_id and not reached.is_set():
            reached.set()
            await released.wait()
        return await put(selector, patch, context)

    with monkeypatch.context() as held:
        held.setattr(repo.usermetadata_asyncio, "update_user_metadata", hold_first_mirror)
        older = asyncio.create_task(edit({"first_name": "Older"}))
        try:
            await asyncio.wait_for(reached.wait(), 30)
            await edit({"last_name": "Newer"})
        finally:
            released.set()
            await older
    sdk = await assert_converged()
    assert (sdk["first_name"], sdk["last_name"]) == ("Older", "Newer")

    # With three writers no mirror can see more than two other commits, so the repair bound is never reached.
    for index in range(25):
        await asyncio.gather(
            edit({"first_name": f"First {index}"}), edit({"last_name": f"Last {index}"}),
            edit({"preference": f"Preference {index}"}),
        )
        await assert_converged()




async def test_dual_write_variant_keys_keep_a_concurrently_published_original_on_real_core(
    core_url, rownd_client, monkeypatch,
):
    user_id, _, native_id = await seed_unpublished_mapped_owner(core_url, rownd_client)
    make_client(core_url, rownd_client, enable_email_verification=True, plugin_config={
        "metadata_mode": "dual-write", "app_variant_storage": "keys", "sub_brands": {"added": {}},
    })
    config = get_active_rownd_config()
    assert (await republish_canonical_presentation(user_id, {}, config))["status"] == "PUBLISHED"
    stored = (await metadata.get_user_metadata(native_id)).metadata["original_rownd_user"]
    published = {**stored, "data": {**stored["data"], "first_name": "Published"}}
    put = repo.usermetadata_asyncio.update_user_metadata
    landed = False

    async def publish_first(selector, patch, context=None):
        nonlocal landed
        if selector == native_id and not landed:
            landed = True
            await put(selector, {"original_rownd_user": published}, context)
        return await put(selector, patch, context)

    with monkeypatch.context() as racing:
        racing.setattr(repo.usermetadata_asyncio, "update_user_metadata", publish_first)
        await repo.record_rownd_app_variant_for_user(config, user_id, "added", {})
    assert (await metadata.get_user_metadata(native_id)).metadata["original_rownd_user"] == published
    # A later writer that read the original before the variant existed cannot drop it.
    await metadata.update_user_metadata(native_id, {"original_rownd_user": stored})
    user = await get_user(user_id)
    assert user is not None
    compat = project_presentation(user, await repo.get_user_metadata(user_id), config, "compatibility")
    canonical = project_presentation(user, (await metadata.get_user_metadata(user_id)).metadata, config, "canonical")
    for presentation in (compat, canonical):
        profile = cast(dict, presentation["profiles"])["public"]
        assert "added" in profile["attributes"]["rownd:app_variants"]
        assert compatibility.app_variant_key("public", "added") not in profile["meta"]
