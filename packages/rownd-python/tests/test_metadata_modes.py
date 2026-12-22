from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.types import RecipeUserId

from supertokens_rownd import init
from supertokens_rownd import rownd_compatibility as compatibility
from supertokens_rownd import supertokens_repository as repo
from supertokens_rownd.canonical_republish import (
    CanonicalRepublishRefusal,
    merge_donor_metadata_into_canonical_owner,
    project_presentation,
    republish_after_migration,
    republish_canonical_presentation,
)
from supertokens_rownd.config import bind_request_config, get_metadata_mode, resolve_plugin_config_snapshot
from supertokens_rownd.errors import RowndEmailChangeError, RowndPluginError
from supertokens_rownd.plugin import _accountlinking_config_override
from supertokens_rownd.types import JsonDict, JsonValue, RowndPluginConfig


INTERNAL = "native-id"
SDK = "rownd-id"
LINKED = "linked-recipe"
MARKER = "rownd_profile_authority:"
VARIANTS = "rownd_app_variants"
AUTHORITY = "rownd_profile_authoritative_fields"


def settings(mode, **kwargs):
    return RowndPluginConfig(
        metadata_mode=mode, disable_rownd_user_migration=True,
        sub_brands={"blue": {}, "green": {}},
        schema={
            name: {"type": "string", "include_in_session_claims": True}
            for name in ("first_name", "last_name", "custom", "deleted")
        },
        **kwargs,
    )


@pytest.fixture
def core(monkeypatch):
    store: dict[str, JsonDict] = {}
    reads: list[tuple[str, str]] = []
    writes: list[tuple[str, JsonDict]] = []
    fail = set()
    methods = [
        SimpleNamespace(
            recipe_id="passwordless", recipe_user_id=RecipeUserId(method),
            email=email, verified=True, tenant_ids=["public", "private"],
            phone_number=None, time_joined=index + 1,
        )
        for index, (method, email) in enumerate([(INTERNAL, "old@example.org"), (LINKED, "new@example.org")])
    ]
    user = SimpleNamespace(
        id=SDK, login_methods=methods, emails=[method.email for method in methods], time_joined=1,
        tenant_ids=["public", "private"], phone_numbers=[],
    )
    mapping = SimpleNamespace(supertokens_user_id=INTERNAL, external_user_id=SDK)

    async def get_user(selector, context=None):
        reads.append(("user", selector))
        return user if selector in {SDK, INTERNAL, LINKED} else None

    async def get_mapping(selector, context=None, **kwargs):
        reads.append(("mapping", selector))
        return mapping

    async def get_metadata(selector, context=None):
        reads.append(("metadata", selector))
        if selector in fail:
            raise RuntimeError("Core read failed")
        return deepcopy(store.get(selector, {}))

    async def put_metadata(selector, patch, context=None):
        writes.append((selector, deepcopy(patch)))
        if selector in fail:
            raise RuntimeError("Core write failed")
        record = store.setdefault(selector, {})
        for key, value in patch.items():
            if value is None:
                record.pop(key, None)
            else:
                record[key] = deepcopy(value)
        return SimpleNamespace(metadata=deepcopy(record))

    monkeypatch.setattr(repo, "get_user", get_user)
    monkeypatch.setattr(repo, "get_primary_user_mapping", get_mapping)
    monkeypatch.setattr(repo, "get_raw_user_metadata", get_metadata)
    monkeypatch.setattr(repo.usermetadata_asyncio, "update_user_metadata", put_metadata)
    return SimpleNamespace(store=store, reads=reads, writes=writes, user=user, mapping=mapping, fail=fail)


@pytest.mark.parametrize("mode", ["canonical", "dual-write"])
def test_metadata_mode_allows_migration(monkeypatch, mode):
    import supertokens_rownd.config as config_module

    monkeypatch.setattr(config_module, "_active_config", None)
    init(metadata_mode=mode, rownd_app_id="app")
    assert get_metadata_mode() == mode


def original_profile(user_id=SDK, first_name="Original first"):
    return {
        "data": {"user_id": user_id, "email": "old@example.org", "first_name": first_name,
                 "deleted": "Original deleted", "custom": {"nested": None}},
        "state": "enabled", "auth_level": "verified", "verified_data": {},
        "groups": [{"id": "test"}], "meta": {"operational": True},
        "attributes": {"rownd:app_variants": ["blue"], "rownd:app_variants_by_tenant": {"private": ["green"]}},
    }


@pytest.mark.parametrize("layout", ["import", "reconcile", "repair", "unmapped"])
async def test_republish_projects_compatibility_and_only_writes_a_minimal_patch(core, monkeypatch, layout):
    profile = {"original_rownd_user": original_profile(), "first_name": "Live", "rownd_migration_complete": True}
    if layout == "import":
        core.store[SDK] = profile
        core.user.login_methods.pop()
    elif layout == "unmapped":
        core.user.id = INTERNAL
        monkeypatch.setattr(repo, "get_primary_user_mapping", AsyncMock(return_value=None))
        profile["original_rownd_user"] = original_profile(INTERNAL)
        core.store[INTERNAL] = profile
        core.store[LINKED] = {"linked_only": {"nested": None}}
    else:
        core.store[INTERNAL] = profile
        core.store[SDK] = {"rownd_migration_canonical_target": INTERNAL}
        if layout == "repair":
            profile[AUTHORITY] = ["deleted"]
            core.store[SDK].update(deleted="Stale alias", alias_only=True)
            core.store[LINKED] = {"linked_only": {"nested": None}}
        else:
            profile.update(rownd_email_metadata_version=1, rownd_email_recipe_user_ids={"public": INTERNAL})
            core.user.login_methods.pop()

    user_id = core.user.id
    config = settings("dual-write")
    compatibility_before = await repo.get_user_metadata(user_id)
    desired = project_presentation(core.user, compatibility_before, config, "compatibility")
    result = await republish_canonical_presentation(user_id, {}, config)
    assert result["status"] == ("UNCHANGED" if layout == "import" else "PUBLISHED")
    assert project_presentation(core.user, await repo.get_user_metadata(user_id), config, "compatibility") == desired
    assert project_presentation(core.user, core.store[user_id], config, "canonical") == desired
    if layout == "import":
        assert core.writes == []
    else:
        [(written_id, patch)] = core.writes
        assert written_id == user_id
        assert not any(key.startswith(("rownd_migration_", "rownd_pending_", MARKER)) or key == VARIANTS for key in patch)
        if layout == "repair":
            assert patch["deleted"] is None
            assert "deleted" not in core.store[SDK]
            assert "meta" not in core.store[SDK]["original_rownd_user"]
            assert core.store[SDK]["rownd_migration_canonical_target"] == INTERNAL
            assert "alias_only" not in patch  # Unchanged destination keys are omitted.
        if layout == "unmapped":
            assert patch == {"linked_only": {"nested": None}}
            assert core.store[INTERNAL]["original_rownd_user"]["meta"] == {"operational": True}
    core.writes.clear()
    assert await republish_canonical_presentation(user_id, {}, config) == {"status": "UNCHANGED"}
    assert core.writes == []


@pytest.mark.parametrize(
    "selector,key,value,reason",
    [
        (INTERNAL, "rownd_migration_owner_consolidation", {"retiredAliases": []}, "retirement-dependent"),
        (SDK, "rownd_migration_superseded", {}, "retirement-dependent"),
        (SDK, "rownd_migration_orphan_mapping_repair", "{}", "retirement-dependent"),
        (INTERNAL, "rownd_migration_owner_consolidation", {"status": "READY"}, "unsupported-checkpoint"),
        (INTERNAL, "rownd_migration_owner_recovery", {}, "unsupported-checkpoint"),
        (INTERNAL, "rownd_migration_email_retirements", {}, "unsupported-checkpoint"),
        (INTERNAL, "rownd_pending_verification", [{"id": "p"}], "pending-verification"),
        (INTERNAL, "rownd_pending_verification", None, "pending-verification"),
        (SDK, "rownd_migration_canonical_target", "foreign", "conflicting-target"),
        (SDK, VARIANTS, {"public": ["blue"]}, "reserved-metadata-collision"),
        (SDK, MARKER + "first_name", True, "reserved-metadata-collision"),
        (INTERNAL, "counter", 2 ** 53, "unsupported-json"),
        (INTERNAL, "counter", -0.0, "unsupported-json"),
        (INTERNAL, "counter", {"nested": [float("nan")]}, "unsupported-json"),
        (INTERNAL, "counter", float("inf"), "unsupported-json"),
        (INTERNAL, "counter", float("-inf"), "unsupported-json"),
        (INTERNAL, "nullable", None, "unrepresentable-top-level-null"),
        (INTERNAL, "rownd_migration_complete", False, "migration-incomplete"),
        (INTERNAL, AUTHORITY, ["email"], "invalid-authority"),
        (INTERNAL, AUTHORITY, ["custom", "custom"], "invalid-authority"),
        (INTERNAL, AUTHORITY, ["rownd_migration_unknown"], "invalid-authority"),
        (INTERNAL, "original_rownd_user", {"data": {}}, "invalid-original"),
        (INTERNAL, "original_rownd_user", {"data": {"user_id": SDK}, "groups": [1]}, "invalid-original"),
        (INTERNAL, "rownd_email_recipe_user_ids", {"public": "missing"}, "invalid-email-pointers"),
        (INTERNAL, "rownd_email_metadata_version", True, "unsupported-email-version"),
        (SDK, "original_rownd_user", original_profile("another-rownd-user"), "existing-original-operational-conflict"),
        (LINKED, "original_rownd_user", original_profile(SDK, "Other"), "ambiguous-original"),
        (LINKED, AUTHORITY, ["custom"], "conflicting-authority"),
    ],
)
async def test_republish_refuses_unsafe_records(core, selector, key, value, reason):
    core.store[INTERNAL] = {"original_rownd_user": original_profile(), "rownd_migration_complete": True}
    core.store.setdefault(selector, {})[key] = value
    result = await republish_canonical_presentation(SDK, {}, settings("dual-write"))
    assert result == {"status": "SKIPPED", "reason": reason}
    assert core.writes == []


@pytest.mark.parametrize("key", ["__proto__", "constructor", "prototype"])
@pytest.mark.parametrize("nested", [False, True])
async def test_republish_refuses_keys_node_cannot_publish(core, key, nested):
    profile: JsonDict = {"original_rownd_user": original_profile()}
    if nested:
        profile["custom"] = [{"nested": {key: "unsafe"}}]
    else:
        profile[key] = "unsafe"
    core.store[INTERNAL] = profile
    result = await republish_canonical_presentation(SDK, {}, settings("dual-write"))
    assert result == {"status": "SKIPPED", "reason": "unsupported-json-key"}
    assert core.writes == []


