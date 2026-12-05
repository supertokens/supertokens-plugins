from __future__ import annotations

from collections import Counter
from uuid import uuid4

import httpx
import pytest
from supertokens_python.asyncio import get_user
from supertokens_python.recipe.session import asyncio as sessions
from supertokens_python.recipe.thirdparty import asyncio as thirdparty
from supertokens_python.recipe.thirdparty.interfaces import ManuallyCreateOrUpdateUserOkResult
from supertokens_python.recipe.usermetadata import asyncio as metadata

from conftest import auth_headers, make_client
from supertokens_rownd.plugin import refresh_rownd_session_claims
from supertokens_rownd import supertokens_repository as repo
from supertokens_rownd.rownd_compatibility import ACTIVITY_METADATA_FIELDS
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
        assert core_calls["GET", "/recipe/userid/map"] == 2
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
