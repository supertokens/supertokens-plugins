from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from supertokens_python.interfaces import GetUserIdMappingOkResult
from supertokens_python.types import LoginMethod, RecipeUserId, User

from supertokens_rownd import disconnected_sign_in_identities as policy
from supertokens_rownd.authentication_response import BufferedAuthenticationResponse
from supertokens_rownd.errors import DisconnectedSignInMethodError
from supertokens_rownd.rownd_compatibility import build_rownd_user_metadata, get_canonical_presentation_metadata, public_metadata
from supertokens_rownd.types import JsonDict
from supertokens_rownd.sign_in_method_policy_log import sha256_node_utf8

NODE_SUBJECT = "ผู้ใช้🦊"
NODE_HASH = "a328620d5b7cd63871ca0f1d33b08d98a8f216ceab9b268139ceceec2baf38bc"
NODE_INDEX_ID = "rownd_dsi:a328620d5b7cd63871ca0f1d33b08d98a8f216ceab9b268139ceceec2baf38bc"
NODE_INDEX_KEY = "rownd_disconnected_sign_in_identity_index:2c5a825c04c78c6a395ac7f3bc208f863f6334adeadec16b73f4a0e8f814a330"
NODE_INTENT_KEY = "rownd_disconnected_sign_in_identity_a328620d5b7cd63871ca0f1d33b08d98a8f216ceab9b268139ceceec2baf38bc"
NODE_COMPLETION_KEY = "rownd_disconnected_sign_in_identity_completion_a328620d5b7cd63871ca0f1d33b08d98a8f216ceab9b268139ceceec2baf38bc"
OWNER = "rownd-fixture-owner"
ALIAS = "mapped-rownd-id"
RECIPE = "provider-recipe"
NODE_INTENT = {
    "version": 1, "userId": OWNER, "recipeUserId": RECIPE, "tenantId": "public",
    "providerId": "google", "identityHash": NODE_HASH,
}
NODE_INDEX_ENTRY = {"version": 1, "ownerId": OWNER, "tenantId": "public", "providerId": "google", "at": 1795998241000}

pytestmark = pytest.mark.asyncio


def _user(owner=OWNER, *methods):
    return cast(User, SimpleNamespace(id=owner, login_methods=list(methods), is_primary_user=True))


def _method(id_, provider=None, subject=NODE_SUBJECT):
    third_party = SimpleNamespace(id=provider, user_id=subject) if provider else None
    return cast(LoginMethod, SimpleNamespace(
        recipe_id="thirdparty" if provider else "passwordless", recipe_user_id=RecipeUserId(id_),
        third_party=third_party, tenant_ids=["public"],
    ))


@pytest.fixture
def store(monkeypatch):
    rows: dict[str, dict[str, Any]] = {}
    users = {}
    mappings = {}

    async def get_raw(id_, _context):
        return SimpleNamespace(metadata=dict(rows.get(id_, {})))

    async def update(id_, values, _context):
        raw = rows.setdefault(id_, {})
        for key, value in values.items():
            if value is None:
                raw.pop(key, None)
            else:
                raw[key] = value
        return SimpleNamespace(metadata=raw)

    async def clear(id_, _context):
        rows.pop(id_, None)

    async def get_mapping(id_, kind, _context):
        return mappings.get((id_, kind))

    async def get_user(id_, _context):
        return users.get(id_)

    monkeypatch.setattr(policy.metadata_api, "get_user_metadata", get_raw)
    monkeypatch.setattr(policy.metadata_api, "update_user_metadata", update)
    monkeypatch.setattr(policy.metadata_api, "clear_user_metadata", clear)
    monkeypatch.setattr(policy.core, "get_user_id_mapping", get_mapping)
    monkeypatch.setattr(policy.core, "get_user", get_user)
    return rows, users, mappings


def _presence(user, raw, linked=None, published=None) -> policy.PolicyPresence:
    return {"user": user, "primary_user_id": OWNER, "primary_metadata": raw, "combined_metadata": {},
            "linked_metadata": linked or [], "sdk_metadata": published}


