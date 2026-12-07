from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from supertokens_python.interfaces import GetUserIdMappingOkResult, UnknownMappingError
from supertokens_python.types import RecipeUserId, User

from supertokens_rownd import config as rownd_config
from supertokens_rownd import plugin_implementation as implementation
from supertokens_rownd import supertokens_repository as repo
from supertokens_rownd.errors import RowndPluginError
from supertokens_rownd.profile_read import ProfileReadOperation
from supertokens_rownd.rownd_compatibility import ACTIVITY_METADATA_FIELDS, project_rownd_compat_user
from supertokens_rownd.session_authentication import session_authentication_origin
from supertokens_rownd.types import JsonDict, RowndPluginConfig
from test_email_change_contract import Request, Response


def user(user_id: str = "owner") -> User:
    return User.from_json({
        "id": user_id, "isPrimaryUser": False, "tenantIds": ["public"], "emails": [],
        "phoneNumbers": [], "thirdParty": [], "loginMethods": [], "timeJoined": 1000,
    })


class Telemetry:
    def __init__(self) -> None:
        self.events: list[JsonDict] = []
        self.received = asyncio.Event()

    async def record_event(self, event: JsonDict) -> None:
        self.events.append(event)
        self.received.set()
        raise RuntimeError("Telemetry failure must not fail the request")


@pytest.mark.parametrize("route", ["get_user", "get_user_field", "update_user", "update_user_field"])
async def test_profile_route_reuses_tenant_config_for_nested_resolution(monkeypatch, route):
    resolve = AsyncMock(return_value={"schema": {"tenant_claim": {"type": "string"}}})
    base = RowndPluginConfig(resolve_config=resolve)
    tenant = "tenant-a"
    context: dict[str, Any] = {}
    request = cast(Any, Request({}, {"field": "tenant_claim"}))
    response = Response()
    session = cast(Any, SimpleNamespace(get_user_id=lambda _: "owner", get_tenant_id=lambda _: tenant))

    async def read(_user_id, snapshot, *_args, **_kwargs):
        assert await rownd_config.resolve_plugin_config_snapshot(base, tenant, None, context) is snapshot
        return {"data": {"tenant_claim": "resolved"}}

    async def update(snapshot, *_args):
        assert await rownd_config.resolve_plugin_config_snapshot(base, tenant, None, context) is snapshot
        return response

    monkeypatch.setattr(repo, "get_rownd_compat_user", read)
    monkeypatch.setattr(implementation, "_handle_update_user", update)
    monkeypatch.setattr(implementation, "_handle_update_user_field", update)
    if route == "get_user":
        await implementation.handle_get_user(base, session, cast(Any, response), context, request)
    else:
        await getattr(implementation, f"handle_{route}")(base, request, response, session, context)
    resolve.assert_awaited_once_with({"tenant_id": tenant, "request": request, "user_context": context})


async def test_profile_read_finish_cancels_pending_sibling_without_unretrieved_exception():
    operation = ProfileReadOperation()
    sibling_started = asyncio.Event()
    unblock_sibling = asyncio.Event()
    loop = asyncio.get_running_loop()
    messages = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, event: messages.append(event["message"]))

    async def fail():
        await sibling_started.wait()
        raise RuntimeError("first read failed")

    async def sibling():
        sibling_started.set()
        await unblock_sibling.wait()
        raise RuntimeError("sibling failed")

    other_read = asyncio.create_task(operation.read("mapping", "owner", sibling))
    try:
        with pytest.raises(RuntimeError, match="first read failed"):
            await operation.read("user", "owner", fail)
        operation.finish(False, None, None, True)
        unblock_sibling.set()
        await asyncio.wait({other_read})
        assert other_read.cancelled()
        assert not messages
    finally:
        await asyncio.gather(other_read, return_exceptions=True)
        loop.set_exception_handler(previous_handler)


