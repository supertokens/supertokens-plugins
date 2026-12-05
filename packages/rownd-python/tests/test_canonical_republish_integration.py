from __future__ import annotations

from importlib import import_module
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from supertokens_python.asyncio import get_user, get_user_id_mapping
from supertokens_python.interfaces import GetUserIdMappingOkResult
from supertokens_python.recipe.passwordless import asyncio as passwordless
from supertokens_python.recipe.session import asyncio as sessions
from supertokens_python.recipe.usermetadata import asyncio as metadata

from conftest import auth_headers, make_client, reset_st
from supertokens_rownd import reconcile_user
from supertokens_rownd import supertokens_repository as repo
from supertokens_rownd.admin_finalization import FINAL_KEY
from supertokens_rownd.canonical_republish import (
    CanonicalRepublishRefusal, plan_canonical_republish, project_presentation, republish_canonical_presentation,
)
from supertokens_rownd.config import get_active_rownd_config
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


@pytest.mark.parametrize("existing", [False, True])
async def test_migration_publishes_to_literal_sdk_owner(core_url, rownd_client, core_calls, existing):
    config = {"metadata_mode": "dual-write"}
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