async def test_republish_reports_invalid_email_pointers_before_ambiguous_original(core):
    core.store[INTERNAL] = {"original_rownd_user": original_profile()}
    core.store[LINKED] = {
        "original_rownd_user": original_profile(SDK, "Other"),
        "rownd_email_recipe_user_ids": {"public": "missing"},
    }
    result = await republish_canonical_presentation(SDK, {}, settings("dual-write"))
    assert result == {"status": "SKIPPED", "reason": "invalid-email-pointers"}
    assert core.writes == []


async def test_republish_refuses_a_reserved_key_added_during_projection(core, monkeypatch):
    core.store[INTERNAL] = {"original_rownd_user": original_profile()}
    project = compatibility.get_canonical_presentation_metadata

    def reserved_projection(metadata):
        return {**project(metadata), VARIANTS: {}}

    monkeypatch.setattr(compatibility, "get_canonical_presentation_metadata", reserved_projection)
    result = await republish_canonical_presentation(SDK, {}, settings("dual-write"))
    assert result == {"status": "SKIPPED", "reason": "reserved-metadata-collision"}
    assert core.writes == []


@pytest.mark.parametrize(
    "metadata",
    [
        {"rownd_email_recipe_user_ids": None},
        {"rownd_email_recipe_user_ids": []},
        {"rownd_email_recipe_user_ids": {"public": None}},
        {"rownd_email_recipe_user_ids": {"public": ""}},
        {"rownd_email_recipe_user_ids": {"public": 1}},
        {"rownd_email_recipe_user_ids": {"public": "missing"}},
        {"rownd_email_recipe_user_id": None},
        {"rownd_email_recipe_user_id": ""},
        {"rownd_email_recipe_user_id": 1},
        {"rownd_email_recipe_user_id": "missing"},
    ],
)
def test_canonical_email_resolver_refuses_malformed_or_unknown_pointers(core, metadata):
    assert compatibility.resolve_canonical_email_for_tenant(core.user, metadata, "public") == {
        "status": "INVALID_CANONICAL",
    }


def test_canonical_email_resolver_prefers_scope_and_infers_for_legacy_cross_tenant_pointer(core):
    core.user.login_methods[0].tenant_ids = ["private"]
    assert compatibility.resolve_canonical_email_for_tenant(
        core.user, {"rownd_email_recipe_user_ids": {"public": INTERNAL}}, "public",
    ) == {"status": "INVALID_CANONICAL"}
    assert compatibility.resolve_canonical_email_for_tenant(
        core.user, {"rownd_email_recipe_user_id": INTERNAL}, "public",
    ) == {"status": "SELECTED", "source": "INFERRED", "email": "new@example.org", "recipe_user_ids": [LINKED]}
    assert compatibility.resolve_canonical_email_for_tenant(
        core.user, {"rownd_email_recipe_user_ids": {"public": LINKED}, "rownd_email_recipe_user_id": INTERNAL}, "public",
    ) == {"status": "SELECTED", "source": "EXPLICIT", "email": "new@example.org", "recipe_user_ids": [LINKED]}
    assert compatibility.resolve_canonical_email_for_tenant(core.user, {}, "outside") == {"status": "NO_EMAIL"}


async def test_republish_refuses_ambiguous_email_and_missing_owner(core):
    profile = original_profile()
    del profile["data"]["email"]
    core.store[INTERNAL] = {"original_rownd_user": profile}
    config = settings("dual-write")
    assert await republish_canonical_presentation(SDK, {}, config) == {"status": "SKIPPED", "reason": "ambiguous-email"}
    assert await republish_canonical_presentation("unknown", {}, config) == {"status": "SKIPPED", "reason": "owner-not-found"}
    assert core.writes == []


def test_republish_projects_modes_without_global_config(core):
    config = settings("dual-write")
    metadata = {"original_rownd_user": original_profile(), MARKER + "first_name": True}
    canonical = project_presentation(core.user, metadata, config, "canonical")
    compat = project_presentation(core.user, metadata, config, "compatibility")
    assert config.metadata_mode == "dual-write"
    assert "first_name" not in canonical["profiles"]["public"]["data"]
    assert "first_name" not in canonical["configured_claims"]
    assert compat["profiles"]["public"]["data"]["first_name"] == "Original first"
    assert compat["configured_claims"]["first_name"] == "Original first"


async def test_republish_after_migration_does_not_read_in_compatibility_mode(core):
    assert await republish_after_migration(SDK, {}, settings("compatibility")) is None
    assert core.reads == []


@pytest.mark.parametrize("failure", ["read", "write", "refusal"])
async def test_republish_after_migration_logs_safely_and_can_retry(core, caplog, failure, monkeypatch):
    core.store[INTERNAL] = {"original_rownd_user": original_profile()}
    config = settings("dual-write")
    if failure == "refusal":
        core.store[SDK] = {"rownd_migration_superseded": {}}
        assert await republish_after_migration(SDK, {}, config) == {"status": "SKIPPED", "reason": "retirement-dependent"}
        assert "retirement-dependent" in caplog.text
        core.store[SDK].clear()
    else:
        with monkeypatch.context() as mocks:
            target, name = (repo, "get_raw_user_metadata") if failure == "read" else (
                repo.usermetadata_asyncio, "update_user_metadata",
            )
            mocks.setattr(target, name, AsyncMock(side_effect=RuntimeError(f"Sensitive {SDK}")))
            assert await republish_after_migration(SDK, {}, config) == {"status": "FAILED"}
        assert "failed (RuntimeError)" in caplog.text
    assert SDK not in caplog.text
    assert core.writes == []
    assert (await republish_after_migration(SDK, {}, config)) == {
        "status": "PUBLISHED", "keys": ["original_rownd_user"],
    }


@pytest.mark.parametrize("mode", ["unknown", "", None, 1, []])
def test_invalid_metadata_modes_are_rejected(mode):
    with pytest.raises(ValueError, match="metadata_mode"):
        init(metadata_mode=mode, disable_rownd_user_migration=True)


async def test_metadata_mode_is_startup_only(monkeypatch):
    import supertokens_rownd.config as config_module

    monkeypatch.setattr(config_module, "_active_config", None)
    config = settings("canonical", resolve_config=AsyncMock(return_value={"metadata_mode": "dual-write"}))
    with pytest.warns(UserWarning, match="migration is disabled"):
        init(config)
    config.metadata_mode = "compatibility"
    assert get_metadata_mode() == "canonical"
    with pytest.raises(RowndPluginError, match="Invalid Rownd dynamic configuration"):
        await resolve_plugin_config_snapshot(config, "public", None, {})


@pytest.mark.parametrize("mode", ["canonical", "dual-write", "compatibility"])
@pytest.mark.parametrize("disabled", [False, True])
async def test_automatic_linking_defers_to_app_unless_explicitly_disabled(mode, disabled):
    from supertokens_python.recipe.accountlinking.types import ShouldNotAutomaticallyLink

    app_decision = object()
    original = AsyncMock(return_value=app_decision)
    config = cast(Any, SimpleNamespace(should_do_automatic_account_linking=original))
    override = _accountlinking_config_override(settings(mode))(config)
    account_info = cast(Any, SimpleNamespace(email=None, third_party=None))
    should_link = override.should_do_automatic_account_linking
    assert should_link is not None
    context = {"rowndDisableAutomaticAccountLinking": True} if disabled else {}
    result = await should_link(account_info, None, None, "public", context)
    if disabled:
        assert isinstance(result, ShouldNotAutomaticallyLink)
        original.assert_not_awaited()
    else:
        assert result is app_decision
        original.assert_awaited_once_with(account_info, None, None, "public", context)


@pytest.mark.parametrize("canonical", [False, True])
async def test_canonical_reuses_thirdparty_union_query_without_including_non_email_matches(monkeypatch, canonical):
    email = "owner@example.org"
    info = cast(Any, SimpleNamespace(
        email=email, third_party=ThirdPartyInfo("google", "subject"),
    ))
    match = SimpleNamespace(login_methods=[SimpleNamespace(email="OWNER@example.org", tenant_ids=["public"])])
    different_email = SimpleNamespace(login_methods=[SimpleNamespace(email="other@example.org", tenant_ids=["public"])])
    wrong_tenant = SimpleNamespace(login_methods=[SimpleNamespace(email=email, tenant_ids=["private"])])
    lookup = AsyncMock(return_value=[match, different_email, wrong_tenant] if canonical else [match])
    monkeypatch.setattr(compatibility, "list_users_by_account_info", lookup)
    context = {"cache": {}}
    assert await compatibility.list_email_account_link_candidates(
        info, "public", context, canonical=canonical,
    ) == [match]
    assert lookup.await_args is not None
    tenant, selector, union, passed_context = lookup.await_args.args
    assert tenant == "public" and union is True and passed_context is context
    assert selector.email == email
    assert selector.third_party is (info.third_party if canonical else None)
    assert selector.phone_number is None


async def test_canonical_republish_preserves_authority_and_unions_variants(core):
    core.store[INTERNAL] = {
        "original_rownd_user": original_profile(),
        "first_name": "Live", MARKER + "first_name": True, VARIANTS: {"public": ["blue"]},
        "rownd_email_recipe_user_id": INTERNAL,
    }
    core.store[SDK] = {VARIANTS: {"public": ["green", "blue"], "private": []}}
    result = await republish_after_migration(SDK, {}, settings("canonical"))
    assert result is not None and result["status"] == "PUBLISHED"
    assert core.store[SDK]["first_name"] == "Live"
    assert core.store[SDK][MARKER + "first_name"] is True
    assert core.store[SDK][VARIANTS] == {"public": ["blue", "green"], "private": []}


class CanonicalAuthorityOnMappedRecord(AssertionError):
    pass


@pytest.mark.xfail(
    strict=True, raises=CanonicalAuthorityOnMappedRecord,
    reason="Python and Node republish do not preserve SDK-only authority on mapped owners",
)
async def test_canonical_republish_preserves_mapped_sdk_authoritative_edit(core):
    core.store[INTERNAL] = {
        "original_rownd_user": original_profile(),
        "first_name": "Legacy", "rownd_email_recipe_user_id": INTERNAL,
    }
    core.store[SDK] = {"first_name": "Canonical edit", MARKER + "first_name": True}
    result = await republish_canonical_presentation(SDK, {}, settings("canonical"))
    if result == {"status": "SKIPPED", "reason": "conflicting-authority"}:
        raise CanonicalAuthorityOnMappedRecord(result)
    assert result["status"] == "PUBLISHED", result
    assert core.store[SDK]["first_name"] == "Canonical edit"
    assert core.store[SDK][MARKER + "first_name"] is True