@pytest.mark.parametrize(
    "query,active",
    [
        ({}, False),
        ({"profile": "lightweight-v1"}, False),
        ({"include_activity": "True"}, False),
        ({"include_activity": "false"}, False),
        ({"profile": "lightweight-v1", "include_activity": "true"}, True),
    ],
)
async def test_profile_get_activity_and_sdk_telemetry(monkeypatch, query, active):
    get_user = AsyncMock(return_value=user())
    mapping = AsyncMock(return_value=GetUserIdMappingOkResult("internal", "owner"))
    raw = AsyncMock(return_value={field: "stored" for field in ACTIVITY_METADATA_FIELDS})
    session_list = AsyncMock(return_value=["first", "first", "second"])
    details = AsyncMock(return_value=SimpleNamespace(time_created=6000, recipe_user_id=None))
    monkeypatch.setattr(repo, "get_user", get_user)
    monkeypatch.setattr(repo, "get_user_id_mapping", mapping)
    monkeypatch.setattr(repo, "get_raw_user_metadata", raw)
    monkeypatch.setattr(repo.session_asyncio, "get_all_session_handles_for_user", session_list)
    monkeypatch.setattr(repo.session_asyncio, "get_session_information", details)
    response = Response()
    session = SimpleNamespace(get_user_id=lambda _: "owner", get_tenant_id=lambda _: "public")
    telemetry = Telemetry()

    await implementation.handle_get_user(
        RowndPluginConfig(), cast(Any, session), cast(Any, response), {},
        cast(Any, Request({}, query)), telemetry_client=telemetry,
    )
    await asyncio.wait_for(telemetry.received.wait(), 1)

    assert response.status_code == 200
    meta = response.body["meta"]
    assert meta["last_sign_in"] == meta["last_active"] == ("1970-01-01T00:00:06Z" if active else None)
    assert meta["last_sign_in_method"] == ("email" if active else None)
    event, = telemetry.events
    assert event["operation"] == "profile_read"
    assert event["eventType"] == "terminal"
    assert event["stage"] == "profile_assembly"
    assert event["outcome"] == event["result"] == "success"
    assert event["profileMode"] == ("active-sessions" if active else "profile")
    assert event["profileFallbackReason"] == ("none" if active else "activity_not_requested")
    assert event["profileConfig"] == "static"
    assert event["sdkCalls"] == {
        "user": 1, "mapping": 1, "metadata": 2,
        "sessionList": int(active), "sessionDetail": 2 * int(active),
    }
    assert raw.await_count == 2  # The mapped selector is also a linked metadata record.
    assert session_list.await_count == int(active)
    assert details.await_count == 2 * int(active)
    if active:
        assert session_list.await_args is not None
        assert session_list.await_args.kwargs["tenant_id"] == "public"
        assert session_list.await_args.kwargs["fetch_sessions_for_linked_accounts"] is True


async def test_profile_read_error_is_sanitized_and_dedupes_missing_user_metadata(monkeypatch):
    monkeypatch.setattr(repo, "get_user", AsyncMock(return_value=None))
    raw = AsyncMock(return_value={})
    monkeypatch.setattr(repo, "get_raw_user_metadata", raw)
    telemetry = Telemetry()
    context: dict[str, Any] = {}

    for _ in range(2):
        telemetry.received.clear()
        with pytest.raises(RowndPluginError):
            await repo.get_rownd_compat_user("private-selector", user_context=context, telemetry_client=telemetry)
        await asyncio.wait_for(telemetry.received.wait(), 1)

    assert raw.await_count == 2
    assert len({str(event["requestId"]) for event in telemetry.events}) == 2
    for event in telemetry.events:
        assert event["error"] == {"message": "Profile read failed"}
        assert event["outcome"] == event["result"] == "error"
        assert event["sdkCalls"] == {"user": 1, "mapping": 0, "metadata": 1, "sessionList": 0, "sessionDetail": 0}
        assert "private-selector" not in repr(event)
    assert "rowndProfileOperationId" not in context


async def test_active_session_reads_bound_concurrency_and_preserve_handle_ties(monkeypatch):
    handles = ["first", "fast", "other1", "other2", "last"]
    monkeypatch.setattr(
        repo.session_asyncio, "get_all_session_handles_for_user", AsyncMock(return_value=handles)
    )
    started: list[str] = []
    completed: list[str] = []
    first_batch_started = asyncio.Event()
    fast_finished = asyncio.Event()
    in_flight = peak = 0

    async def get_detail(handle, _):
        nonlocal in_flight, peak
        started.append(handle)
        in_flight += 1
        peak = max(in_flight, peak)
        if len(started) == 4:
            first_batch_started.set()
        await first_batch_started.wait()
        if handle == "first":
            await fast_finished.wait()
        elif handle == "fast":
            fast_finished.set()
        completed.append(handle)
        in_flight -= 1
        return None if handle == "last" else SimpleNamespace(handle=handle, time_created=1000)

    monkeypatch.setattr(repo.session_asyncio, "get_session_information", get_detail)
    latest = await asyncio.wait_for(repo.get_latest_session_info("owner", operation=ProfileReadOperation()), 1)
    assert cast(Any, latest).handle == "first"
    assert completed.index("first") > completed.index("fast")
    assert started == handles
    assert peak == 4