async def test_node_hash_wire_format():
    assert sha256_node_utf8("x\ud800y") == "0b37743370331e33808c0dd0167563798a3c324504cf0055d2b0ac81578d2c58"
    assert policy.sign_in_identity_hash("public", "google", NODE_SUBJECT) == NODE_HASH
    value = 'München雪😀"\\\n\0\u2028\ud800'
    assert policy.sign_in_identity_hash("public", "google", value) == (
        "c991bfed709695f758faa908dd9e7f39b914de7c04e932927d2dfad687f9b616"
    )
    assert policy.sign_in_identity_hash("public", "google", value.replace("😀", "\ud83d\ude00")) == (
        "c991bfed709695f758faa908dd9e7f39b914de7c04e932927d2dfad687f9b616"
    )


async def test_node_intent_and_completion_are_enforced_and_hidden(store):
    rows, users, _ = store
    provider, retained = _method(RECIPE, "google"), _method(OWNER)
    user = users[OWNER] = _user(OWNER, provider, retained)
    row: JsonDict = {NODE_INTENT_KEY: NODE_INTENT, NODE_COMPLETION_KEY: {**NODE_INTENT, "completed": True}}
    rows[OWNER] = row
    gate = await policy.read_policy_gate(OWNER, presence=_presence(user, row))
    assert gate.policy and gate.policy.methods == [{**NODE_INTENT, "completed": True}]
    assert policy.is_login_method_allowed_by_policy_gate(retained, "public", gate)
    assert not policy.is_login_method_allowed_by_policy_gate(provider, "public", gate)
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.check_sign_in_method_authentication(OWNER, RecipeUserId(RECIPE), "public", presence=_presence(user, row))
    assert error.value.code == "SIGN_IN_METHOD_DISCONNECTED"
    assert public_metadata({**row, "accepted": 1}) == {"accepted": 1}
    assert get_canonical_presentation_metadata(row) == {}
    assert build_rownd_user_metadata({"data": row, "meta": row}) == {"original_rownd_user": {"data": {}, "meta": {}}}


async def test_node_global_index_fails_closed_until_owner_is_confirmed_absent(store):
    rows, users, mappings = store
    rows[NODE_INDEX_ID] = {NODE_INDEX_KEY: NODE_INDEX_ENTRY}
    users[OWNER] = _user()
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.assert_sign_in_identity_not_indexed("public", "google", NODE_SUBJECT)
    assert error.value.owner_id == OWNER
    del users[OWNER]
    mappings[OWNER, "SUPERTOKENS"] = GetUserIdMappingOkResult(OWNER, ALIAS)
    with pytest.raises(DisconnectedSignInMethodError):
        await policy.assert_sign_in_identity_not_indexed("public", "google", NODE_SUBJECT)
    mappings.clear()
    await policy.assert_sign_in_identity_not_indexed("public", "google", NODE_SUBJECT)
    rows[NODE_INDEX_ID][NODE_INDEX_KEY] = {**NODE_INDEX_ENTRY, "ownerId": "not-the-key-owner"}
    with pytest.raises(DisconnectedSignInMethodError):
        await policy.assert_sign_in_identity_not_indexed("public", "google", NODE_SUBJECT)


async def test_writes_node_compatible_intent_completion_and_index(store, monkeypatch):
    rows, users, _ = store
    users[OWNER] = users[RECIPE] = _user(OWNER, _method(RECIPE, "google"), _method(OWNER))
    monkeypatch.setattr(policy, "get_timestamp_ms", lambda: NODE_INDEX_ENTRY["at"])
    args: dict[str, Any] = {"user_id": OWNER, "recipe_user_id": RECIPE, "tenant_id": "public", "provider_id": "google",
                           "provider_user_id": NODE_SUBJECT}
    await policy.record_disconnected_sign_in_method(**args)
    await policy.complete_disconnected_sign_in_method(**args)
    await policy.record_disconnected_sign_in_method(**args)
    assert rows == {
        OWNER: {NODE_INTENT_KEY: NODE_INTENT, NODE_COMPLETION_KEY: {**NODE_INTENT, "completed": True}},
        NODE_INDEX_ID: {NODE_INDEX_KEY: NODE_INDEX_ENTRY},
    }


