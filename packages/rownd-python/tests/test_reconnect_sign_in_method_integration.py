from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from supertokens_python.asyncio import get_user, list_users_by_account_info
from supertokens_python import asyncio as core
from supertokens_python.recipe.accountlinking import asyncio as linking
from supertokens_python.recipe.emailverification import asyncio as verification
from supertokens_python.recipe.session import asyncio as sessions
from supertokens_python.recipe.session.exceptions import UnauthorisedError
from supertokens_python.recipe.session.recipe import SessionRecipe
from supertokens_python.recipe.session.recipe_implementation import RecipeImplementation
from supertokens_python.recipe.thirdparty import asyncio as thirdparty
from supertokens_python.recipe.thirdparty.interfaces import ManuallyCreateOrUpdateUserOkResult
from supertokens_python.recipe.thirdparty.recipe import ThirdPartyRecipe
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.recipe.usermetadata import asyncio as metadata
from supertokens_python.types.base import AccountInfoInput

from conftest import auth_headers, make_client, reset_st, session_headers
from supertokens_rownd import reconcile_user
from supertokens_rownd import disconnected_sign_in_identities as policy
from supertokens_rownd import session_authentication as authentication
from supertokens_rownd.constants import PASSWORDLESS_RECEIPT_BINDING
from supertokens_rownd.errors import DisconnectedSignInMethodError
from test_connected_sign_in_methods_integration import (
    METHODS,
    _disconnect,
    _email_headers,
    _listed,
    _provider,
    connected_account as connected_account,
)
from test_disconnect_policy_integration import _email_sign_in
from test_reconnect_sign_in_method import WIRE

pytestmark = pytest.mark.asyncio


def _google(client, headers=None, *, marker=None, link: bool | None = True, fdi="3.1", subject=None, email=None):
    return client.post(
        "/auth/signinup", headers={**session_headers(), **(headers or {}), "rid": "thirdparty", "fdi-version": fdi},
        json={
            "thirdPartyId": "google",
            "oAuthTokens": {**({"fixture_subject": subject} if subject else {}), **({"fixture_email": email} if email else {})},
            **({"reconnect": marker} if marker is not None else {}),
            **({"shouldTryLinkingWithSessionUser": link} if link is not None else {}),
        },
    )


def _denied(response, reason):
    expected = WIRE["unmarked_denial"]
    assert reason == expected["reason"] or reason in WIRE["marked_policy_reasons"]
    assert response.status_code == 200 and response.json() == {**expected, "reason": reason}
    assert not any(name in response.headers for name in ("st-access-token", "st-refresh-token", "front-token", "set-cookie"))


async def _disconnect_and_sign_in(client, alias, email):
    headers = await _email_headers(client, email)
    row = next(row for row in _listed(client, headers)["methods"] if row["kind"] == "sso")
    response = _disconnect(client, headers, alias, row["id"])
    assert response.json() == {"status": "OK", "signed_out": True}, response.text
    return {"method_id": row["id"], "expected_user_id": alias}, await _email_headers(client, email)


def _disconnected_row(client, headers, marker):
    response = client.get(METHODS, headers=headers, params={"include_disconnected": "1"})
    assert response.status_code == 200, response.text
    rows = [row for row in response.json()["methods"] if row["id"] == marker["method_id"]]
    assert len(rows) == 1
    return rows[0]


async def _session(headers):
    session = await sessions.get_session_without_request_response(headers["Authorization"].removeprefix("Bearer "))
    assert session is not None
    return session


async def _subject_users(subject):
    return await list_users_by_account_info(
        "public", AccountInfoInput(third_party=ThirdPartyInfo(third_party_id="google", third_party_user_id=subject)),
    )


def _subject(alias):
    return "subject-" + alias.removeprefix("rownd-")