@pytest.mark.parametrize(("key", "value", "reason"), [
    (VARIANTS, {"public": "blue"}, "reserved-metadata-collision"),
    (VARIANTS, {"public": [""]}, "reserved-metadata-collision"),
    (MARKER + "email", True, "invalid-authority"),
    (MARKER + "first_name", False, "invalid-authority"),
    (MARKER, True, "invalid-authority"),
    ("rownd_migration_complete", False, "migration-incomplete"),
])
async def test_canonical_republish_fails_closed_on_unsafe_owner(core, key, value, reason, caplog):
    core.store[INTERNAL] = {"original_rownd_user": original_profile(), key: value}
    with pytest.raises(CanonicalRepublishRefusal, match=reason):
        await republish_after_migration(SDK, {}, settings("canonical"))
    assert not core.writes
    assert f"canonical_republish_skipped:{reason}" in caplog.text


async def test_canonical_republish_rethrows_write_failure(core, monkeypatch, caplog):
    core.store[INTERNAL] = {
        "original_rownd_user": original_profile(), "rownd_email_recipe_user_id": INTERNAL,
    }
    # Fail the write only, after reading the destination successfully.
    core.store[SDK] = {}
    put = repo.usermetadata_asyncio.update_user_metadata

    async def failing_put(selector, patch, context=None):
        core.fail.add(selector)
        return await put(selector, patch, context)

    monkeypatch.setattr(repo.usermetadata_asyncio, "update_user_metadata", failing_put)
    with pytest.raises(RuntimeError, match="Core write failed"):
        await republish_after_migration(SDK, {}, settings("canonical"))
    assert "canonical_republish_failed (RuntimeError)" in caplog.text
    assert "Core write failed" not in caplog.text


async def test_canonical_donor_merge_only_adds_missing_presentation_fields(core):
    core.store[SDK] = {
        "first_name": "Primary", MARKER + "first_name": True, MARKER + "deleted": True,
        VARIANTS: {"public": ["blue"]}, "custom": {"keep": True},
    }
    assert await merge_donor_metadata_into_canonical_owner(
        SDK, {"rownd_pending_verification": []}, {},
    ) == {"status": "UNCHANGED"}
    assert core.reads == core.writes == []
    assert await merge_donor_metadata_into_canonical_owner(SDK, {
        "first_name": "Donor", "deleted": "Do not restore", "last_name": "DonorLast",
        "custom": {"keep": False, "added": "from-donor"}, "missing_null": None,
        MARKER + "last_name": True, VARIANTS: {"public": ["blue", "green"]},
        "rownd_migration_complete": True,
        "original_rownd_user": original_profile(LINKED),
    }, {}) == {"status": "PUBLISHED", "keys": ["custom", "last_name", "original_rownd_user", VARIANTS]}
    assert core.reads == [("metadata", SDK)]
    assert core.store[SDK] == {
        "first_name": "Primary", MARKER + "first_name": True, MARKER + "deleted": True,
        "last_name": "DonorLast", VARIANTS: {"public": ["blue", "green"]},
        "custom": {"keep": True, "added": "from-donor"},
        "original_rownd_user": compatibility.canonical_original_rownd_user(original_profile(LINKED)),
    }


async def test_canonical_donor_original_must_not_fill_a_selected_owner_with_another_rownd_profile(core):
    original = {"data": {"user_id": SDK, "first_name": "Primary"}}
    core.store[SDK] = {"original_rownd_user": original}
    assert await merge_donor_metadata_into_canonical_owner(
        SDK, {"original_rownd_user": original_profile(LINKED)}, {},
    ) == {"status": "UNCHANGED"}
    assert not core.writes
    assert await merge_donor_metadata_into_canonical_owner(
        SDK, {"original_rownd_user": original_profile(SDK)}, {},
    ) == {"status": "PUBLISHED", "keys": ["original_rownd_user"]}
    assert core.store[SDK]["original_rownd_user"]["data"]["first_name"] == "Primary"
    assert "meta" not in core.store[SDK]["original_rownd_user"]


async def test_canonical_reads_literal_sdk_metadata_without_fallback(core):
    config = settings("canonical")
    core.store[INTERNAL] = {"first_name": "Legacy primary"}
    core.store[LINKED] = {"first_name": "Legacy linked"}
    core.store["retired"] = {"rownd_migration_target": SDK}
    profile = await repo.get_rownd_compat_user(INTERNAL, config)
    assert cast(JsonDict, profile["data"])["first_name"] == ""
    assert core.reads == [("user", INTERNAL), ("metadata", SDK)]
    core.reads.clear()
    with pytest.raises(RowndPluginError, match="User not found"):
        await repo.get_rownd_compat_user("retired", config)
    assert core.reads == [("user", "retired")]
    core.fail.add(SDK)
    with pytest.raises(RuntimeError, match="Core read failed"):
        await repo.get_rownd_compat_user(INTERNAL, config)
    assert not any(kind == "mapping" for kind, _ in core.reads)


async def test_canonical_markers_replace_values_and_preserve_concurrent_authority(core):
    config = settings("canonical")
    original = {"data": {"user_id": SDK, "first_name": "Old", "last_name": "Old", "custom": {"old": 1}}}
    core.store[SDK] = {"original_rownd_user": original, AUTHORITY: ["deleted"]}
    updates = [
        {"first_name": None, "custom": {"new": None}},
        {"last_name": "New"},
    ]
    await asyncio.gather(*(repo.update_user_data(config, INTERNAL, patch) for patch in updates))
    assert core.writes == [
        (SDK, {**patch, **{MARKER + name: True for name in patch}}) for patch in updates
    ]
    assert core.store[SDK]["original_rownd_user"] == original
    assert core.store[SDK][AUTHORITY] == ["deleted"]
    profile = await repo.get_rownd_compat_user(SDK, config)
    data = cast(JsonDict, profile["data"])
    assert "first_name" not in data and "deleted" not in data
    assert data["custom"] == {"new": None} and data["last_name"] == "New"
    assert not any(key.startswith(MARKER) for key in cast(JsonDict, profile["meta"]))
    claims = await repo.build_rownd_session_claims(config, SDK, {}, None)
    assert "first_name" not in claims
    assert claims["custom"] == {"new": None}
    with bind_request_config(config):
        userinfo = await repo.build_rownd_oauth_user_info(core.user, {}, ["profile"], None, "public")
    assert "given_name" not in userinfo and userinfo["family_name"] == "New"


async def test_compatibility_exposes_canonical_prefix_without_applying_authority(core):
    core.store[INTERNAL] = {
        "original_rownd_user": {"data": {"user_id": SDK, "first_name": "Original"}},
        MARKER + "first_name": True, VARIANTS: {"public": ["blue"]},
    }
    for mode in ("compatibility", "dual-write"):
        profile = await repo.get_rownd_compat_user(SDK, settings(mode))
        assert cast(JsonDict, profile["data"])["first_name"] == "Original"
        meta = cast(JsonDict, profile["meta"])
        assert meta[MARKER + "first_name"] is True
        assert meta[VARIANTS] == {"public": ["blue"]}


def test_canonical_publication_preserves_primary_not_alias_authority():
    primary: JsonDict = {MARKER + "first_name": True}
    alias = {MARKER + "last_name": True, VARIANTS: {"public": []}, "first_name": "Stale"}
    with bind_request_config(settings("canonical")):
        combined = repo.combine_linked_metadata(INTERNAL, primary, [(LINKED, alias)])
    metadata = cast(JsonDict, combined["combined_metadata"])
    assert compatibility.get_canonical_presentation_metadata(metadata) == primary


def test_legacy_authority_lookup_can_use_a_non_own_value():
    class InheritedMetadata(dict[str, JsonValue]):
        def __missing__(self, key: str) -> JsonValue:
            if key == "first_name":
                return "Inherited"
            raise KeyError(key)

    metadata = InheritedMetadata({
        AUTHORITY: "first_name",
        "original_rownd_user": {"data": {"user_id": SDK, "first_name": "Original", "last_name": "Family"}},
    })
    assert compatibility.get_rownd_profile_data(metadata) == {
        "user_id": SDK, "first_name": "Inherited", "last_name": "Family",
    }
    assert compatibility.get_rownd_profile_data(metadata, canonical=True) == {
        "user_id": SDK, "last_name": "Family",
    }


async def test_canonical_variant_overlay_and_verified_email_write_separate_keys(core):
    config = settings("canonical")
    original = {
        "data": {"user_id": SDK, "email": "old@example.org"},
        "verified_data": {"email": "old@example.org"},
        "attributes": {"rownd:app_variants": ["blue"]},
    }
    core.store[SDK] = {"original_rownd_user": original, VARIANTS: {"private": []}}
    await repo.record_rownd_app_variant_for_user(config, SDK, "green", user_snapshot=core.user, tenant_id="private")
    assert core.reads == [("metadata", SDK)]
    assert core.writes == [(SDK, {VARIANTS: {"private": ["green"]}})]
    await repo.publish_verified_email_presentation_metadata(SDK, "new@example.org", LINKED, "private", {})
    assert core.store[SDK][VARIANTS] == {"private": ["green"]}
    assert core.writes[-1] == (SDK, {
        "original_rownd_user": {
            **original,
            "data": {"user_id": SDK, "email": "new@example.org"},
            "verified_data": {"email": "new@example.org"},
        },
        "rownd_email_recipe_user_id": LINKED,
        "rownd_email_recipe_user_ids": {"private": LINKED},
        "rownd_email_metadata_version": 1,
    })
    for tenant, variant in (("public", "blue"), ("private", "green")):
        profile = await repo.get_rownd_compat_user(SDK, config, tenant)
        assert profile["attributes"] == {"rownd:app_variants": [variant]}
    core.user.login_methods[-1].verified = False
    with pytest.raises(RowndEmailChangeError):
        await repo.publish_verified_email_presentation_metadata(SDK, "new@example.org", LINKED, "private", {})
    assert len(core.writes) == 2