async def test_reconnect_operational_rows_match_node_and_never_become_profile_data(store, monkeypatch):
    rows, users, mappings = store
    users[OWNER] = users[ALIAS] = _user(ALIAS, _method(RECIPE))
    mappings[ALIAS, "EXTERNAL"] = mappings[OWNER, "SUPERTOKENS"] = GetUserIdMappingOkResult(OWNER, ALIAS)
    monkeypatch.setattr(policy, "get_timestamp_ms", lambda: NODE_INDEX_ENTRY["at"])
    record = cast(policy.DisconnectedSignInMethod, {**NODE_INTENT, "recipeUserId": OWNER, "completed": True})
    await policy.write_reconnect_record(record, "attempt", {})
    attempt = {"version": 1, "attemptId": "attempt", "userId": OWNER, "tenantId": "public", "providerId": "google",
               "identityHash": NODE_HASH, "disconnectedRecipeUserId": OWNER, "startedAt": NODE_INDEX_ENTRY["at"]}
    anchor = {"version": 1, "userId": OWNER, "at": NODE_INDEX_ENTRY["at"]}
    expected = {"rownd_sign_in_method_reconnect_" + NODE_HASH: attempt, "rownd_retired_primary_anchor": anchor}
    assert rows == {ALIAS: expected, OWNER: expected}
    for raw in rows.values():
        assert not policy.has_sign_in_method_policy(raw)
        assert not public_metadata(raw)
        assert not get_canonical_presentation_metadata(raw)
        assert policy.has_sign_in_method_restoration_block(raw)
    state = await policy.read_reconnect_state(OWNER, [], {})
    assert not state.records and not state.indexed and state.attempts == [attempt, attempt]


async def test_unknown_policy_denies_matching_factor_without_locking_out_unrelated_recipe(store):
    rows, users, _ = store
    user = users[OWNER] = _user(OWNER, _method(RECIPE, "google"), _method(OWNER))
    row = rows[OWNER] = {NODE_INTENT_KEY: {**NODE_INTENT, "version": 42}}
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.check_sign_in_method_authentication(OWNER, RecipeUserId(RECIPE), "public", presence=_presence(user, row))
    assert error.value.code == "SIGN_IN_METHOD_DISCONNECTED"
    await policy.check_sign_in_method_authentication(OWNER, RecipeUserId(OWNER), "public", presence=_presence(user, row))
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.get_disconnected_sign_in_methods(OWNER)
    assert error.value.code == "DISCONNECT_POLICY_INVALID"


async def test_linked_policy_is_not_copied_and_detects_reassociation(store):
    rows, users, _ = store
    user = users[OWNER] = _user(OWNER, _method(RECIPE, "google"), _method(OWNER))
    row = rows[RECIPE] = {NODE_INTENT_KEY: {**NODE_INTENT, "userId": RECIPE}}
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.read_policy_gate(OWNER, presence=_presence(user, {}, [(RECIPE, row)]))
    assert error.value.code == "DISCONNECT_OWNER_CHANGED"


async def test_mapped_publication_previews_copies_and_rejects_conflicting_alias(store):
    from supertokens_rownd import publish_sign_in_method_policy

    rows, users, mappings = store
    users[OWNER] = users[ALIAS] = _user(ALIAS, _method(RECIPE, "google"), _method(ALIAS))
    mappings[ALIAS, "EXTERNAL"] = mappings[OWNER, "SUPERTOKENS"] = GetUserIdMappingOkResult(OWNER, ALIAS)
    rows[OWNER] = {NODE_INTENT_KEY: NODE_INTENT}
    assert await publish_sign_in_method_policy(ALIAS, dry_run=True) == {"userId": ALIAS, "keys": [NODE_INTENT_KEY]}
    assert ALIAS not in rows
    await policy.publish_sign_in_method_policy(ALIAS, dry_run=False)
    assert rows[ALIAS] == rows[OWNER]
    rows[ALIAS][NODE_INTENT_KEY] = {**NODE_INTENT, "tenantId": "conflict"}
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.publish_sign_in_method_policy(ALIAS, dry_run=False)
    assert error.value.code == "DISCONNECT_POLICY_INVALID"