async def test_active_session_read_uses_account_fallback_only_when_no_session(monkeypatch):
    list_sessions = AsyncMock(return_value=[])
    monkeypatch.setattr(repo.session_asyncio, "get_all_session_handles_for_user", list_sessions)
    profile = await repo.get_rownd_compat_user(
        "owner", user_override=user(), metadata_override={}, include_activity=True
    )
    assert cast(JsonDict, profile["meta"])["last_sign_in"] == "1970-01-01T00:00:01Z"

    list_sessions.side_effect = RuntimeError("Core unavailable")
    with pytest.raises(RuntimeError, match="Core unavailable"):
        await repo.get_rownd_compat_user(
            "owner", user_override=user(), metadata_override={}, include_activity=True
        )


@pytest.mark.parametrize("recipe_id,method", [("linked", "google"), ("gone", "email")])
def test_activity_method_comes_from_session_recipe_even_outside_tenant(recipe_id, method):
    snapshot = user()
    snapshot.login_methods.append(cast(Any, SimpleNamespace(
        recipe_user_id=RecipeUserId("linked"), recipe_id="thirdparty", tenant_ids=["other"],
        third_party=SimpleNamespace(id="google", user_id="provider-user"),
    )))
    profile = project_rownd_compat_user(
        "owner", snapshot, {}, None, "public",
        SimpleNamespace(recipe_user_id=RecipeUserId(recipe_id), time_created=1000),
        include_activity=True,
    )
    assert cast(JsonDict, profile["meta"])["last_sign_in_method"] == method


@pytest.mark.parametrize("patch", [{}, {field: None for field in ACTIVITY_METADATA_FIELDS}])
async def test_meta_noop_reads_existing_metadata_once_without_writing(monkeypatch, patch):
    stored = {"last_active": "stored", "external_key": True}
    get_user = AsyncMock(return_value=user())
    writer = AsyncMock()
    monkeypatch.setattr(repo, "get_user", get_user)
    monkeypatch.setattr(repo, "get_user_id_mapping", AsyncMock(return_value=UnknownMappingError()))
    monkeypatch.setattr(repo, "get_raw_user_metadata", AsyncMock(return_value=stored))
    monkeypatch.setattr(repo.usermetadata_asyncio, "update_user_metadata", writer)
    assert await repo.update_user_metadata("owner", patch) == {"id": "owner", "meta": stored}
    get_user.assert_awaited_once()
    writer.assert_not_awaited()


async def test_meta_mixed_patch_strips_only_derived_activity(monkeypatch):
    monkeypatch.setattr(repo, "get_user", AsyncMock(return_value=user()))
    monkeypatch.setattr(repo, "get_user_id_mapping", AsyncMock(return_value=UnknownMappingError()))
    monkeypatch.setattr(repo, "get_raw_user_metadata", AsyncMock(return_value={}))
    writer = AsyncMock()
    monkeypatch.setattr(repo.usermetadata_asyncio, "update_user_metadata", writer)
    await repo.update_user_metadata("owner", {"last_active": None, "color": "blue"})
    writer.assert_awaited_once_with(
        "owner", {"color": "blue", "rownd_profile_authoritative_fields": ["color"]}, None
    )


