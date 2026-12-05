from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from supertokens_python.types import RecipeUserId

from supertokens_rownd import init
from supertokens_rownd import rownd_compatibility as compatibility
from supertokens_rownd import supertokens_repository as repo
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
def test_non_compatibility_modes_require_migration_disabled(mode):
    with pytest.raises(ValueError, match="requires disable_rownd_user_migration=True"):
        init(metadata_mode=mode)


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
async def test_automatic_linking_only_disabled_in_canonical(mode):
    original = AsyncMock(return_value=object())
    config = cast(Any, SimpleNamespace(should_do_automatic_account_linking=original))
    override = _accountlinking_config_override(settings(mode))(config)
    account_info = cast(Any, SimpleNamespace(email=None))
    should_link = override.should_do_automatic_account_linking
    assert should_link is not None
    result = await should_link(account_info, None, None, "public", {})
    assert result is not None
    if mode == "canonical":
        from supertokens_python.recipe.accountlinking.types import ShouldNotAutomaticallyLink

        assert isinstance(result, ShouldNotAutomaticallyLink)
        original.assert_not_called()
    else:
        original.assert_awaited_once()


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
    if read_fails:
        with pytest.raises(RuntimeError, match="Core read failed"):
            await repo.start_pending_email_verification(settings("canonical"), session, "new@example.org", {})
    else:
        profile = await repo.start_pending_email_verification(settings("canonical"), session, "new@example.org", {})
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
