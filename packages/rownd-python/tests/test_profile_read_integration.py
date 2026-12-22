from __future__ import annotations

from collections import Counter
from uuid import uuid4

import httpx
import pytest
from supertokens_python.asyncio import create_user_id_mapping, get_user, get_user_id_mapping
from supertokens_python.interfaces import CreateUserIdMappingOkResult, GetUserIdMappingOkResult
from supertokens_python.recipe.accountlinking import asyncio as linking
from supertokens_python.recipe.emailverification import asyncio as verification
from supertokens_python.recipe.emailverification.interfaces import CreateEmailVerificationTokenOkResult
from supertokens_python.recipe.passwordless import asyncio as passwordless
from supertokens_python.recipe.session import asyncio as sessions
from supertokens_python.recipe.thirdparty import asyncio as thirdparty
from supertokens_python.recipe.thirdparty.interfaces import ManuallyCreateOrUpdateUserOkResult
from supertokens_python.recipe.usermetadata import asyncio as metadata
from supertokens_python.types import RecipeUserId

from conftest import auth_headers, make_client, reset_st, session_headers
from test_connected_sign_in_methods_integration import _provider
from supertokens_rownd import config as rownd_config
from supertokens_rownd.plugin import refresh_rownd_session_claims
from supertokens_rownd import supertokens_repository as repo
from supertokens_rownd.rownd_compatibility import ACTIVITY_METADATA_FIELDS, get_canonical_presentation_metadata
from supertokens_rownd.types import RowndPluginConfig
from supertokens_rownd.utils import create_derived_user_context

PROFILE = "/auth/plugin/rownd/user"
METADATA = "/recipe/user/metadata"


@pytest.fixture
def core_calls(core_url, monkeypatch):
    origin = httpx.URL(core_url)
    requests = Counter()
    send = httpx.AsyncClient.send

    async def observe(self, request, *args, **kwargs):
        if (request.url.host, request.url.port) == (origin.host, origin.port):
            requests[request.method, request.url.path] += 1
        return await send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", observe)
    return requests


async def new_google_user():
    subject = uuid4().hex
    result = await thirdparty.manually_create_or_update_user(
        "public", "google", subject, subject + "@example.com", True
    )
    assert isinstance(result, ManuallyCreateOrUpdateUserOkResult)
    return result


@pytest.mark.parametrize("reverse", [False, True])
async def test_record_discovery_prefers_internal_namespace_on_collision(core_url, rownd_client, reverse):
    make_client(core_url, rownd_client)
    first, second = (await new_google_user()).user.id, (await new_google_user()).user.id
    alias = uuid4().hex
    pairs = [(first, alias), (second, first)]
    for internal, external in reversed(pairs) if reverse else pairs:
        assert isinstance(await create_user_id_mapping(internal, external, force=True), CreateUserIdMappingOkResult)
    for selector, expected in ((alias, pairs[0]), (second, pairs[1]), (first, pairs[0])):
        mapping = await repo.get_primary_user_mapping(selector, record_only=True)
        assert mapping is not None
        assert (mapping.supertokens_user_id, mapping.external_user_id) == expected
    other = await get_user_id_mapping(first, "EXTERNAL")
    assert isinstance(other, GetUserIdMappingOkResult) and other.supertokens_user_id == second
    await metadata.update_user_metadata(first, {"first_name": "First"})
    await metadata.update_user_metadata(second, {"first_name": "Second", "second_only": True})
    config = RowndPluginConfig()
    profile = await repo.get_rownd_compat_user(alias, config)
    assert isinstance(profile["data"], dict) and profile["data"]["first_name"] == "First"
    assert isinstance(profile["meta"], dict) and "second_only" not in profile["meta"]
    await repo.update_user_data(config, alias, {"first_name": "Edited"})
    assert (await metadata.get_user_metadata(first)).metadata["first_name"] == "Edited"
    assert (await metadata.get_user_metadata(second)).metadata["first_name"] == "Second"