async def test_reconnect_requires_a_marked_verified_subject_and_the_correct_fresh_session(connected_account, monkeypatch):
    client, owner, alias, email, old_recipe, retained, _ = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)
    original = await _session(headers)
    binding = original.get_access_token_payload()[PASSWORDLESS_RECEIPT_BINDING]
    _denied(_google(client, headers), "SIGN_IN_METHOD_DISCONNECTED")
    _denied(_google(client, link=False), "SIGN_IN_METHOD_DISCONNECTED")
    for link, fdi in ((None, "3.1"), (False, "3.1"), (True, "1.18")):
        _denied(_google(client, headers, marker=marker, link=link, fdi=fdi), "SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST")
    _denied(_google(client, headers, marker={**marker, "expected_tenant_id": "public"}),
            "SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST")

    other = await _email_sign_in(client, f"other-{uuid4().hex}@example.com")
    other_headers = auth_headers(other.headers["st-access-token"])
    _denied(_google(client, other_headers, marker=marker), "SIGN_IN_METHOD_ACCOUNT_CHANGED")
    other_session = await _session(other_headers)
    _denied(_google(client, other_headers, marker={**marker, "expected_user_id": other_session.get_user_id()}),
            "SIGN_IN_METHOD_RECONNECT_NOT_FOUND")
    with monkeypatch.context() as patch:
        clock = authentication.get_timestamp_ms
        patch.setattr(authentication, "get_timestamp_ms", lambda: clock() + 600_001)
        _denied(_google(client, headers, marker=marker), "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED")
        stale = _disconnected_row(client, headers, marker)
        assert not stale["can_reconnect"] and stale["reconnect_block_reason"] == "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"
    assert await sessions.get_session_information(original.get_handle()) is not None

    wrong_subject = uuid4().hex
    _denied(_google(client, headers, marker=marker, subject=wrong_subject), "SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH")
    assert not await _subject_users(wrong_subject)
    assert not await _subject_users(_subject(alias))
    state = await policy.inspect_sign_in_method_policy(alias)
    assert not any(row["reconnects"] for row in state["rows"])
    assert _disconnected_row(client, headers, marker) == {"id": marker["method_id"], **WIRE["disconnected_google_row"]}

    result = _google(client, headers, marker=marker)
    assert result.json()["status"] == "OK", result.text
    assert result.json()["createdNewRecipeUser"] and result.json()["user"]["id"] == alias
    assert "st-refresh-token" not in result.headers
    kept_headers = auth_headers(result.headers.get("st-access-token", headers["Authorization"].removeprefix("Bearer ")))
    kept = await _session(kept_headers)
    assert kept.get_handle() == original.get_handle()
    assert kept.get_access_token_payload()[PASSWORDLESS_RECEIPT_BINDING] == binding
    assert kept.get_recipe_user_id() == retained
    state = await policy.inspect_sign_in_method_policy(alias)
    assert all(not row["intents"] and not row["completions"] and not row["reconnects"] for row in state["rows"])
    assert any(row["retiredAnchor"]["userId"] == owner for row in state["rows"] if "retiredAnchor" in row)
    assert any(not row["ownerEntryKeys"] for row in state["indexes"]) or not state["indexes"]
    with pytest.raises(UnauthorisedError, match="SIGN_IN_METHOD_DISCONNECTED"):
        await sessions.create_new_session_without_request_response("public", old_recipe)
    with pytest.raises(UnauthorisedError, match="SIGN_IN_METHOD_DISCONNECTED"):
        await verification.create_email_verification_token("public", old_recipe)
    with pytest.raises(DisconnectedSignInMethodError) as failure:
        await policy.assert_no_disconnected_sign_in_methods(alias)
    assert failure.value.code == "DISCONNECT_RESTORATION_BLOCKED"
    assert _google(client, link=False).json()["user"]["id"] == alias
    _denied(_google(client, kept_headers, marker=marker), "SIGN_IN_METHOD_RECONNECT_NOT_FOUND")
    assert _disconnect(client, kept_headers, alias, marker["method_id"]).json() == {"status": "OK", "signed_out": True}