async def test_validated_membership_does_not_restore_a_concurrently_removed_variant(core):
    validated: JsonDict = {VARIANTS: {"public": ["blue"]}}
    core.store[SDK] = {VARIANTS: {"public": []}}
    await repo.record_rownd_app_variant_for_user(
        settings("canonical"), SDK, "blue", user_snapshot=core.user, validated_sdk_metadata=validated,
    )
    assert not core.reads and not core.writes
    assert core.store[SDK][VARIANTS] == {"public": []}


async def test_validated_variant_never_replaces_a_concurrent_tenant_overlay(core):
    config = settings("canonical")
    validated: JsonDict = {VARIANTS: {"public": ["blue"]}}
    core.store[SDK] = {VARIANTS: {"public": ["blue"], "other": ["green"]}}
    await repo.record_rownd_app_variant_for_user(
        config, SDK, "green", user_snapshot=core.user, validated_sdk_metadata=validated,
    )
    assert core.store[SDK][VARIANTS] == {"public": ["blue", "green"], "other": ["green"]}


async def test_canonical_variant_scopes_do_not_inherit_public_membership_with_dynamic_config(core):
    config = settings("canonical", resolve_config=AsyncMock())
    core.store[SDK] = {
        "original_rownd_user": {"attributes": {
            "rownd:app_variants": ["blue", "unknown"],
            "rownd:app_variants_by_tenant": {"private": ["blue"]},
        }},
        VARIANTS: {"private": []},
    }
    for tenant, expected in (("public", ["blue"]), ("private", []), ("other", [])):
        profile = await repo.get_rownd_compat_user(SDK, config, tenant)
        assert profile["attributes"] == {"rownd:app_variants": expected}
    await repo.record_rownd_app_variant_for_user(config, SDK, "green", tenant_id="other")
    assert core.writes == [(SDK, {VARIANTS: {"private": [], "other": ["green"]}})]


async def test_canonical_variant_rejects_missing_owner_without_writing(core):
    with pytest.raises(RowndPluginError, match="User not found"):
        await repo.record_rownd_app_variant_for_user(settings("canonical"), "missing", "blue")
    assert core.reads == [("user", "missing")]
    assert core.writes == []


@pytest.mark.parametrize("read_fails", [False, True])
async def test_canonical_pending_email_refreshes_without_undoing_delivery(core, monkeypatch, read_fails):
    core.user.login_methods.pop()
    session = cast(Any, SimpleNamespace(
        get_user_id=lambda _: SDK, get_tenant_id=lambda _: "public", get_handle=lambda _: "session",
        get_recipe_user_id=lambda _: RecipeUserId(INTERNAL),
    ))
    monkeypatch.setattr(repo, "assert_email_available_for_user", AsyncMock())
    verification = repo.emailverification_asyncio
    monkeypatch.setattr(verification, "revoke_email_verification_tokens", AsyncMock())
    monkeypatch.setattr(verification, "unverify_email", AsyncMock())

    async def deliver(*args):
        if read_fails:
            core.fail.add(SDK)
        else:
            core.store.setdefault(SDK, {})["first_name"] = "Edited during delivery"
        return SimpleNamespace(status="OK")

    monkeypatch.setattr(verification, "send_email_verification_email", deliver)
    config = settings("canonical")
    with bind_request_config(config):
        if read_fails:
            with pytest.raises(RuntimeError, match="Core read failed"):
                await repo.start_pending_email_verification(config, session, "new@example.org", {})
        else:
            profile = await repo.start_pending_email_verification(config, session, "new@example.org", {})
            assert cast(JsonDict, profile["data"])["first_name"] == "Edited during delivery"
    assert len(core.writes) == 1
    pending = cast(list[JsonDict], core.store[INTERNAL]["rownd_pending_verification"])
    assert pending[0]["value"] == "new@example.org"


async def test_canonical_same_email_publication_failure_keeps_pending_state(core, monkeypatch):
    core.user.login_methods.pop()
    session = cast(Any, SimpleNamespace(
        get_user_id=lambda _: SDK, get_tenant_id=lambda _: "public",
        get_recipe_user_id=lambda _: RecipeUserId(INTERNAL),
    ))
    pending = [{
        "id": "p", "field": "email", "value": "pending@example.org",
        "tenantId": "public", "status": "PENDING", "created_at": "2026-01-01T00:00:00Z",
    }]
    core.store[INTERNAL] = {"rownd_pending_verification": pending}
    revoke = AsyncMock()
    monkeypatch.setattr(repo, "revoke_pending_email_verification_tokens", revoke)
    original_write = repo.usermetadata_asyncio.update_user_metadata
    with monkeypatch.context() as fault:
        fault.setattr(
            repo.usermetadata_asyncio, "update_user_metadata",
            AsyncMock(side_effect=RuntimeError("publication failed")),
        )
        with pytest.raises(RuntimeError, match="publication failed"):
            await repo.start_pending_email_verification(settings("canonical"), session, "old@example.org", {})
    assert core.store[INTERNAL]["rownd_pending_verification"] == pending
    revoke.assert_awaited_once()
    assert repo.usermetadata_asyncio.update_user_metadata is original_write
    await repo.start_pending_email_verification(settings("canonical"), session, "old@example.org", {})
    assert core.store[INTERNAL]["rownd_pending_verification"] == []
    assert core.store[SDK]["rownd_email_recipe_user_ids"] == {"public": INTERNAL}


async def test_dual_write_profile_matches_published_canonical_and_propagates_mirror_failure(core):
    core.store[INTERNAL] = {
        "first_name": "Edited",
        "original_rownd_user": {
            "data": {"user_id": SDK, "first_name": "Original"},
            "state": "enabled", "meta": {"private": "do not publish"},
        },
        AUTHORITY: ["first_name"],
        "rownd_pending_verification": [],
        "rownd_migration_placeholder_provenance_override": True,
    }
    core.store[SDK] = compatibility.get_canonical_presentation_metadata(
        await repo.get_user_metadata(SDK)
    )
    assert core.store[SDK] == {
        "first_name": "Edited", AUTHORITY: ["first_name"],
        "original_rownd_user": {"data": {"user_id": SDK, "first_name": "Original"}, "state": "enabled"},
    }
    config = settings("dual-write")
    core.fail.add(SDK)
    with pytest.raises(RuntimeError, match="Core write failed"):
        await repo.update_user_data(config, SDK, {"first_name": None, "custom": {"flag": True}})
    assert "first_name" not in core.store[INTERNAL]
    assert core.store[SDK]["first_name"] == "Edited"
    core.fail.clear()
    dual = await repo.update_user_data(config, SDK, {"first_name": None, "custom": {"flag": True}})
    canonical = await repo.get_rownd_compat_user(SDK, settings("canonical"))
    assert dual == canonical
    assert core.writes[-1] == (SDK, {
        "first_name": None, "custom": {"flag": True}, AUTHORITY: ["first_name", "custom"],
    })
    await repo.update_user_data(config, SDK, {"last_name": "Added"})
    assert compatibility.build_standard_oauth_claims(
        core.user, ["profile"], core.store[SDK], "public", canonical=True,
    ) == compatibility.build_standard_oauth_claims(
        core.user, ["profile"], await repo.get_user_metadata(SDK), "public",
    ) == {}


async def test_dual_write_does_not_mirror_canonical_only_repository_keys(core):
    with bind_request_config(settings("dual-write")):
        await repo.update_primary_user_metadata(SDK, {
            VARIANTS: {"public": ["blue"]}, MARKER + "first_name": True, "first_name": "Edited",
        }, profile_update=True)
    assert core.store[INTERNAL][VARIANTS] == {"public": ["blue"]}
    assert core.store[INTERNAL][MARKER + "first_name"] is True
    assert core.writes[-1] == (SDK, {
        "first_name": "Edited", AUTHORITY: [VARIANTS, MARKER + "first_name", "first_name"],
    })


@pytest.mark.parametrize(("mode", "mapped"), [("compatibility", True), ("dual-write", False)])
async def test_primary_profile_write_without_mirror_needs_no_extra_calls(core, monkeypatch, mode, mapped):
    if not mapped:
        core.user.id = INTERNAL
        monkeypatch.setattr(repo, "get_primary_user_mapping", AsyncMock(return_value=None))
    with bind_request_config(settings(mode)):
        await repo.update_primary_user_metadata(SDK, {"first_name": "Edited"}, profile_update=True)
    assert core.reads == [
        ("user", SDK), *([("mapping", SDK)] if mapped else []), ("metadata", INTERNAL),
    ]
    assert core.writes == [(INTERNAL, {"first_name": "Edited", AUTHORITY: ["first_name"]})]


async def test_dual_write_keeps_selected_alias_original_over_superseded_primary(core):
    losing: JsonDict = {"data": {"user_id": "superseded", "first_name": "Stale"}}
    selected = {"data": {"user_id": SDK, "first_name": "Selected"}}
    core.store[INTERNAL] = {"original_rownd_user": losing}
    core.store[SDK] = {"original_rownd_user": selected}
    with bind_request_config(settings("dual-write")):
        await repo.update_primary_user_metadata(SDK, {
            "original_rownd_user": losing, "rownd_pending_verification": [],
        })
    assert core.writes[-1] == (SDK, {"rownd_email_metadata_version": 1})
    assert core.store[SDK]["original_rownd_user"] == selected


async def test_dual_write_existing_variant_on_sdk_record_repairs_only_authority(core):
    core.store[INTERNAL] = {AUTHORITY: ["last_name", "first_name"]}
    core.store[SDK] = {
        AUTHORITY: ["first_name"],
        "original_rownd_user": {"data": {"user_id": SDK}, "attributes": {"rownd:app_variants": ["blue"]}},
    }
    await repo.record_rownd_app_variant_for_user(
        settings("dual-write"), SDK, "blue", user_snapshot=core.user,
    )
    assert core.writes == [(SDK, {AUTHORITY: ["last_name", "first_name"]})]


async def test_dual_write_email_selectors_compare_json_types_and_omit_operational_state(core):
    core.store[INTERNAL] = {AUTHORITY: ["first_name"], "legacy": "unchanged"}
    core.store[SDK] = {
        "rownd_email_metadata_version": True,
        AUTHORITY: ["first_name"],
        "legacy": "sdk value",
    }
    with bind_request_config(settings("dual-write")):
        await repo.update_primary_user_metadata(SDK, {
            "rownd_pending_verification": [],
            "rownd_email_recipe_user_ids": {"public": LINKED},
            "legacy": "unchanged",
        })
    assert core.writes[-1] == (SDK, {
        "rownd_email_metadata_version": 1, "rownd_email_recipe_user_ids": {"public": LINKED},
    })
    assert core.store[SDK]["rownd_email_metadata_version"] is not True
    assert "rownd_pending_verification" not in core.store[SDK]
    assert core.store[SDK]["legacy"] == "sdk value"