@pytest.mark.parametrize("mode,recipe,before,after", [
    ("canonical", "passwordless", (44, 46), (42, 45)),
    ("compatibility", "passwordless", (44, 49), (43, 48)),
    ("dual-write", "passwordless", (44, 50), (43, 49)),
    ("canonical", "thirdparty", (27, 29), (26, 28)),
    ("compatibility", "thirdparty", (28, 33), (27, 32)),
    ("dual-write", "thirdparty", (28, 34), (27, 33)),
])
async def test_mapped_sign_in_core_budgets(core_url, rownd_client, core_calls, mode, recipe, before, after):
    subject = uuid4().hex
    email, sdk = f"{subject}@example.com", f"mapped-{subject}"
    client = make_client(
        core_url, rownd_client, provider_override=_provider(subject, email), enable_email_verification=True,
        plugin_config={"metadata_mode": mode, "sub_brands": {"existing": {}, "added": {}}},
    )
    is_email = recipe == "passwordless"
    if is_email:
        owner = await passwordless.signinup("public", email, None)
    else:
        owner = await thirdparty.manually_create_or_update_user("public", "google", subject, email, True)
        assert isinstance(owner, ManuallyCreateOrUpdateUserOkResult)
    native = owner.user.id
    assert isinstance(await create_user_id_mapping(native, sdk, force=True), CreateUserIdMappingOkResult)
    if is_email:
        token = await verification.create_email_verification_token("public", RecipeUserId(sdk), email)
        if isinstance(token, CreateEmailVerificationTokenOkResult):
            await verification.verify_email_using_token("public", token.token)
    for key in (native, sdk):
        await metadata.update_user_metadata(key, {"original_rownd_user": {
            "state": "enabled", "auth_level": "verified", "data": {"user_id": sdk, "email": email},
            "verified_data": {"email": email}, "attributes": {"rownd:app_variants": ["existing"]},
        }})
    headers = {**session_headers(), "rid": recipe}
    if is_email:
        core_calls.clear()
        response = client.post("/auth/signinup/code", headers=headers, json={"email": email})
        assert response.json()["status"] == "OK"
        assert core_calls["GET", "/public/users/by-accountinfo"] == 1
        assert core_calls["GET", "/recipe/userid/map"] == 1
        assert sum(core_calls.values()) == 6  # Previously 7, already one SDK account lookup.
    for variant, baseline, budget in zip(("existing", "added"), before, after):
        if is_email:
            challenge = await passwordless.create_code("public", email=email)
            body = {"preAuthSessionId": challenge.pre_auth_session_id, "linkCode": challenge.link_code}
        else:
            body = {"thirdPartyId": "google", "redirectURIInfo": {
                "redirectURIOnProviderDashboard": "http://website.example.com/callback",
                "redirectURIQueryParams": {"code": "local-code"},
            }}
        core_calls.clear()
        response = client.post(
            "/auth/signinup/code/consume" if is_email else "/auth/signinup",
            headers=headers, params={"app_variant_id": variant}, json=body,
        )
        assert response.json()["status"] == "OK" and response.json()["user"]["id"] == sdk
        assert response.headers["st-access-token"]
        assert sum(core_calls.values()) == budget, (baseline, core_calls)
        assert core_calls["PUT", METADATA] == (1 + int(mode == "dual-write") if variant == "added" else 0)
    stored = (await metadata.get_user_metadata(native if mode == "compatibility" else sdk)).metadata
    variants = (stored["rownd_app_variants"]["public"] if mode == "canonical"
                else stored["original_rownd_user"]["attributes"]["rownd:app_variants"])
    assert variants == ["existing", "added"]