@pytest.mark.parametrize("connected_account", [(True, "dual-write", False)], indirect=True)
@pytest.mark.parametrize("changed_email", [False, True], ids=["noop", "changed-email"])
async def test_migrate_is_session_only_after_retired_anchor_reconnect(
    connected_account, rownd_client, monkeypatch, changed_email,
):
    from supertokens_rownd import plugin_implementation, supertokens_repository

    client, owner, alias, email, old_recipe, _, _ = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)
    assert _google(client, headers, marker=marker).json()["status"] == "OK"
    profile = {
        "state": "enabled",
        "data": {"user_id": alias, "email": email, "google_id": _subject(alias)},
        "verified_data": {"email": True, "google_id": _subject(alias)},
    }
    await metadata.update_user_metadata(owner, {"original_rownd_user": profile, "rownd_migration_complete": True})
    rownd_client.user_id = alias
    rownd_client.user_info = {
        **profile, "data": {**profile["data"], "email": f"changed-{email}" if changed_email else email},
    }
    before = {id_: (await metadata.get_user_metadata(id_)).metadata for id_ in (owner, alias)}
    assert "rownd_retired_primary_anchor" in before[owner]
    assert not any(policy.has_sign_in_method_policy(raw) for raw in before.values())
    user = await get_user(alias)
    assert user is not None
    writes = AsyncMock(wraps=metadata.update_user_metadata)
    republish = AsyncMock(wraps=plugin_implementation.republish_after_migration)
    replan = AsyncMock(wraps=supertokens_repository.migrate_rownd_user_and_create_session)
    consolidated = AsyncMock(wraps=plugin_implementation._resolve_consolidated_owner)
    monkeypatch.setattr(metadata, "update_user_metadata", writes)
    monkeypatch.setattr(plugin_implementation, "republish_after_migration", republish)
    monkeypatch.setattr(supertokens_repository, "migrate_rownd_user_and_create_session", replan)
    monkeypatch.setattr(plugin_implementation, "_resolve_consolidated_owner", consolidated)

    response = client.post("/auth/plugin/rownd/migrate", headers=auth_headers("rownd-jwt"))
    assert response.status_code == 200 and response.json() == {"status": "OK"}, response.text
    session = await _session(auth_headers(response.headers["st-access-token"]))
    assert session.get_user_id() == alias and session.get_recipe_user_id() != old_recipe
    assert any(method.recipe_user_id == session.get_recipe_user_id() and "public" in method.tenant_ids
               for method in user.login_methods)
    updated = await get_user(alias)
    assert updated is not None and updated.to_json() == user.to_json()
    replan.assert_not_awaited()
    consolidated.assert_not_awaited()
    republish.assert_not_awaited()
    writes.assert_not_awaited()
    assert {id_: (await metadata.get_user_metadata(id_)).metadata for id_ in (owner, alias)} == before
    result = await reconcile_user(rownd_user_id=alias, dry_run=True)
    assert result["status"] == "BLOCKED" and result["error_code"] == "DISCONNECT_RESTORATION_BLOCKED"