async def test_dual_write_variant_replays_stale_mirror_but_not_equal_keys(core):
    core.store[INTERNAL] = {
        "original_rownd_user": {
            "data": {"user_id": SDK, "custom": {"enabled": True}},
            "attributes": {"rownd:app_variants": ["blue"]},
            "meta": {"secret": 1},
        },
        AUTHORITY: ["first_name"],
    }
    core.store[SDK] = {
        "original_rownd_user": {
            "data": {"user_id": SDK, "custom": {"enabled": 1}},
            "attributes": {"rownd:app_variants": ["blue"]},
        }
    }
    config = settings("dual-write")
    await repo.record_rownd_app_variant_for_user(config, SDK, "blue", user_snapshot=core.user)
    assert core.writes == [(SDK, {
        AUTHORITY: ["first_name"],
        "original_rownd_user": {
            "data": {"user_id": SDK, "custom": {"enabled": True}},
            "attributes": {"rownd:app_variants": ["blue"]},
        },
    })]
    await repo.record_rownd_app_variant_for_user(config, SDK, "blue", user_snapshot=core.user)
    assert len(core.writes) == 1


async def test_dual_write_linked_variant_mirror_does_not_read_sdk_record_twice(core, monkeypatch):
    core.user.id = INTERNAL
    no_mapping = AsyncMock(return_value=None)
    monkeypatch.setattr(repo, "get_primary_user_mapping", no_mapping)
    core.store[LINKED] = {
        "original_rownd_user": {
            "data": {"user_id": SDK}, "attributes": {"rownd:app_variants": ["blue"]},
        },
    }
    await repo.record_rownd_app_variant_for_user(
        settings("dual-write"), INTERNAL, "green", user_snapshot=core.user, tenant_id="private",
    )
    expected = {"original_rownd_user": {
        "data": {"user_id": SDK}, "verified_data": {},
        "attributes": {
            "rownd:app_variants": ["blue"],
            "rownd:app_variants_by_tenant": {"private": ["blue", "green"]},
        },
    }}
    assert core.writes == [(LINKED, expected), (INTERNAL, expected)]
    assert core.reads.count(("metadata", INTERNAL)) == 1
    assert not any(kind == "user" for kind, _ in core.reads)


async def test_dual_write_existing_variant_mirror_failure_does_not_fail_sign_in(core, monkeypatch):
    core.user.id = INTERNAL
    monkeypatch.setattr(repo, "get_primary_user_mapping", AsyncMock(return_value=None))
    update = AsyncMock(side_effect=RuntimeError("mirror failed"))
    monkeypatch.setattr(repo.usermetadata_asyncio, "update_user_metadata", update)
    core.store[LINKED] = {
        "original_rownd_user": {"data": {"user_id": SDK}, "attributes": {"rownd:app_variants": ["blue"]}},
    }
    await repo.record_rownd_app_variant_for_user(settings("dual-write"), INTERNAL, "blue", user_snapshot=core.user)
    assert update.await_args is not None
    assert update.await_args.args[0] == INTERNAL


# Pre-2.0 Hub clients echoed derived meta, so activity keys became authority on the
# primary while `/user/meta` drops them from writes. This is the state earlier mirrors
# left behind: the SDK record claims authority over values it lacks.
async def install_stale_authority(core):
    core.store[INTERNAL] = {
        "original_rownd_user": original_profile(), "rownd_migration_complete": True,
        "first_name": "Live first", "last_active": "2026-01-02T00:00:00.000Z", "created": "2025-01-01T00:00:00.000Z",
        AUTHORITY: ["deleted", "last_active", "created", "custom"],
    }
    core.store[SDK] = compatibility.get_canonical_presentation_metadata(await repo.get_user_metadata(SDK))
    core.store[SDK].pop("last_active")
    core.store[SDK].update(created="stale", deleted="Stale")
    assert await presentations(core, "canonical") != await presentations(core, "compatibility")
    core.reads.clear()
    core.writes.clear()


async def presentations(core, mode):
    metadata = core.store[SDK] if mode == "canonical" else await repo.get_user_metadata(SDK)
    return project_presentation(core.user, metadata, settings("dual-write"), mode)


async def assert_authoritative_values_mirrored(core):
    primary, sdk = core.store[INTERNAL], core.store[SDK]
    assert sdk[AUTHORITY] == primary[AUTHORITY]
    for key in primary[AUTHORITY]:
        assert (key in sdk) == (key in primary)
        assert sdk.get(key) == primary.get(key)
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


async def test_dual_write_mirrors_authoritative_values_a_meta_write_drops(core):
    await install_stale_authority(core)
    with bind_request_config(settings("dual-write")):
        await repo.update_user_metadata(SDK, {"overlay": "edited", "last_active": "client echo", "last_sign_in": None})
    assert [selector for selector, _ in core.writes] == [INTERNAL, SDK]
    assert "last_active" not in core.writes[0][1]
    assert core.writes[1][1] == {
        "overlay": "edited", AUTHORITY: ["deleted", "last_active", "created", "custom", "overlay"],
        "last_active": "2026-01-02T00:00:00.000Z", "created": "2025-01-01T00:00:00.000Z", "deleted": None,
        # Without an SDK snapshot, absent authoritative values ride the same PUT unconditionally.
        "custom": None,
    }
    assert "deleted" not in core.store[SDK]
    await assert_authoritative_values_mirrored(core)
    # Without the value mirror, republish refused the owner as conflicting authority.
    core.writes.clear()
    assert await republish_canonical_presentation(SDK, {}, settings("dual-write")) == {"status": "UNCHANGED"}
    assert core.writes == []


async def test_dual_write_non_profile_write_repairs_stale_authoritative_values_with_one_primary_reread(core):
    await install_stale_authority(core)
    config = settings("dual-write")
    await repo.record_rownd_app_variant_for_user(config, SDK, "blue", user_snapshot=core.user)
    # The inspection's SDK snapshot feeds the comparison; only a mirror PUT is followed by a primary re-read.
    reads = [("mapping", SDK), ("metadata", INTERNAL), ("metadata", LINKED), ("metadata", SDK), ("metadata", INTERNAL)]
    assert core.reads == [*reads, ("metadata", INTERNAL)]
    assert core.writes == [(SDK, {
        "last_active": "2026-01-02T00:00:00.000Z", "created": "2025-01-01T00:00:00.000Z", "deleted": None,
    })]
    await assert_authoritative_values_mirrored(core)

    core.reads.clear()
    core.writes.clear()
    await repo.record_rownd_app_variant_for_user(config, SDK, "blue", user_snapshot=core.user)
    assert core.reads == reads
    assert core.writes == []


async def test_dual_write_deletes_authoritative_key_absent_on_primary(core):
    core.store[INTERNAL] = {"original_rownd_user": original_profile(), AUTHORITY: ["deleted", "first_name"]}
    core.store[SDK] = compatibility.get_canonical_presentation_metadata(await repo.get_user_metadata(SDK))
    core.store[SDK]["first_name"] = "Stale"
    await repo.record_rownd_app_variant_for_user(settings("dual-write"), SDK, "blue", user_snapshot=core.user)
    assert core.writes == [(SDK, {"first_name": None})]
    assert "first_name" not in core.store[SDK]


async def test_dual_write_leaves_stored_top_level_null_to_republish(core):
    core.store[INTERNAL] = {"original_rownd_user": original_profile(), AUTHORITY: ["first_name"]}
    core.store[SDK] = compatibility.get_canonical_presentation_metadata(await repo.get_user_metadata(SDK))
    # Core cannot store a top-level null, but a fake primary can expose one.
    core.store[INTERNAL]["first_name"] = None
    core.store[SDK]["first_name"] = "Kept"
    await repo.record_rownd_app_variant_for_user(settings("dual-write"), SDK, "blue", user_snapshot=core.user)
    assert core.writes == []
    assert core.store[SDK]["first_name"] == "Kept"


async def test_dual_write_does_not_rewrite_authoritative_keys_equal_on_sdk_record(core):
    await install_stale_authority(core)
    core.store[SDK] = compatibility.get_canonical_presentation_metadata(await repo.get_user_metadata(SDK))
    core.writes.clear()
    with bind_request_config(settings("dual-write")):
        await repo.update_primary_user_metadata(SDK, {"rownd_pending_verification": []})
    assert core.writes == [
        (INTERNAL, {"rownd_pending_verification": [], "rownd_email_metadata_version": 1}),
        (SDK, {"rownd_email_metadata_version": 1}),
    ]
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


async def install_published_owner(core, *authority, original_on_sdk=False):
    primary: JsonDict = {
        "original_rownd_user": original_profile(), "rownd_migration_complete": True, "rownd_email_metadata_version": 1,
        "first_name": "Live first", "last_name": "Live last", AUTHORITY: ["deleted", *authority],
    }
    if original_on_sdk:
        core.store[SDK] = {"original_rownd_user": primary.pop("original_rownd_user")}
    core.store[INTERNAL] = primary
    core.store[SDK] = compatibility.get_canonical_presentation_metadata(await repo.get_user_metadata(SDK))
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")
    core.reads.clear()
    core.writes.clear()


def hook_writes(monkeypatch, hook):
    """Awaits `hook(selector)` before each metadata write reaches the store."""
    put = repo.usermetadata_asyncio.update_user_metadata

    async def hooked(selector, patch, context=None):
        await hook(selector)
        return await put(selector, patch, context)

    monkeypatch.setattr(repo.usermetadata_asyncio, "update_user_metadata", hooked)


async def overlap(monkeypatch, older, newer, held=SDK):
    """Runs `newer` to completion while the first write of `older` to `held` waits."""
    reached, released = asyncio.Event(), asyncio.Event()

    async def hold_first(selector):
        if selector == held and not reached.is_set():
            reached.set()
            await released.wait()

    hook_writes(monkeypatch, hold_first)
    pending = asyncio.create_task(older())
    try:
        await asyncio.wait_for(reached.wait(), 5)
        await newer()
    finally:
        released.set()
        await pending


async def edit(patch):
    with bind_request_config(settings("dual-write")):
        await repo.update_primary_user_metadata(SDK, patch, profile_update=True)


async def select_email(method):
    profile = original_profile()
    profile["data"]["email"] = f"{method}@example.org"
    with bind_request_config(settings("dual-write")):
        await repo.update_primary_user_metadata(SDK, {
            "rownd_email_recipe_user_id": method, "rownd_email_recipe_user_ids": {"public": method},
            "original_rownd_user": profile,
        })