async def test_profile_http_core_call_budgets(core_url, rownd_client, core_calls):
    client = make_client(core_url, rownd_client)
    signed_in = await new_google_user()
    user_id = signed_in.user.id
    session = await sessions.create_new_session_without_request_response(
        "public", signed_in.recipe_user_id, {}, {}, True
    )
    headers = auth_headers(session.get_access_token())
    stored = {field: "historical" for field in ACTIVITY_METADATA_FIELDS}
    await metadata.update_user_metadata(user_id, stored)
    session_list = ("GET", "/public/recipe/session/user")
    session_detail = ("GET", "/recipe/session")

    for query in ("", "?profile=lightweight-v1", "?include_activity=TRUE"):
        core_calls.clear()
        response = client.get(PROFILE + query, headers=headers)
        assert response.status_code == 200, response.text
        assert {field: response.json()["meta"][field] for field in stored} == dict.fromkeys(stored)
        assert core_calls["GET", METADATA] == 1
        assert core_calls["GET", "/user/id"] == 1
        assert core_calls["GET", "/recipe/userid/map"] == 1
        assert core_calls[session_list] == core_calls[session_detail] == 0

    core_calls.clear()
    response = client.get(PROFILE + "?include_activity=true", headers=headers)
    assert response.status_code == 200, response.text
    activity = response.json()["meta"]
    assert activity["last_active"] == activity["last_sign_in"] != "historical"
    assert activity["last_sign_in_method"] == "google"
    assert core_calls[session_list] == core_calls[session_detail] == 1

    for patch in ({}, dict.fromkeys(stored)):
        core_calls.clear()
        response = client.put(PROFILE + "/meta", headers=headers, json={"meta": patch})
        assert response.status_code == 200, response.text
        assert response.json()["meta"] == stored
        assert core_calls["PUT", METADATA] == 0

    core_calls.clear()
    response = client.put(
        PROFILE, headers=headers, json={"data": {"first_name": "Updated"}}
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["first_name"] == "Updated"
    assert response.json()["meta"]["last_active"] is None
    assert core_calls["PUT", METADATA] == 1
    assert core_calls["GET", METADATA] == 2  # Authority read, then response assembly.
    assert core_calls[session_list] == core_calls[session_detail] == 0


@pytest.mark.parametrize("stale", [False, True])
async def test_app_variant_noop_reads_core_without_discarding_unchanged_cache(
    core_url, rownd_client, core_calls, stale,
):
    make_client(core_url, rownd_client)
    signed_in = await new_google_user()
    user_id = signed_in.user.id
    original = {"attributes": {"rownd:app_variants": ["existing"]}}
    await metadata.update_user_metadata(user_id, {"original_rownd_user": original})
    parent = {"_default": {"keep_cache_alive": True}}
    assert await get_user(user_id, parent) is not None
    await metadata.get_user_metadata(user_id, parent)
    context = create_derived_user_context(parent, {})
    if stale:
        # A writer outside the SDK process cannot invalidate this request's cache.
        async with httpx.AsyncClient(base_url=core_url) as transport:
            response = await transport.put(METADATA, json={
                "userId": user_id, "metadataUpdate": {"changed_elsewhere": True},
            })
            assert response.json()["status"] == "OK"

    core_calls.clear()
    await repo.record_rownd_app_variant_for_user(
        RowndPluginConfig(), user_id, "existing", context, user_snapshot=signed_in.user
    )
    assert core_calls["GET", METADATA] == 1
    assert core_calls["PUT", METADATA] == 0
    assert core_calls["GET", "/user/id"] == 0

    assert await get_user(user_id, parent) is not None
    refreshed = (await metadata.get_user_metadata(user_id, parent)).metadata
    assert core_calls["GET", "/user/id"] == int(stale)
    assert core_calls["GET", METADATA] == 1 + int(stale)
    assert refreshed == {
        "original_rownd_user": original, **({"changed_elsewhere": True} if stale else {}),
    }


async def test_signin_claim_refresh_uses_sdk_snapshot_without_another_user_read(
    core_url, rownd_client, core_calls,
):
    make_client(core_url, rownd_client)
    signed_in = await new_google_user()
    session = await sessions.create_new_session_without_request_response(
        "public", signed_in.recipe_user_id, {}, {}, True
    )
    await metadata.update_user_metadata(signed_in.user.id, {"first_name": "Current"})
    config = RowndPluginConfig(schema={"first_name": {"include_in_session_claims": True}})

    core_calls.clear()
    await refresh_rownd_session_claims(
        config, session, signed_in.user.id, None, {}, True, user_snapshot=signed_in.user
    )
    assert core_calls["GET", "/user/id"] == 0
    assert core_calls["GET", METADATA] == 1
    assert session.get_access_token_payload()["first_name"] == "Current"


async def test_canonical_mapped_profile_meta_and_field_budgets(core_url, rownd_client, core_calls, monkeypatch):
    monkeypatch.setattr(rownd_config, "_active_config", None)
    marker = "rownd_profile_authority:first_name"
    overlay = "rownd_app_variants"
    with pytest.warns(UserWarning, match="migration is disabled"):
        client = make_client(core_url, rownd_client, plugin_config={
            "metadata_mode": "canonical", "disable_rownd_user_migration": True,
            "schema": {key: {"type": "string"} for key in ("first_name", "preferences", marker, overlay)},
        })
    owner = await new_google_user()
    linked = await new_google_user()
    native, sdk = owner.user.id, f"rownd-{uuid4().hex}"
    assert isinstance(await create_user_id_mapping(native, sdk, force=False), CreateUserIdMappingOkResult)
    assert (await linking.create_primary_user(RecipeUserId(sdk))).status == "OK"
    assert (await linking.link_accounts(linked.recipe_user_id, sdk)).status == "OK"
    session = await sessions.create_new_session_without_request_response(
        "public", RecipeUserId(sdk), {}, {}, True,
    )
    headers = auth_headers(session.get_access_token())
    await metadata.update_user_metadata(native, {"first_name": "Legacy", "native_only": "private"})
    await metadata.update_user_metadata(linked.recipe_user_id.get_as_string(), {"donor_only": "private"})
    await metadata.update_user_metadata(sdk, {
        "original_rownd_user": {
            "data": {"user_id": sdk, "first_name": "Original", "preferences": {"old": True}},
        },
        "first_name": "Published", marker: True, overlay: {"public": []}, "visible": True,
    })
    for path in (PROFILE, PROFILE + "/meta", PROFILE + "/field?field=first_name"):
        core_calls.clear()
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        payload = response.json()
        if "/field" in path:
            assert payload["value"] == "Published"
        else:
            assert not ({marker, overlay, "native_only", "donor_only"} & payload["meta"].keys())
            assert payload["meta"]["visible"] is True
        assert core_calls["GET", METADATA] == 1
        assert core_calls["GET", "/user/id"] == 1
        assert core_calls["GET", "/recipe/userid/map"] == 0
        assert core_calls["GET", "/public/recipe/session/user"] == 0
    for key in (
        marker, overlay, "original_rownd_user", "rownd_pending_verification",
        "rownd_migration_placeholder_provenance_override",
    ):
        for path, body in (
            (PROFILE, {"data": {key: True}}),
            (PROFILE + "/meta", {"meta": {key: True}}),
            (PROFILE + "/field", {"value": True}),
        ):
            core_calls.clear()
            response = client.put(path, params={"field": key}, headers=headers, json=body)
            assert response.status_code == 403, response.text
            assert core_calls["PUT", METADATA] == 0
    core_calls.clear()
    response = client.put(
        PROFILE + "/field?field=first_name", headers=headers, json={"value": None},
    )
    assert response.status_code == 200, response.text
    assert "first_name" not in response.json()["data"]
    assert core_calls["GET", METADATA] == 0
    assert core_calls["GET", "/recipe/userid/map"] == 0
    assert core_calls["PUT", METADATA] == 1
    assert (await metadata.get_user_metadata(native)).metadata["first_name"] == "Legacy"
    stored = (await metadata.get_user_metadata(sdk)).metadata
    assert "first_name" not in stored and stored[marker] is True
    edit = client.put(PROFILE, headers=headers, json={
        "data": {"first_name": None, "preferences": {"nested": {"empty": None}}},
    })
    assert edit.status_code == 200, edit.text
    assert "first_name" not in edit.json()["data"]
    assert edit.json()["data"]["preferences"] == {"nested": {"empty": None}}


@pytest.mark.parametrize("mode", ["canonical", "compatibility"])
async def test_meta_put_keeps_unconfigured_key_in_meta(core_url, rownd_client, mode, monkeypatch):
    monkeypatch.setattr(rownd_config, "_active_config", None)
    with pytest.warns(UserWarning, match="migration is disabled"):
        client = make_client(core_url, rownd_client, plugin_config={
            "metadata_mode": mode, "disable_rownd_user_migration": True,
        })
    owner = await new_google_user()
    session = await sessions.create_new_session_without_request_response("public", owner.recipe_user_id)
    headers = auth_headers(session.get_access_token())
    response = client.put(PROFILE + "/meta", headers=headers, json={"meta": {"foo": 1}})
    assert response.status_code == 200, response.text
    profile = client.get(PROFILE, headers=headers).json()
    assert profile["meta"]["foo"] == 1
    assert "foo" not in profile["data"]
    stored = (await metadata.get_user_metadata(owner.user.id)).metadata
    if mode == "canonical":
        assert stored["rownd_profile_authority:foo"] is True
    else:
        assert stored["rownd_profile_authoritative_fields"] == ["foo"]


@pytest.mark.parametrize("mapped", [False, True])
async def test_dual_write_profile_parity_and_mirror_budget(core_url, rownd_client, core_calls, mapped, monkeypatch):
    monkeypatch.setattr(rownd_config, "_active_config", None)

    def app(mode):
        reset_st()
        with pytest.warns(UserWarning, match="migration is disabled"):
            return make_client(core_url, rownd_client, plugin_config={
                "metadata_mode": mode, "disable_rownd_user_migration": True,
            })

    client = app("compatibility")
    owner = await new_google_user()
    native = owner.user.id
    sdk = f"rownd-{uuid4().hex}" if mapped else native
    if mapped:
        assert isinstance(await create_user_id_mapping(native, sdk, force=False), CreateUserIdMappingOkResult)
    await metadata.update_user_metadata(native, {
        "original_rownd_user": {"data": {"user_id": sdk, "first_name": "Original"}},
        "first_name": "Legacy",
        "rownd_profile_authoritative_fields": ["first_name"],
    })
    if mapped:
        await metadata.update_user_metadata(sdk, get_canonical_presentation_metadata(await repo.get_user_metadata(sdk)))
    session = await sessions.create_new_session_without_request_response(
        "public", RecipeUserId(sdk), {}, {}, True,
    )
    headers = auth_headers(session.get_access_token())
    bad_email = client.put(PROFILE, headers=headers, json={"data": {"email": None}})
    assert bad_email.status_code == 400
    core_calls.clear()
    prior = client.get(PROFILE, headers=headers)
    compat_reads = core_calls.copy()
    assert prior.status_code == 200, prior.text
    assert sum(compat_reads.values()) == (5 if mapped else 4)
    for path in (PROFILE + "/meta", PROFILE + "/field?field=first_name"):
        core_calls.clear()
        assert client.get(path, headers=headers).status_code == 200
        assert core_calls == compat_reads
    core_calls.clear()
    assert client.put(PROFILE, headers=headers, json={"data": {"first_name": "Legacy"}}).status_code == 200
    assert sum(core_calls.values()) == (9 if mapped else 8)
    client = app("dual-write")
    bad_email = client.put(PROFILE, headers=headers, json={"data": {"email": None}})
    assert bad_email.status_code == 403
    assert bad_email.json()["message"] == "field is not writable: email"
    for key, value in (("rownd_app_variants", {}), ("rownd_profile_authority:first_name", True), ("google_id", None)):
        rejected = client.put(PROFILE + "/meta", headers=headers, json={"meta": {key: value}})
        assert rejected.status_code == 403, rejected.text
    core_calls.clear()
    response = client.get(PROFILE, headers=headers)
    assert response.json() == prior.json()
    assert core_calls["GET", METADATA] == compat_reads["GET", METADATA]
    assert core_calls["GET", "/recipe/userid/map"] == compat_reads["GET", "/recipe/userid/map"]
    core_calls.clear()
    response = client.put(PROFILE, headers=headers, json={"data": {"first_name": None, "last_name": "Updated"}})
    assert response.status_code == 200, response.text
    assert core_calls["PUT", METADATA] == 1 + int(mapped)
    assert sum(core_calls.values()) == (10 if mapped else 8)
    assert (await metadata.get_user_metadata(sdk)).metadata["last_name"] == "Updated"
    core_calls.clear()
    response_meta = client.put(
        PROFILE + "/meta", headers=headers, json={"meta": {"custom": {"enabled": True}, "last_active": None}},
    )
    assert response_meta.status_code == 200, response_meta.text
    assert sum(core_calls.values()) == (10 if mapped else 8)
    assert (await metadata.get_user_metadata(sdk)).metadata["custom"] == {"enabled": True}
    dual = client.get(PROFILE, headers=headers)
    assert dual.json()["meta"]["custom"] == {"enabled": True}
    client = app("canonical")
    canonical = client.get(PROFILE, headers=headers)
    assert canonical.json() == dual.json()