@pytest.mark.parametrize("connected_account", [(False, "canonical", False)], indirect=True)
@pytest.mark.parametrize("interruption", ["link", "index", "internal", "sdk", "index-only"])
async def test_retry_after_interrupted_reconnect(
    connected_account, core_url, rownd_client, monkeypatch, interruption,
):
    client, owner, alias, email, _, _, _ = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)
    original = await _session(headers)
    update = metadata.update_user_metadata
    injected = []

    async def stop_lift(id_, patch, context):
        removal = any(value is None for value in patch.values())
        if removal and (id_.startswith("rownd_dsi:") if interruption == "index" else
                        id_ == owner if interruption == "internal" else id_ == alias):
            injected.append(id_)
            raise RuntimeError("interrupted lift")
        return await update(id_, patch, context)

    async def stop_after_link(*_):
        from supertokens_rownd.reconnect_sign_in_method import INCOMPLETE, reconnect_failure
        injected.append("link")
        reconnect_failure(INCOMPLETE)

    with monkeypatch.context() as patch:
        if interruption in {"link", "index-only"}:
            from supertokens_rownd import plugin
            patch.setattr(plugin, "finish_reconnect", stop_after_link)
        else:
            patch.setattr(metadata, "update_user_metadata", stop_lift)
        _denied(_google(client, headers, marker=marker), "SIGN_IN_METHOD_OPERATION_INCOMPLETE")
    assert injected
    user = await get_user(alias)
    assert user is not None
    linked = next(method.recipe_user_id for method in user.login_methods if method.recipe_id == "thirdparty")
    before = await policy.inspect_sign_in_method_policy(alias)
    first = {record["attemptId"] for row in before["rows"] for record in row["reconnects"]}
    assert len(first) == 1
    sdk_row = next(row for row in before["rows"] if row["ownerId"] == alias)
    assert sdk_row["intents"] and sdk_row["completions"]
    if interruption == "sdk":
        internal = next(row for row in before["rows"] if row["ownerId"] == owner)
        assert not internal["intents"] and not internal["completions"]
        assert not any(row["ownerEntryKeys"] for row in before["indexes"])
        _assert_older_instance(core_url, alias, linked.get_as_string(), marker, headers, blocked=True)
    if interruption == "index-only":
        # A legacy edit can leave only the index and attempts. Retry must restore the SDK deny
        # before removing the index, rather than treating the diagnostic attempt as proof.
        hash_ = sdk_row["intents"][0]["identityHash"]
        keys = [policy.POLICY_PREFIX + hash_, policy.POLICY_PREFIX + "completion_" + hash_]
        for id_ in (owner, alias):
            await update(id_, dict.fromkeys(keys))

    client.close()
    reset_st()
    client = make_client(
        core_url, rownd_client, provider_override=_provider(
            _subject(alias), f"sso-{alias.removeprefix('rownd-')}@example.com",
        ),
        enable_email_verification=True, plugin_config={
            "metadata_mode": "canonical", "disable_rownd_user_migration": True,
            "connected_sign_in_methods": {"enabled": True},
            "app_config": {"signInMethods": [{"method": "email"}]},
        },
    )
    assert all(row["id"] != marker["method_id"] for row in _listed(client, headers)["methods"])
    pending = _disconnected_row(client, headers, marker)
    assert pending["pending_reconnect"] and pending["can_reconnect"] and not pending["can_disconnect"]
    assert _disconnect(client, headers, alias, marker["method_id"]).json()["error_code"] == "SIGN_IN_METHOD_ALREADY_DISCONNECTED"
    _denied(_google(client, headers), "SIGN_IN_METHOD_DISCONNECTED")
    _denied(_google(client, link=False), "SIGN_IN_METHOD_DISCONNECTED")
    with pytest.raises(UnauthorisedError, match="SIGN_IN_METHOD_DISCONNECTED"):
        await sessions.create_new_session_without_request_response("public", linked)

    impl = SessionRecipe.get_instance().recipe_implementation
    assert isinstance(impl, RecipeImplementation)
    legacy = RecipeImplementation(impl.querier, impl.config, impl.app_info)
    seeded = await legacy.create_new_session(alias, linked, {}, {}, True, "public", {})
    refresh = seeded.get_all_session_tokens_dangerously()["refreshToken"]
    assert refresh
    denied = client.post("/auth/session/refresh", headers={**auth_headers(refresh), "fdi-version": "3.1"})
    assert denied.status_code == 401, denied.text
    assert not denied.headers.get("st-access-token") and not denied.headers.get("st-refresh-token")
    assert await sessions.get_session_information(seeded.get_handle()) is None

    attempts = set()

    async def observe(id_, patch, context):
        attempts.update(value["attemptId"] for key, value in patch.items()
                        if key.startswith("rownd_sign_in_method_reconnect_") and value is not None)
        if interruption == "index-only" and id_.startswith("rownd_dsi:"):
            raw = (await metadata.get_user_metadata(alias)).metadata
            assert policy.has_sign_in_method_policy(raw)
        return await update(id_, patch, context)

    with monkeypatch.context() as patch:
        patch.setattr(metadata, "update_user_metadata", observe)
        result = _google(client, headers, marker=marker)
    assert result.json()["status"] == "OK" and not result.json()["createdNewRecipeUser"], result.text
    assert len(attempts) == 1 and not attempts & first
    assert (await _session(headers)).get_handle() == original.get_handle()
    assert await sessions.get_session_information(original.get_handle()) is not None
    if interruption == "sdk":
        _assert_older_instance(core_url, alias, linked.get_as_string(), marker, headers, blocked=False)


def _assert_older_instance(core_url, alias, recipe, marker, headers, *, blocked):
    old_src = os.environ.get("ROWND_RECONNECT_OLD_PYTHON_SRC")
    if not old_src:
        return
    script = Path(__file__).with_name("reconnect_older_instance.py")
    payload = json.dumps({
        "core": core_url, "alias": alias, "recipe": recipe,
        "marker": marker, "headers": headers, "blocked": blocked,
    })
    result = subprocess.run(
        [sys.executable, str(script)], input=payload, text=True, capture_output=True, timeout=60,
        env={**os.environ, "PYTHONPATH": old_src},
    )
    assert result.returncode == 0, result.stderr + result.stdout