async def record_variant(core, variant):
    await repo.record_rownd_app_variant_for_user(settings("dual-write"), SDK, variant, user_snapshot=core.user)


async def assert_converged(core):
    primary, sdk = core.store[INTERNAL], core.store[SDK]
    for key in (AUTHORITY, "rownd_email_metadata_version", "rownd_email_recipe_user_id",
                "rownd_email_recipe_user_ids", *primary[AUTHORITY]):
        assert (key in sdk, sdk.get(key)) == (key in primary, primary.get(key)), key
    for _, patch in (write for write in core.writes if write[0] == SDK):
        assert compatibility.get_canonical_presentation_metadata(patch).keys() == patch.keys()
        assert not any(compatibility.is_canonical_reserved_metadata_key(key) for key in patch)
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


BOTH = ("first_name", "last_name")


@pytest.mark.parametrize(("authority", "older", "newer", "expected"), [
    pytest.param(BOTH, {"first_name": "A"}, {"first_name": "B"}, {"first_name": "B"}, id="same-field"),
    pytest.param(BOTH, {"first_name": "A"}, {"last_name": "B"}, {"first_name": "A", "last_name": "B"},
                 id="different-fields"),
    pytest.param((), {"first_name": "A"}, {"last_name": "B"}, {"first_name": "A", "last_name": "B"},
                 id="new-authority"),
    pytest.param(BOTH, {"first_name": None}, {"first_name": "B"}, {"first_name": "B"}, id="delete-then-restore"),
    pytest.param(BOTH, {"first_name": "A"}, {"first_name": None}, {"first_name": None}, id="edit-then-delete"),
    pytest.param(BOTH, {"custom": {"a": 1}}, {"custom": {"b": None}}, {"custom": {"b": None}}, id="object"),
])
async def test_dual_write_overlapping_edits_converge(core, monkeypatch, authority, older, newer, expected):
    await install_published_owner(core, *authority)
    await overlap(monkeypatch, lambda: edit(older), lambda: edit(newer))
    assert {key: core.store[SDK].get(key) for key in expected} == expected
    await assert_converged(core)


async def test_dual_write_overlapping_email_selectors_and_original_converge(core, monkeypatch):
    await install_published_owner(core, *BOTH)
    await overlap(monkeypatch, lambda: select_email(INTERNAL), lambda: select_email(LINKED))
    assert core.store[SDK]["rownd_email_recipe_user_id"] == LINKED
    assert core.store[SDK]["original_rownd_user"]["data"]["email"] == f"{LINKED}@example.org"
    await assert_converged(core)


async def test_dual_write_new_variant_then_edit_converges(core, monkeypatch):
    await install_published_owner(core, *BOTH)
    await overlap(monkeypatch, lambda: record_variant(core, "green"), lambda: edit({"first_name": "B"}))
    assert core.store[SDK]["first_name"] == "B"
    await assert_converged(core)


async def test_dual_write_edit_between_sign_in_inspection_and_mirror_converges(core, monkeypatch):
    await install_published_owner(core, *BOTH, original_on_sdk=True)
    # Leaves the sign-in something to mirror, which then carries its older inspection.
    core.store[SDK]["last_name"] = "Stale"
    read = repo.get_raw_user_metadata
    edited = False

    async def read_then_edit(selector, context=None):
        nonlocal edited
        result = await read(selector, context)
        if selector == INTERNAL and not edited:
            edited = True
            await edit({"first_name": "B"})
        return result

    monkeypatch.setattr(repo, "get_raw_user_metadata", read_then_edit)
    await record_variant(core, "blue")
    assert core.store[SDK]["first_name"] == "B"
    await assert_converged(core)


async def test_dual_write_does_not_skip_mirror_from_snapshot_older_than_its_write(core, monkeypatch):
    await install_published_owner(core, *BOTH)
    # Email writers echo the metadata they read, so this one reverts the newer edit on the
    # primary while its SDK snapshot still shows the value it is about to restore.
    echoed = deepcopy(core.store[INTERNAL])

    async def echo():
        with bind_request_config(settings("dual-write")):
            await repo.update_primary_user_metadata(SDK, {**echoed, "rownd_pending_verification": []})

    await overlap(monkeypatch, echo, lambda: edit({"first_name": "B"}), held=INTERNAL)
    assert core.store[INTERNAL]["first_name"] == core.store[SDK]["first_name"] == "Live first"
    await assert_converged(core)


async def test_dual_write_keeps_repairing_a_field_the_primary_lost_authority_over(core, monkeypatch):
    await install_published_owner(core, *BOTH)

    # Overlapping edits read and replace the authority list, so one can drop another's field.
    async def land_newer():
        for record in (core.store[INTERNAL], core.store[SDK]):
            record.update({"first_name": "Newer", AUTHORITY: ["deleted", "last_name"]})

    await overlap(monkeypatch, lambda: edit({"last_name": "A"}), land_newer)
    assert core.store[SDK]["first_name"] == "Newer"
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


async def test_dual_write_does_not_restore_original_members_the_primary_dropped(core, monkeypatch):
    await install_published_owner(core, *BOTH)
    before = {**core.store[SDK]["original_rownd_user"], "attributes": {"rownd:app_variants": ["blue"]}}
    core.store[INTERNAL]["original_rownd_user"] = deepcopy(before)
    core.store[SDK]["original_rownd_user"] = deepcopy(before)

    def record_tenant_variant():
        return repo.record_rownd_app_variant_for_user(
            settings("dual-write"), SDK, "green", user_snapshot=core.user, tenant_id="private",
        )

    # Another original writer that read the primary earlier drops the new tenant variant.
    async def drop_variant():
        core.store[INTERNAL]["original_rownd_user"] = {**before, "auth_level": "newer"}

    await overlap(monkeypatch, record_tenant_variant, drop_variant)
    assert core.store[SDK]["original_rownd_user"] == {**before, "auth_level": "newer"}
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


async def test_dual_write_keeps_a_variant_added_to_the_sdk_record_before_the_repair(core, monkeypatch):
    await install_published_owner(core, *BOTH)
    read = repo.get_raw_user_metadata
    landed = False

    async def read_then_add(selector, context=None):
        nonlocal landed
        result = await read(selector, context)
        # The repair's primary re-read: the SDK-side variant lands right after it.
        if selector == INTERNAL and not landed:
            landed = True
            attributes = core.store[SDK]["original_rownd_user"]["attributes"]
            attributes["rownd:app_variants_by_tenant"]["third"] = ["blue"]
        return result

    async def change_primary():
        core.store[INTERNAL]["original_rownd_user"]["auth_level"] = "newer"
        monkeypatch.setattr(repo, "get_raw_user_metadata", read_then_add)

    await overlap(monkeypatch, lambda: record_variant(core, "green"), change_primary)
    original = core.store[SDK]["original_rownd_user"]
    assert original["auth_level"] == "newer"
    assert original["attributes"]["rownd:app_variants"] == ["blue", "green"]
    assert original["attributes"]["rownd:app_variants_by_tenant"]["third"] == ["blue"]


async def test_dual_write_ignores_a_primary_read_cached_while_its_mirror_was_in_flight(core, monkeypatch):
    await install_published_owner(core, *BOTH)
    read = repo.get_raw_user_metadata
    context: dict[str, Any] = {}

    async def cached_read(selector, user_context=None):
        cache = context.get("_default", {}).get("core_call_cache", {}) if user_context is context else {}
        return cache[selector] if selector in cache else await read(selector, user_context)

    async def land_newer():
        context["_default"] = {"core_call_cache": {INTERNAL: deepcopy(core.store[INTERNAL])}}
        await edit({"first_name": "B"})

    async def older():
        with bind_request_config(settings("dual-write")):
            await repo.update_primary_user_metadata(SDK, {"first_name": "A"}, context, profile_update=True)

    monkeypatch.setattr(repo, "get_raw_user_metadata", cached_read)
    await overlap(monkeypatch, older, land_newer)
    assert core.store[SDK]["first_name"] == "B"
    await assert_converged(core)


async def test_dual_write_never_repairs_with_values_the_mirror_refuses(core, monkeypatch):
    await install_published_owner(core, "first_name")

    async def replace_primary():
        core.store[INTERNAL].pop("phone_number")
        core.store[INTERNAL].update({
            "first_name": None, "public_echo": "not written here", "late": "Late", VARIANTS: {"public": ["x"]},
            "rownd_pending_verification": [{"id": "pending"}],
            AUTHORITY: ["deleted", "first_name", VARIANTS, "late"],
        })

    await overlap(monkeypatch, lambda: edit({"first_name": "A", "phone_number": "+15550000000"}), replace_primary)
    assert [selector for selector, _ in core.writes] == [INTERNAL, SDK, SDK]
    assert core.writes[-1] == (SDK, {"late": "Late", AUTHORITY: ["deleted", "first_name", VARIANTS, "late"]})


async def test_dual_write_mirror_stops_after_three_writes(core, monkeypatch, caplog):
    await install_published_owner(core, *BOTH)
    rounds = 0

    async def keep_changing(selector):
        nonlocal rounds
        if selector == SDK:
            core.store[INTERNAL]["last_name"] = f"Other {rounds}"
            rounds += 1

    with monkeypatch.context() as racing:
        hook_writes(racing, keep_changing)
        await edit({"first_name": "A"})
    assert [selector for selector, _ in core.writes] == [INTERNAL, SDK, SDK, SDK]
    assert "dual-write mirror kept racing other writes" in caplog.text
    assert SDK not in caplog.text and INTERNAL not in caplog.text
    assert core.store[INTERNAL]["last_name"] == "Other 2"
    assert core.store[SDK]["last_name"] == "Other 1"
    await edit({"first_name": "C"})
    await assert_converged(core)


@pytest.mark.parametrize("step", ["read", "write"])
async def test_dual_write_failed_repair_fails_after_the_primary_commit(core, monkeypatch, step):
    await install_published_owner(core, *BOTH)

    async def fail_repair(selector):
        if selector == SDK:
            mirrored = any(written == SDK for written, _ in core.writes)
            core.store[INTERNAL]["last_name"] = "Other"
            if step == "read":
                core.fail.add(INTERNAL)
            elif mirrored:
                core.fail.add(SDK)

    with monkeypatch.context() as failing:
        hook_writes(failing, fail_repair)
        with pytest.raises(RuntimeError, match=f"Core {step} failed"):
            await edit({"first_name": "A"})
    assert core.store[INTERNAL]["first_name"] == "A"
    core.fail.clear()
    await edit({"first_name": "A"})
    await assert_converged(core)