async def test_repair_does_not_remove_unknown_or_unmatched_completion(store):
    rows, users, _ = store
    users[OWNER] = _user()
    invalid_key = policy.POLICY_PREFIX + "invalid"
    unknown_key = policy.POLICY_PREFIX + "unknown"
    rows[OWNER] = {
        invalid_key: False, unknown_key: {"version": 2},
        NODE_COMPLETION_KEY: {**NODE_INTENT, "completed": True},
    }
    state = await policy.inspect_sign_in_method_policy(OWNER)
    assert state["rows"][0]["invalid"] == [
        {"key": invalid_key, "reason": "Invalid version 1 record fields", "removable": True},
        {"key": NODE_COMPLETION_KEY, "reason": "Completion has no matching version 1 intent", "removable": False},
    ]
    assert (await policy.repair_sign_in_method_policy(OWNER, remove=["invalid"], dry_run=True))["keys"] == [invalid_key]
    assert invalid_key in rows[OWNER]
    await policy.repair_sign_in_method_policy(OWNER, remove=["invalid"], dry_run=False)
    assert set(rows[OWNER]) == {unknown_key, NODE_COMPLETION_KEY}


async def test_deleted_owner_repair_preserves_unrelated_index_entries(store):
    rows, _, _ = store
    rows[OWNER] = {NODE_INTENT_KEY: NODE_INTENT, "ordinary": "retired"}
    rows[NODE_INDEX_ID] = {NODE_INDEX_KEY: NODE_INDEX_ENTRY, "unrelated": True}
    state = await policy.repair_sign_in_method_policy(OWNER, remove=["deleted-owner"], dry_run=False)
    assert state["indexIds"] == [NODE_INDEX_ID]
    assert OWNER not in rows
    assert rows[NODE_INDEX_ID] == {"unrelated": True}


async def test_no_policy_does_not_resolve_any_additional_core_addresses(store, monkeypatch):
    lookup = AsyncMock(side_effect=AssertionError("policy graph should not be read"))
    monkeypatch.setattr(policy, "_owner_for", lookup)
    user = _user(OWNER, _method(RECIPE, "google"))
    gate, method = await policy.check_sign_in_method_authentication(
        OWNER, RecipeUserId(RECIPE), "public", presence=_presence(user, {}),
    )
    assert gate.owner.user is user and gate.policy is None and method is None
    lookup.assert_not_awaited()


async def test_transition_fences_live_destination_without_copying_policy(store):
    rows, users, _ = store
    survivor = "survivor"
    users[survivor] = users[OWNER] = _user(survivor, _method(OWNER), _method(survivor))
    rows[OWNER] = {NODE_INTENT_KEY: NODE_INTENT}
    with policy.read_only_sign_in_method_policy(), pytest.raises(DisconnectedSignInMethodError):
        await policy.assert_no_disconnected_sign_in_methods_at_internal_owner(OWNER, {}, survivor)
    assert survivor not in rows
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.assert_no_disconnected_sign_in_methods_at_internal_owner(OWNER, {}, survivor)
    assert error.value.code == "DISCONNECT_RESTORATION_BLOCKED"
    fence = "rownd_disconnected_sign_in_identity_owner_transition_conflict_2c5a825c04c78c6a395ac7f3bc208f863f6334adeadec16b73f4a0e8f814a330"
    assert rows[survivor] == {fence: {"version": 1, "userId": survivor, "previousOwnerId": OWNER}}
    assert rows[OWNER] == {NODE_INTENT_KEY: NODE_INTENT}
    rows["retired-alias"] = {"rownd_migration_canonical_target": "", "rownd_migration_target": survivor}
    with pytest.raises(DisconnectedSignInMethodError) as malformed:
        await policy.get_disconnected_sign_in_methods("retired-alias")
    assert malformed.value.code == "DISCONNECT_OWNER_CHANGED"