async def test_reconnect_is_unavailable_when_management_is_disabled(connected_account):
    client, _, alias, email, _, _, disable = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)
    disable()
    _denied(_google(client, headers, marker=marker), "SIGN_IN_METHOD_RECONNECT_UNAVAILABLE")
    _denied(_google(client, headers), "SIGN_IN_METHOD_DISCONNECTED")


@pytest.mark.parametrize("standalone", ["clean", "metadata", "session"])
async def test_standalone_reconnect_candidate(connected_account, standalone):
    client, _, alias, email, _, _, _ = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)
    subject = _subject(alias)
    sso = await thirdparty.manually_create_or_update_user(
        "public", "google", subject, f"orphan-{uuid4().hex}@example.com", True,
    )
    assert isinstance(sso, ManuallyCreateOrUpdateUserOkResult) and not sso.user.is_primary_user
    seeded = None
    if standalone == "metadata":
        await metadata.update_user_metadata(sso.user.id, {"standalone": True})
    elif standalone == "session":
        impl = SessionRecipe.get_instance().recipe_implementation
        assert isinstance(impl, RecipeImplementation)
        legacy = RecipeImplementation(impl.querier, impl.config, impl.app_info)
        seeded = await legacy.create_new_session(sso.user.id, sso.recipe_user_id, {}, {}, True, "public", {})
    result = _google(client, headers, marker=marker)
    if standalone == "session":
        _denied(result, "SIGN_IN_METHOD_RECONNECT_CONFLICT")
        assert (await _subject_users(subject))[0].id == sso.user.id
        with pytest.raises(UnauthorisedError, match="SIGN_IN_METHOD_DISCONNECTED"):
            await sessions.create_new_session_without_request_response("public", sso.recipe_user_id)
        assert seeded is not None
        refresh = seeded.get_all_session_tokens_dangerously()["refreshToken"]
        assert refresh
        with pytest.raises(UnauthorisedError, match="SIGN_IN_METHOD_DISCONNECTED"):
            await sessions.refresh_session_without_request_response(refresh, disable_anti_csrf=True)
        assert await sessions.get_session_information(seeded.get_handle()) is None
    else:
        assert result.json()["status"] == "OK", result.text
        assert result.json()["createdNewRecipeUser"] == (standalone == "metadata")
        users = await _subject_users(subject)
        assert [user.id for user in users] == [alias]
        assert "standalone" not in (await metadata.get_user_metadata(alias)).metadata


async def test_reconnect_refuses_subject_claimed_by_another_primary_after_preflight(connected_account, monkeypatch):
    client, _, alias, email, _, _, _ = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)
    implementation = ThirdPartyRecipe.get_instance().recipe_implementation
    sign_in_up = implementation.sign_in_up
    subject = _subject(alias)
    claimed = []

    async def claim_before_sign_in(**kwargs):
        other = await thirdparty.manually_create_or_update_user("public", "google", subject, kwargs["email"], True)
        assert isinstance(other, ManuallyCreateOrUpdateUserOkResult)
        assert (await linking.create_primary_user(other.recipe_user_id)).status == "OK"
        claimed.append(other.user.id)
        return await sign_in_up(**kwargs)

    monkeypatch.setattr(implementation, "sign_in_up", claim_before_sign_in)
    _denied(_google(client, headers, marker=marker), "SIGN_IN_METHOD_RECONNECT_CONFLICT")
    assert len(claimed) == 1 and claimed[0] != alias
    assert [user.id for user in await _subject_users(subject)] == claimed


async def test_reconnect_cannot_link_to_another_primary_with_the_provider_email(connected_account):
    client, _, alias, email, _, _, _ = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)
    taken_email = f"other-{uuid4().hex}@example.com"
    other = await _email_sign_in(client, taken_email)
    other_session = await _session(auth_headers(other.headers["st-access-token"]))
    assert (await linking.create_primary_user(other_session.get_recipe_user_id())).status == "OK"
    _denied(_google(client, headers, marker=marker, email=taken_email), "SIGN_IN_METHOD_RECONNECT_CONFLICT")
    assert not await _subject_users(_subject(alias))