def install_unpublished_owner(core, **sdk):
    core.store[INTERNAL] = {
        "original_rownd_user": original_profile(), "rownd_migration_complete": True,
        "first_name": "Live first", AUTHORITY: ["deleted"],
    }
    core.store[SDK] = {"first_name": "Stale", **sdk}


@pytest.mark.parametrize("newer", ["edit", "email", "edit-without-email-version"])
async def test_republish_repairs_a_newer_mirror_it_overwrote(core, monkeypatch, newer):
    selectors: JsonDict = {"rownd_email_recipe_user_id": INTERNAL, "rownd_email_recipe_user_ids": {"public": INTERNAL}}
    install_unpublished_owner(core, **(selectors if newer == "edit-without-email-version" else {}))
    landed = False

    async def land_newer(selector):
        nonlocal landed
        if not landed:
            landed = True
            await (select_email(LINKED) if newer == "email" else edit({"first_name": "Newer"}))

    hook_writes(monkeypatch, land_newer)
    result = await republish_canonical_presentation(SDK, {}, settings("dual-write"))
    assert result["status"] == "PUBLISHED"
    if newer == "email":
        assert core.store[SDK]["rownd_email_recipe_user_id"] == LINKED
        assert core.store[SDK]["rownd_email_recipe_user_ids"] == {"public": LINKED}
    else:
        assert core.store[SDK]["first_name"] == "Newer"
    if newer == "edit-without-email-version":
        assert core.store[SDK]["rownd_email_recipe_user_ids"] == {"public": INTERNAL}
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


async def test_republish_repairs_newer_values_that_never_become_authoritative(core, monkeypatch):
    install_unpublished_owner(core, custom={"alias": True})
    core.store[INTERNAL].update({"phone_number": "+15550000000", "custom": {"live": True}})
    landed = False

    async def land_newer(selector):
        nonlocal landed
        if not landed:
            landed = True
            await edit({"phone_number": "+15550000001"})
            core.store[INTERNAL]["custom"] = {"newer": True}

    hook_writes(monkeypatch, land_newer)
    result = await republish_canonical_presentation(SDK, {}, settings("dual-write"))
    assert result["status"] == "PUBLISHED"
    assert core.store[SDK]["phone_number"] == "+15550000001"
    # The view fills missing object members from the SDK record, so the repair keeps them.
    assert core.store[SDK]["custom"]["newer"] is core.store[SDK]["custom"]["alias"] is True
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


async def test_republish_repairs_newer_selectors_written_without_an_email_version(core, monkeypatch):
    install_unpublished_owner(core)
    core.store[INTERNAL]["rownd_email_recipe_user_id"] = INTERNAL

    async def select_linked(selector):
        core.store[INTERNAL]["rownd_email_recipe_user_id"] = LINKED

    hook_writes(monkeypatch, select_linked)
    result = await republish_canonical_presentation(SDK, {}, settings("dual-write"))
    assert result["status"] == "PUBLISHED"
    assert core.store[SDK]["rownd_email_recipe_user_id"] == LINKED
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


async def test_republish_rereads_only_the_primary_and_only_after_a_dual_write_put(core):
    async def metadata_reads(mode):
        core.reads.clear()
        result = await republish_canonical_presentation(SDK, {}, settings(mode))
        return result["status"], [selector for kind, selector in core.reads if kind == "metadata"]

    install_unpublished_owner(core)
    published, published_reads = await metadata_reads("dual-write")
    unchanged, unchanged_reads = await metadata_reads("dual-write")
    assert (published, unchanged) == ("PUBLISHED", "UNCHANGED")
    assert published_reads == [*unchanged_reads, INTERNAL]
    install_unpublished_owner(core)
    assert await metadata_reads("canonical") == ("PUBLISHED", unchanged_reads)


def variant_settings(mode, storage="original"):
    return replace(settings(mode, app_variant_storage=storage), sub_brands={"blue": {}, "green": {}, "red": {}})


async def publish_owner(core, original_on_sdk=False, tenant_lists=True):
    original = original_profile()
    if not tenant_lists:
        original["attributes"].pop("rownd:app_variants_by_tenant")
    core.store[INTERNAL] = {"first_name": "Live", "rownd_migration_complete": True}
    core.store[SDK] = {}
    core.store[SDK if original_on_sdk else INTERNAL]["original_rownd_user"] = original
    core.store[SDK].update(compatibility.get_canonical_presentation_metadata(await repo.get_user_metadata(SDK)))
    core.writes.clear()
    core.reads.clear()


VARIANT_WRITES = [
    pytest.param("public", "green", True, id="account-wide"),
    pytest.param("private", "blue", True, id="tenant-with-list"),
    pytest.param("private", "red", False, id="tenant-without-list"),
]


@pytest.mark.parametrize("original_on_sdk", [False, True])
@pytest.mark.parametrize(("tenant", "variant", "tenant_lists"), VARIANT_WRITES)
async def test_recorded_variant_keys_present_what_original_storage_presents(
    core, original_on_sdk, tenant, variant, tenant_lists,
):
    async def record(storage):
        await publish_owner(core, original_on_sdk, tenant_lists)
        await repo.record_rownd_app_variant_for_user(
            variant_settings("dual-write", storage), SDK, variant, user_snapshot=core.user, tenant_id=tenant,
        )
        return await presentations(core, "compatibility")

    oracle = await record("original")
    assert await record("keys") == oracle
    assert not any("original_rownd_user" in patch for _, patch in core.writes)
    assert await presentations(core, "canonical") == oracle
    # An instance still storing originals reads the keys and records nothing new.
    core.writes.clear()
    await repo.record_rownd_app_variant_for_user(
        variant_settings("dual-write"), SDK, variant, user_snapshot=core.user, tenant_id=tenant,
    )
    assert not any("original_rownd_user" in patch for _, patch in core.writes)


async def test_recorded_variant_keys_keep_a_tenant_list_fixed(core):
    async def record(storage):
        await publish_owner(core, tenant_lists=False)
        config = variant_settings("dual-write", storage)
        await repo.record_rownd_app_variant_for_user(config, SDK, "green", user_snapshot=core.user, tenant_id="private")
        await repo.record_rownd_app_variant_for_user(config, SDK, "red", user_snapshot=core.user)
        return await presentations(core, "compatibility")

    oracle = await record("original")
    assert await record("keys") == oracle


def variants_presented(profiles):
    return [cast(JsonDict, profile["attributes"]).get("rownd:app_variants") for profile in profiles.values()]


async def test_recorded_variant_keeps_an_original_published_meanwhile(core, monkeypatch):
    await publish_owner(core)
    newer = {**original_profile(first_name="Published"), "attributes": {"rownd:app_variants": ["blue"]}}

    async def publish(selector):
        if selector == INTERNAL and core.store[INTERNAL]["original_rownd_user"] is not newer:
            for record in (INTERNAL, SDK):
                core.store[record]["original_rownd_user"] = newer

    hook_writes(monkeypatch, publish)
    await repo.record_rownd_app_variant_for_user(
        variant_settings("dual-write", "keys"), SDK, "green", user_snapshot=core.user,
    )
    assert core.store[INTERNAL]["original_rownd_user"] == newer
    # A later writer that read the original before the variant existed cannot drop it.
    core.store[INTERNAL]["original_rownd_user"] = original_profile()
    profiles = (await presentations(core, "compatibility"))["profiles"]
    assert variants_presented(profiles)[0] == ["blue", "green"]


async def test_recorded_variants_written_at_once_are_both_kept(core, monkeypatch):
    await publish_owner(core)
    config = variant_settings("dual-write", "keys")
    reached, released = asyncio.Event(), asyncio.Event()

    async def hold_first(selector):
        if selector == INTERNAL and not reached.is_set():
            reached.set()
            await released.wait()

    hook_writes(monkeypatch, hold_first)
    first = asyncio.create_task(repo.record_rownd_app_variant_for_user(
        config, SDK, "blue", user_snapshot=core.user, tenant_id="private",
    ))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        await repo.record_rownd_app_variant_for_user(config, SDK, "green", user_snapshot=core.user)
    finally:
        released.set()
        await first
    profiles = (await presentations(core, "compatibility"))["profiles"]
    assert variants_presented(profiles) == [["blue", "green"], ["green", "blue"]]
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")


async def test_key_mode_never_writes_an_original(core):
    await publish_owner(core)
    core.store[SDK]["original_rownd_user"] = original_profile(first_name="Newer on SDK")
    config = variant_settings("dual-write", "keys")
    for _ in range(2):
        await repo.record_rownd_app_variant_for_user(config, SDK, "green", user_snapshot=core.user)
    key = compatibility.app_variant_key("public", "green")
    assert core.writes == [(INTERNAL, {key: True}), (SDK, {key: True})]


async def test_recorded_variant_keys_are_internal(core):
    await publish_owner(core)
    await repo.record_rownd_app_variant_for_user(
        variant_settings("dual-write", "keys"), SDK, "green", user_snapshot=core.user,
    )
    key = compatibility.app_variant_key("public", "green")
    for mode in ("compatibility", "canonical"):
        for profile in (await presentations(core, mode))["profiles"].values():
            assert key not in cast(JsonDict, profile["meta"])
    config = replace(settings("compatibility"), schema={key: {"type": "string"}})
    assert not compatibility.can_update_user_data_field(config, key)
    with pytest.raises(ValueError, match="app_variant_storage must be original or keys"):
        init(metadata_mode="dual-write", app_variant_storage=cast(Any, "attributes"), disable_rownd_user_migration=True)


async def test_malformed_variant_keys_are_ignored(core):
    await publish_owner(core)
    before = await presentations(core, "compatibility")
    for key in ("rownd_app_variant:private", "rownd_app_variant:private:", "rownd_app_variant:%E0%A4:x",
                "rownd_app_variant:%zz:x", "rownd_app_variant:a:b:c"):
        core.store[INTERNAL][key] = True
    core.store[INTERNAL][compatibility.app_variant_key("third", "green")] = "yes"
    assert await presentations(core, "compatibility") == before


def test_variant_keys_match_the_node_encoding():
    assert compatibility.app_variant_key("tenant:a b", "v/1!'()*~") == "rownd_app_variant:tenant%3Aa%20b:v%2F1!'()*~"
    assert compatibility.parse_app_variant_key("rownd_app_variant:tenant%3Aa%20b:v%2F1!'()*~") == ("tenant:a b", "v/1!'()*~")