@pytest.mark.parametrize("patch", [{}, {"first_name": "Updated"}])
async def test_profile_put_assembles_once_and_preserves_response_selector(monkeypatch, patch):
    monkeypatch.setattr(repo, "get_user", AsyncMock(return_value=user("sdk-id")))
    monkeypatch.setattr(repo, "get_user_id_mapping", AsyncMock(return_value=UnknownMappingError()))
    stored: JsonDict = {}
    inspect = AsyncMock(wraps=repo.inspect_linked_user_metadata)

    async def update(user_id, updates, context):
        assert user_id == "sdk-id"
        stored.update(updates)

    monkeypatch.setattr(repo, "inspect_linked_user_metadata", inspect)
    monkeypatch.setattr(repo, "get_raw_user_metadata", AsyncMock(return_value=stored))
    writer = AsyncMock(side_effect=update)
    monkeypatch.setattr(repo.usermetadata_asyncio, "update_user_metadata", writer)
    response = Response()
    await implementation.handle_update_user(
        RowndPluginConfig(), cast(Any, Request({"data": patch}, {})), cast(Any, response),
        cast(Any, SimpleNamespace(get_user_id=lambda _: "selector", get_tenant_id=lambda _: "public")), {},
    )
    assert response.status_code == 200
    assert response.body["data"]["user_id"] == "selector"
    assert response.body["data"]["first_name"] == patch.get("first_name", "")
    assert response.body["meta"]["last_active"] is None
    inspect.assert_awaited_once()
    assert writer.await_count == int(bool(patch))


@pytest.mark.parametrize(
    "scopes,reads",
    [([], 0), (["openid", "EMAIL", "phone:read", "profile.read"], 0),
     (["email"], 1), (["phone"], 1), (["profile"], 1), (["email", "phone", "profile"], 1)],
)
async def test_oauth_userinfo_reads_metadata_only_for_standard_scopes(monkeypatch, scopes, reads):
    inspect = AsyncMock(return_value={"combined_metadata": {}})
    monkeypatch.setattr(repo, "inspect_linked_user_metadata", inspect)
    info = await repo.build_rownd_oauth_user_info(
        user(), {"app_user_id": "rownd-id", "ignored": True}, scopes, {"sub": "owner"}, "public"
    )
    assert info == {"sub": "owner", "app_user_id": "rownd-id"}
    assert inspect.await_count == reads


@pytest.mark.parametrize(
    "expected,sdk_id,matches,reads,mappings",
    [
        ("selector", "sdk-id", True, 1, 0),
        ("alias", "sdk-id", True, 2, 0),
        ("forced", "forced", True, 2, 2),
        ("foreign", "foreign", False, 2, 2),
    ],
)
async def test_owner_checks_sdk_ids_before_falling_back_to_mapping(
    monkeypatch, expected, sdk_id, matches, reads, mappings,
):
    get_user = AsyncMock(side_effect=lambda selector, _: user("sdk-id" if selector == "selector" else sdk_id))
    mapping = AsyncMock(side_effect=lambda selector, _: None if selector == "foreign" else
                        GetUserIdMappingOkResult("internal", selector))
    monkeypatch.setattr(repo, "get_user", get_user)
    monkeypatch.setattr(repo, "get_primary_user_mapping", mapping)
    session = SimpleNamespace(get_user_id=lambda _: "selector", get_tenant_id=lambda _: "public")
    error = await implementation.validate_expected_profile_owner(
        cast(Any, Request({}, {})), cast(Any, session), {"rowndExpectedUserId": expected}, {}
    )
    assert (error is None) is matches
    assert get_user.await_count == reads
    assert mapping.await_count == mappings


@pytest.mark.parametrize(
    "methods,aliases,origin,lookups",
    [
        ([("guest", "guest"), ("same", "google"), ("exact", "google")], {}, "authenticated", []),
        ([("alias", "instant"), ("irrelevant", "google"), ("exact", "google")],
         {"exact": "alias"}, "instant", ["exact", "alias"]),
        ([("alias", "instant"), ("irrelevant", "google"), ("exact", "google")],
         {}, "authenticated", ["exact", "alias"]),
        ([("alias", "instant")], {"exact": "alias"}, "instant", ["exact", "alias"]),
        ([("exact", "guest")], {}, None, []),
    ],
)
async def test_session_origin_fast_path_preserves_forced_alias_precedence(
    monkeypatch, methods, aliases, origin, lookups,
):
    resolve = AsyncMock(side_effect=lambda selector, _: aliases.get(selector, selector))
    monkeypatch.setattr(repo, "freshly_resolve_sdk_user_id_to_internal", resolve)
    snapshot = SimpleNamespace(login_methods=[
        SimpleNamespace(recipe_user_id=RecipeUserId(method_id), third_party=SimpleNamespace(id=provider))
        for method_id, provider in methods
    ])
    assert await session_authentication_origin(cast(Any, snapshot), "exact", {}, {}, creating=True) == origin
    assert [call.args[0] for call in resolve.await_args_list] == lookups