async def test_commit_point_preserves_another_attempt_but_does_not_keep_blocking(connected_account, monkeypatch):
    client, owner, alias, email, _, _, _ = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)
    update = metadata.update_user_metadata
    newer_id = uuid4().hex

    async def interleave_and_lose_response(id_, patch, context):
        clearing_policy = any(key.startswith(policy.POLICY_PREFIX) and value is None for key, value in patch.items())
        if clearing_policy and id_ == alias:
            assert not any(key.startswith("rownd_sign_in_method_reconnect_") for key in patch)
        written = await update(id_, patch, context)
        if clearing_policy and id_ == alias:
            raise RuntimeError("response lost after final write")
        if clearing_policy and id_ == owner:
            attempts = {key: {**value, "attemptId": newer_id}
                        for key, value in (await metadata.get_user_metadata(alias)).metadata.items()
                        if key.startswith("rownd_sign_in_method_reconnect_")}
            assert attempts
            await update(alias, attempts)
        return written

    with monkeypatch.context() as patch:
        patch.setattr(metadata, "update_user_metadata", interleave_and_lose_response)
        _denied(_google(client, headers, marker=marker), "SIGN_IN_METHOD_OPERATION_INCOMPLETE")
    state = await policy.inspect_sign_in_method_policy(alias)
    assert [entry["attemptId"] for row in state["rows"] for entry in row["reconnects"]] == [newer_id]
    assert _google(client, link=False).json()["user"]["id"] == alias
    _denied(_google(client, headers, marker=marker), "SIGN_IN_METHOD_RECONNECT_NOT_FOUND")
    assert _disconnect(client, headers, alias, marker["method_id"]).json() == {"status": "OK", "signed_out": True}
    assert _google(client, await _email_headers(client, email), marker=marker).json()["status"] == "OK"


async def test_account_delete_clears_attempt_anchor_and_index(connected_account, monkeypatch):
    from supertokens_rownd.reconnect_sign_in_method import INCOMPLETE, reconnect_failure
    from supertokens_rownd import plugin

    client, owner, alias, email, _, _, _ = connected_account
    marker, headers = await _disconnect_and_sign_in(client, alias, email)

    async def interrupt(*_):
        reconnect_failure(INCOMPLETE)

    monkeypatch.setattr(plugin, "finish_reconnect", interrupt)
    _denied(_google(client, headers, marker=marker), INCOMPLETE)
    state = await policy.inspect_sign_in_method_policy(alias)
    assert all(row["reconnects"] and row["retiredAnchor"] for row in state["rows"] if row["ownerId"] in (owner, alias))
    index = state["indexes"][0]["indexId"]
    await core.delete_user(alias)
    assert await get_user(alias) is None
    for id_ in (owner, alias, index):
        assert not any(map(policy.is_sign_in_method_operational_metadata_key,
                           (await metadata.get_user_metadata(id_)).metadata))


@pytest.mark.parametrize("management_enabled", [False, True])
async def test_non_sso_refresh_adds_one_core_user_read(core_url, rownd_client, monkeypatch, management_enabled):
    from supertokens_rownd import plugin

    client = make_client(core_url, rownd_client, plugin_config={
        "metadata_mode": "canonical", "disable_rownd_user_migration": True,
        "connected_sign_in_methods": {"enabled": management_enabled},
    })
    email = f"refresh-{uuid4().hex}@example.com"
    tokens = [(await _email_sign_in(client, email)).headers["st-refresh-token"] for _ in range(2)]
    calls = []
    send = httpx.AsyncClient.send
    origin = httpx.URL(core_url)

    async def observe(self, request, *args, **kwargs):
        if (request.url.host, request.url.port) == (origin.host, origin.port):
            calls.append((request.method, request.url.path))
        return await send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", observe)
    with monkeypatch.context() as patch:
        patch.setattr(plugin, "check_sign_in_method_refresh", AsyncMock())
        assert client.post("/auth/session/refresh", headers=auth_headers(tokens[0])).status_code == 200
    baseline = calls[:]
    calls.clear()
    assert client.post("/auth/session/refresh", headers=auth_headers(tokens[1])).status_code == 200
    assert Counter(calls) == Counter(baseline) + Counter({("GET", "/user/id"): 1})