async def test_canonical_linking_adds_a_donor_key_to_the_owner_overlay(core):
    core.store[SDK] = {VARIANTS: {"public": ["blue"]}}
    with bind_request_config(settings("canonical")):
        await merge_donor_metadata_into_canonical_owner(SDK, {
            compatibility.app_variant_key("public", "green"): True,
            compatibility.app_variant_key("other", "red"): True,
            compatibility.app_variant_key("third", "green"): True,
            VARIANTS: {"third": ["blue"]},
        }, {})
    assert core.writes == [(SDK, {
        VARIANTS: {"third": ["blue", "green"], "public": ["blue", "green"]},
        # Tenants without a list of their own still read the account-wide keys.
        compatibility.app_variant_key("public", "green"): True,
        compatibility.app_variant_key("third", "green"): True,
        compatibility.app_variant_key("other", "red"): True,
    })]


def same_email_session():
    return cast(Any, SimpleNamespace(
        get_user_id=lambda _: SDK, get_tenant_id=lambda _: "public", get_handle=lambda _: "session",
        get_recipe_user_id=lambda _: RecipeUserId(INTERNAL),
    ))


async def publish_single_email_owner(core):
    core.user.login_methods.pop()
    await publish_owner(core)


async def save_current_email(mode="dual-write"):
    config = settings(mode)
    with bind_request_config(config):
        await repo.start_pending_email_verification(config, same_email_session(), "old@example.org", {})


@pytest.mark.parametrize("mode", ["compatibility", "dual-write"])
async def test_same_email_save_writes_nothing_once_published(core, mode):
    await publish_single_email_owner(core)
    await save_current_email(mode)
    core.writes.clear()
    await save_current_email(mode)
    assert core.writes == []


async def test_same_email_save_does_not_write_back_a_concurrent_edit(core, monkeypatch):
    await publish_single_email_owner(core)
    read = repo.get_raw_user_metadata
    reads = 0

    async def read_then_edit(selector, context=None):
        nonlocal reads
        result = await read(selector, context)
        reads += selector == INTERNAL
        # Lands right after the save's own read of the primary.
        if selector == INTERNAL and reads == 2:
            core.store[INTERNAL]["first_name"] = "Concurrent edit"
        return result

    monkeypatch.setattr(repo, "get_raw_user_metadata", read_then_edit)
    await save_current_email()
    # The unversioned owner gets its selectors published, without the stale profile value.
    assert core.store[INTERNAL]["rownd_email_recipe_user_ids"] == {"public": INTERNAL}
    assert core.store[INTERNAL]["first_name"] == "Concurrent edit"


@pytest.mark.parametrize("changed", [{"other": "y"}, None], ids=["changed", "deleted"])
async def test_same_email_save_does_not_restore_a_selector_changed_before_its_primary_read(core, monkeypatch, changed):
    await publish_single_email_owner(core)
    core.store[INTERNAL].update(rownd_email_metadata_version=1, rownd_email_recipe_user_ids={"other": "x"})
    read = repo.get_raw_user_metadata
    reads = 0

    async def change_between_reads(selector, context=None):
        nonlocal reads
        reads += selector == INTERNAL
        # Another tenant's change completes between the view read and the save's primary read.
        if selector == INTERNAL and reads == 2:
            if changed is None:
                core.store[INTERNAL].pop("rownd_email_recipe_user_ids")
            else:
                core.store[INTERNAL]["rownd_email_recipe_user_ids"] = changed
        return await read(selector, context)

    monkeypatch.setattr(repo, "get_raw_user_metadata", change_between_reads)
    await save_current_email("compatibility")
    assert core.store[INTERNAL].get("rownd_email_recipe_user_ids", {}).get("other") == (changed or {}).get("other")


async def test_same_email_save_keeps_a_same_tenant_change_completed_before_its_primary_read(core, monkeypatch):
    await publish_single_email_owner(core)
    core.store[INTERNAL].update(rownd_email_metadata_version=1, rownd_email_recipe_user_ids={"public": INTERNAL})
    read = repo.get_raw_user_metadata
    reads = 0

    async def complete_change(selector, context=None):
        nonlocal reads
        reads += selector == INTERNAL
        if selector == INTERNAL and reads == 2:
            core.store[INTERNAL]["rownd_email_recipe_user_ids"] = {"public": LINKED}
        return await read(selector, context)

    monkeypatch.setattr(repo, "get_raw_user_metadata", complete_change)
    await save_current_email("compatibility")
    assert core.store[INTERNAL]["rownd_email_recipe_user_ids"] == {"public": LINKED}


async def test_same_email_save_leaves_a_concurrently_replaced_pending_change_usable(core, monkeypatch):
    await publish_single_email_owner(core)
    await save_current_email()
    pending = {"id": "p", "field": "email", "value": "x@example.org", "tenantId": "public", "status": "PENDING",
               "created_at": "2026-01-01T00:00:00Z"}
    core.store[INTERNAL]["rownd_pending_verification"] = [pending]
    revoke = AsyncMock()
    monkeypatch.setattr(repo, "revoke_pending_email_verification_tokens", revoke)
    read = repo.get_raw_user_metadata
    reads = 0

    async def replace_pending(selector, context=None):
        nonlocal reads
        result = await read(selector, context)
        reads += selector == INTERNAL
        if selector == INTERNAL and reads == 2:
            core.store[INTERNAL]["rownd_pending_verification"] = [{**pending, "id": "newer"}]
        return result

    monkeypatch.setattr(repo, "get_raw_user_metadata", replace_pending)
    await save_current_email()
    assert core.store[INTERNAL]["rownd_pending_verification"][0]["id"] == "newer"
    revoke.assert_not_awaited()


async def test_restoring_an_older_snapshot_keeps_recorded_variant_keys(core):
    await publish_owner(core)
    snapshot = deepcopy(core.store[INTERNAL])
    key = compatibility.app_variant_key("public", "green")
    core.store[INTERNAL][key] = True
    core.store[INTERNAL]["first_name"] = "Later"
    await repo.replace_primary_user_metadata(SDK, snapshot, {})
    assert core.store[INTERNAL][key] is True
    assert core.store[INTERNAL]["first_name"] == "Live"


def test_recorded_variants_sort_like_node():
    metadata: JsonDict = {compatibility.app_variant_key("public", variant): True for variant in ("\U0001F600", "\uE000")}
    assert compatibility.get_recorded_app_variants(metadata, "public") == ["\U0001F600", "\uE000"]


async def test_same_email_save_lets_a_concurrent_email_change_win(core, monkeypatch):
    await publish_single_email_owner(core)
    core.store[INTERNAL]["rownd_pending_verification"] = [
        {"id": "p", "field": "email", "value": "x@example.org", "tenantId": "public", "status": "PENDING"},
    ]
    monkeypatch.setattr(repo, "revoke_pending_email_verification_tokens", AsyncMock())
    read = repo.get_raw_user_metadata
    reads = 0

    async def read_then_change(selector, context=None):
        nonlocal reads
        result = await read(selector, context)
        if selector == INTERNAL:
            reads += 1
            if reads == 2:
                core.store[INTERNAL].update(rownd_email_metadata_version=1, rownd_email_recipe_user_ids={"other": "x"})
        return result

    monkeypatch.setattr(repo, "get_raw_user_metadata", read_then_change)
    await save_current_email("compatibility")
    assert core.store[INTERNAL]["rownd_email_recipe_user_ids"] == {"other": "x"}


async def test_same_email_save_repairs_a_failed_mirror(core, monkeypatch):
    await publish_single_email_owner(core)

    async def fail_mirror(selector):
        if selector == SDK:
            raise RuntimeError("mirror unavailable")

    with monkeypatch.context() as failing:
        hook_writes(failing, fail_mirror)
        with pytest.raises(RuntimeError, match="mirror unavailable"):
            await save_current_email()
    await save_current_email()
    assert core.store[SDK]["rownd_email_recipe_user_ids"] == core.store[INTERNAL]["rownd_email_recipe_user_ids"]
    core.writes.clear()
    await save_current_email()
    assert core.writes == []


async def test_different_email_start_writes_only_pending_state(core, monkeypatch):
    await publish_single_email_owner(core)
    monkeypatch.setattr(repo, "assert_email_available_for_user", AsyncMock())
    verification = repo.emailverification_asyncio
    monkeypatch.setattr(verification, "revoke_email_verification_tokens", AsyncMock())
    monkeypatch.setattr(verification, "unverify_email", AsyncMock())
    monkeypatch.setattr(verification, "send_email_verification_email", AsyncMock(return_value=SimpleNamespace(status="OK")))
    config = settings("compatibility")
    with bind_request_config(config):
        await repo.start_pending_email_verification(config, same_email_session(), "next@example.org", {})
    assert [(selector, sorted(patch)) for selector, patch in core.writes] == [
        (INTERNAL, ["rownd_email_metadata_version", "rownd_pending_verification"]),
    ]


async def test_recorded_variant_keys_and_an_edit_converge_when_mirrors_land_out_of_order(core, monkeypatch):
    await install_published_owner(core, *BOTH)
    config = variant_settings("dual-write", "keys")

    def record(variant, tenant="public"):
        return repo.record_rownd_app_variant_for_user(config, SDK, variant, user_snapshot=core.user, tenant_id=tenant)

    async def newer():
        await edit({"first_name": "B"})
        await record("blue", "private")

    await overlap(monkeypatch, lambda: record("green"), newer)
    sdk = core.store[SDK]
    assert sdk["first_name"] == "B"
    assert sdk[compatibility.app_variant_key("public", "green")] is True
    assert sdk[compatibility.app_variant_key("private", "blue")] is True
    assert not any("original_rownd_user" in patch for selector, patch in core.writes if selector == SDK)
    await assert_converged(core)


async def test_next_profile_edit_re_mirrors_a_variant_key_a_failed_mirror_missed(core, monkeypatch):
    await install_published_owner(core, *BOTH)

    async def fail_mirror(selector):
        if selector == SDK:
            raise RuntimeError("mirror unavailable")

    with monkeypatch.context() as failing:
        hook_writes(failing, fail_mirror)
        with pytest.raises(RuntimeError, match="mirror unavailable"):
            await repo.record_rownd_app_variant_for_user(
                variant_settings("dual-write", "keys"), SDK, "green", user_snapshot=core.user,
            )
    await edit({"first_name": "B"})
    assert core.store[SDK][compatibility.app_variant_key("public", "green")] is True
    assert await presentations(core, "canonical") == await presentations(core, "compatibility")