async def test_rollback_of_email_metadata_never_clears_disconnect_row(store, monkeypatch):
    from supertokens_rownd import supertokens_repository as repo

    rows, _, _ = store
    clear = AsyncMock(side_effect=AssertionError("must not clear owner policy"))
    monkeypatch.setattr(repo, "get_primary_user_mapping", AsyncMock(return_value=None))
    monkeypatch.setattr(policy.metadata_api, "clear_user_metadata", clear)
    rows[OWNER] = {NODE_INTENT_KEY: NODE_INTENT, "ordinary": None, "profile": "updated", "flag": 1}
    await repo.replace_primary_user_metadata(OWNER, {"ordinary": None, "profile": "before", "flag": True})
    assert rows[OWNER] == {NODE_INTENT_KEY: NODE_INTENT, "ordinary": None, "profile": "before", "flag": True}
    assert rows[OWNER]["flag"] is True
    clear.assert_not_awaited()


async def test_policy_merge_uses_node_structural_numeric_equality():
    assert policy.merge_sign_in_method_policy(OWNER, {NODE_INTENT_KEY: NODE_INTENT}, {
        NODE_INTENT_KEY: {**NODE_INTENT, "version": 1.0},
    }) == {NODE_INTENT_KEY: NODE_INTENT}
    with pytest.raises(DisconnectedSignInMethodError):
        policy.merge_sign_in_method_policy(OWNER, {NODE_INTENT_KEY: NODE_INTENT}, {
            NODE_INTENT_KEY: {**NODE_INTENT, "version": True},
        })


@pytest.mark.parametrize("inspections", [None, {}])
async def test_phone_passwordless_cannot_link_detached_anchor_with_policy(store, inspections):
    from supertokens_rownd import plugin
    from supertokens_rownd.authentication_operation import PASSWORDLESS_LINK_CANDIDATE, PasswordlessIssuance
    from supertokens_rownd.types import RowndPluginConfig

    rows, _, _ = store
    rows[OWNER] = {NODE_INTENT_KEY: NODE_INTENT}
    original_link = AsyncMock()
    original = SimpleNamespace(link_accounts=original_link, delete_user=None, get_user=None, list_users_by_account_info=None)
    wrapped = plugin._accountlinking_function_override(RowndPluginConfig())(cast(Any, original))
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await wrapped.link_accounts(
            RecipeUserId(OWNER), "destination",
            {PASSWORDLESS_LINK_CANDIDATE: PasswordlessIssuance(inspections=inspections)},
        )
    assert error.value.code == "DISCONNECT_RESTORATION_BLOCKED"
    original_link.assert_not_awaited()


@pytest.mark.parametrize("provider", ["apple", "saml-corporate"])
async def test_provider_index_is_tenant_scoped(store, provider):
    rows, users, _ = store
    users[OWNER] = users[RECIPE] = _user(OWNER, _method(RECIPE, provider))
    await policy.record_disconnected_sign_in_method(
        user_id=OWNER, recipe_user_id=RECIPE, tenant_id="public", provider_id=provider, provider_user_id=NODE_SUBJECT,
    )
    index = "rownd_dsi:" + policy.sign_in_identity_hash("public", provider, NODE_SUBJECT)
    assert rows[index][NODE_INDEX_KEY]["providerId"] == provider
    await policy.assert_sign_in_identity_not_indexed("another-tenant", provider, NODE_SUBJECT)
    with pytest.raises(DisconnectedSignInMethodError):
        await policy.assert_sign_in_identity_not_indexed("public", provider, NODE_SUBJECT)


async def test_link_confirmation_reloads_a_policy_committed_after_discovery(store, monkeypatch):
    from supertokens_rownd import supertokens_repository as repo

    rows, users, _ = store
    candidate = _method(RECIPE, "google")
    users[RECIPE] = cast(User, SimpleNamespace(id=RECIPE, login_methods=[candidate], is_primary_user=False))
    rows[RECIPE] = {"first_name": "Donor"}
    user = users[OWNER] = _user(OWNER, _method(OWNER))
    monkeypatch.setattr(repo, "inspect_user_presentation_metadata", AsyncMock(return_value=_presence(user, {})))
    result = await policy.assert_sign_in_method_link_allowed(OWNER, RecipeUserId(RECIPE), {})
    assert result is not None and result.confirm is not None
    assert result.donor_metadata == {"first_name": "Donor"}
    rows[OWNER] = {NODE_INTENT_KEY: NODE_INTENT}
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await result.confirm(_user(OWNER, candidate, _method(OWNER)))
    assert error.value.code == "SIGN_IN_METHOD_DISCONNECTED"


async def test_reassociated_donor_after_discovery_is_denied_without_authentication_fencing(store):
    rows, users, _ = store
    donor = "previous-owner"
    rows[OWNER] = {NODE_INTENT_KEY: NODE_INTENT}
    original_user = users[OWNER] = _user(OWNER, _method(OWNER))
    gate = await policy.read_policy_gate(OWNER, presence=_presence(original_user, rows[OWNER]))
    users[OWNER] = users[donor] = _user(OWNER, _method(OWNER), _method(donor, "google", "other"))
    rows[donor] = {NODE_INTENT_KEY: {**NODE_INTENT, "userId": donor}}
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await policy.read_policy_gate(OWNER, previous=gate, presence=_presence(original_user, rows[OWNER]))
    assert error.value.code == "DISCONNECT_OWNER_CHANGED"
    assert rows[OWNER] == {NODE_INTENT_KEY: NODE_INTENT}


async def test_consolidation_checks_pinned_donor_again_before_publishing(store, monkeypatch):
    from importlib import import_module
    from supertokens_python import SupertokensConfig
    from supertokens_rownd.types import RowndPluginConfig

    reconciliation = import_module("supertokens_rownd.reconcile_user")
    rows, users, _ = store
    survivor = "survivor"
    users[survivor] = _user(survivor, _method(survivor))
    users[OWNER] = _user(OWNER, _method(OWNER))
    initial = {"graph": [{"id": OWNER, "owner": OWNER, "primary": True},
                         {"id": survivor, "owner": survivor, "primary": True}]}
    plan = {"target": survivor, "status": "READY", "initial": initial, "cursor": 0, "operations": []}
    operation = reconciliation.Reconciliation(RowndPluginConfig(), SupertokensConfig("http://unused"), {}, "public", {}, None)

    async def inspect(_):
        rows[OWNER] = {NODE_INTENT_KEY: NODE_INTENT}
        users[OWNER] = users[survivor] = _user(survivor, _method(OWNER), _method(survivor))
        return {"state": initial}

    monkeypatch.setattr(operation.store, "inspect_plan", inspect)
    with pytest.raises(DisconnectedSignInMethodError) as error:
        await operation.execute_owner(plan)
    assert error.value.code == "DISCONNECT_RESTORATION_BLOCKED"
    assert NODE_INTENT_KEY not in rows[survivor]
    assert list(rows[survivor]) == [policy._conflict_key(OWNER)]


async def test_response_buffer_defers_headers_cookies_status_and_body():
    from starlette.responses import Response
    from supertokens_python.framework.fastapi.fastapi_response import FastApiResponse

    native = Response()
    response = FastApiResponse(native)
    response.set_header("X-Existing", "initial")
    buffered = BufferedAuthenticationResponse(response)
    buffered.set_header("st-access-token", "fresh")
    buffered.remove_header("X-Existing")
    buffered.set_cookie("sAccessToken", "fresh", 1795998241000)
    buffered.set_status_code(201)
    buffered.set_json_content({"status": "OK"})
    assert native.headers.get("st-access-token") is None
    assert native.headers.get("set-cookie") is None
    assert response.get_header("X-Existing") == "initial"
    assert buffered.get_header("X-Existing") is None
    assert not native.body or native.body == b"null"
    buffered.publish()
    assert response.get_header("st-access-token") == "fresh"
    assert response.get_header("X-Existing") is None
    assert "sAccessToken=" in native.headers["set-cookie"]
    assert native.status_code == 201
    assert native.body == b'{"status":"OK"}'
