from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import jwt
from jwt.algorithms import OKPAlgorithm
import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from typing import Any, Optional, cast
from urllib.parse import parse_qs, urlparse

from supertokens_python import SupertokensConfig
from supertokens_python.asyncio import (
    create_user_id_mapping,
    get_user,
    get_user_count,
    get_user_id_mapping,
    list_users_by_account_info as supertokens_list_users_by_account_info,
)
from supertokens_python.interfaces import GetUserIdMappingOkResult, UnknownMappingError
from supertokens_python.framework.fastapi.fastapi_response import FastApiResponse
from supertokens_python.recipe.accountlinking import asyncio as accountlinking_asyncio
from supertokens_python.recipe.emailverification import (
    asyncio as emailverification_asyncio,
)
from supertokens_python.recipe.emailpassword import asyncio as emailpassword_asyncio
from supertokens_python.recipe.multitenancy import asyncio as multitenancy_asyncio
from supertokens_python.recipe.passwordless import asyncio as passwordless_asyncio
from supertokens_python.recipe.session import asyncio as session_asyncio
from supertokens_python.recipe.thirdparty import asyncio as thirdparty_asyncio
from supertokens_python.recipe.thirdparty.interfaces import ManuallyCreateOrUpdateUserOkResult
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.recipe.usermetadata import asyncio as usermetadata_asyncio
from supertokens_python.types import RecipeUserId
from supertokens_python.types.base import AccountInfoInput

import supertokens_rownd.supertokens_repository as impl
import supertokens_rownd.migration_plan as migration_plan
import supertokens_rownd.telemetry.create_telemetry_client as telemetry
import supertokens_rownd.plugin as rownd_plugin
from supertokens_rownd.constants import ROWND_JWT_CLAIMS
from supertokens_rownd.supertokens_repository import (
    build_rownd_session_claims,
    complete_pending_email_verification,
)
from supertokens_rownd.rownd_compatibility import map_rownd_user_to_supertokens
from supertokens_rownd.rownd_repository import (
    RowndClient,
    RowndTokenValidationError,
    RowndTokenValidationReason,
)
from supertokens_rownd import create_magic_link_with_confirmation_bypass
from supertokens_rownd import plugin_implementation
from supertokens_rownd.errors import (
    MigrationError,
    MigrationErrorReason,
    RowndEmailChangeError,
    RowndEmailChangeSessionsRevokedError,
    RowndPluginError,
)
from supertokens_rownd.migration import (
    MigrationDisposition,
    MigrationDispositionStatus,
    classify_migration_snapshot,
    create_rownd_identity_snapshot,
)
from supertokens_rownd.types import (
    EmailCredentialAuthorization,
    EmailCredentialReason,
    EmailCredentialState,
    MigrationStage,
    RowndPluginConfig,
)

from conftest import MockRowndClient, auth_headers, make_client, session_headers
from test_import_transport import ImportStream

pytestmark = pytest.mark.asyncio


class CapturingTelemetryClient:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.events: list[dict] = []

    async def record_event(self, event: dict) -> None:
        self.events.append(event)
        if self.fail:
            raise RuntimeError("Telemetry down")


async def wait_for_telemetry(client: CapturingTelemetryClient) -> None:
    for _ in range(100):
        if client.events:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Migration telemetry was not delivered")


def migrate_rownd_user(client, rownd_client: MockRowndClient, user_id: str, user_info: dict):
    rownd_client.user_id = user_id
    rownd_client.user_info = user_info
    return client.post(
        "/auth/plugin/rownd/migrate",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )


def assert_migration_error(
    response: Any,
    reason: str,
    status_code: int,
    retryable: bool,
    stage: MigrationStage,
) -> None:
    assert response.status_code == status_code
    body = response.json()
    expected_message = MigrationError(MigrationErrorReason(reason), stage).public_message
    assert body == {
        "status": "ERROR",
        "code": status_code,
        "reason": reason,
        "message": expected_message,
        "retryable": retryable,
        "stage": stage,
        "operationId": body["operationId"],
    }
    assert isinstance(body["message"], str) and body["message"]
    uuid.UUID(body["operationId"])


async def start_native_email_change(client, current_email: str, target_email: str):
    sign_in = await passwordless_asyncio.signinup(
        "public", current_email, None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    response = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert response.status_code == 200
    return sign_in, st_session


@pytest.mark.parametrize("path", ["/auth/plugin/rownd/migrate", "/auth/plugin/migrate-session"])
@pytest.mark.parametrize(
    "reason",
    [
        MigrationErrorReason.IDENTITY_AMBIGUOUS,
        MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER,
        MigrationErrorReason.MAPPING_CONFLICT,
        MigrationErrorReason.RAW_USER_ID_COLLISION,
        MigrationErrorReason.PRIMARY_ACCOUNT_MERGE_REQUIRED,
        MigrationErrorReason.MIGRATION_STATE_INVALID,
    ],
)
async def test_blocked_migration_aliases_return_422_without_session(
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    reason: MigrationErrorReason,
):
    from supertokens_rownd import mapped_session

    telemetry_client = CapturingTelemetryClient()
    client = make_client(
        "http://localhost:3567", rownd_client,
        plugin_config={"telemetry": {"provider": "custom", "factory": lambda: telemetry_client}},
    )
    create_session = AsyncMock()
    monkeypatch.setattr(session_asyncio, "create_new_session", create_session)
    monkeypatch.setattr(migration_plan, "read_completed_migration", AsyncMock(return_value=None))
    monkeypatch.setattr(mapped_session, "has_mapped_disconnect_policy", AsyncMock(return_value=False))
    monkeypatch.setattr(impl, "read_fresh_migration_snapshot", AsyncMock())
    monkeypatch.setattr(impl, "get_raw_user_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(
        plugin_implementation, "resolve_consolidated_token_owner", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        impl,
        "classify_migration_snapshot",
        lambda *_args: MigrationDisposition(MigrationDispositionStatus.BLOCKED, reason=reason),
    )

    response = client.post(
        path,
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    assert_migration_error(response, reason.value, 422, False, "state_inspect")
    create_session.assert_not_called()
    for header in ("st-access-token", "st-refresh-token", "front-token", "set-cookie"):
        assert header not in response.headers
    assert len(telemetry_client.events) == 1
    event = telemetry_client.events[0]
    assert event["operationId"] == response.json()["operationId"]
    assert event["operation"] == "migration"
    assert event["outcome"] == "error"
    assert event["stage"] == "state_inspect"
    assert event["httpStatus"] == 422
    assert event["retryable"] is False
    assert event["reason"] == reason.value


@pytest.mark.parametrize("path", ["/auth/plugin/rownd/migrate", "/auth/plugin/migrate-session"])
async def test_early_migration_probe_core_outage_returns_503_without_session(
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    telemetry_client = CapturingTelemetryClient()
    client = make_client(
        "http://localhost:3567", rownd_client,
        plugin_config={"telemetry": {"provider": "custom", "factory": lambda: telemetry_client}},
    )
    metadata = AsyncMock(side_effect=httpx.ConnectError("Core unavailable"))
    create_session = AsyncMock()
    fallback = AsyncMock()
    monkeypatch.setattr(usermetadata_asyncio, "get_user_metadata", metadata)
    monkeypatch.setattr(session_asyncio, "create_new_session", create_session)
    monkeypatch.setattr(impl, "migrate_rownd_user_and_create_session", fallback)

    response = client.post(
        path, headers={"Authorization": "Bearer rownd-token", **session_headers()}
    )

    assert_migration_error(response, "CORE_UNAVAILABLE", 503, True, "state_inspect")
    metadata.assert_awaited_once()
    fallback.assert_not_called()
    create_session.assert_not_called()
    for header in ("st-access-token", "st-refresh-token", "front-token", "set-cookie"):
        assert header not in response.headers
    assert len(telemetry_client.events) == 1
    event = telemetry_client.events[0]
    assert event["operationId"] == response.json()["operationId"]
    assert event["operation"] == "migration"
    assert event["outcome"] == "error"
    assert event["stage"] == "state_inspect"
    assert event["httpStatus"] == 503
    assert event["retryable"] is True
    assert event["reason"] == "CORE_UNAVAILABLE"


@pytest.mark.parametrize("path", ["/auth/plugin/rownd/migrate", "/auth/plugin/migrate-session"])
@pytest.mark.parametrize(
    ("internal_reason", "reason", "status_code", "retryable"),
    [
        (RowndTokenValidationReason.JWKS_REFRESH_SUPPRESSED, "ROWND_UNAVAILABLE", 503, True),
        (RowndTokenValidationReason.TOKEN_KID_UNKNOWN, "TOKEN_KID_UNKNOWN", 401, False),
    ],
)
async def test_jwks_miss_aliases_preserve_retry_contract_without_session(
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    internal_reason: RowndTokenValidationReason,
    reason: str,
    status_code: int,
    retryable: bool,
) -> None:
    telemetry_client = CapturingTelemetryClient()
    client = make_client(
        "http://localhost:3567", rownd_client,
        plugin_config={"telemetry": {"provider": "custom", "factory": lambda: telemetry_client}},
    )
    migrate = AsyncMock()
    monkeypatch.setattr(impl, "migrate_rownd_user_and_create_session", migrate)
    monkeypatch.setattr(
        rownd_client, "validate_token",
        AsyncMock(side_effect=RowndTokenValidationError(internal_reason)),
    )

    response = client.post(
        path, headers={"Authorization": "Bearer rownd-token", **session_headers()}
    )

    assert_migration_error(response, reason, status_code, retryable, "token_validate")
    migrate.assert_not_called()
    for header in ("st-access-token", "st-refresh-token", "front-token", "set-cookie"):
        assert header not in response.headers
    assert len(telemetry_client.events) == 1
    event = telemetry_client.events[0]
    assert event["reason"] == reason
    assert event["retryable"] is retryable
    assert event["httpStatus"] == status_code
    assert event["stage"] == "token_validate"


@pytest.mark.parametrize("path", ["/auth/plugin/rownd/migrate", "/auth/plugin/migrate-session"])
@pytest.mark.parametrize("key_id", ["\ud800", "\udfff"], ids=["high-surrogate", "low-surrogate"])
@pytest.mark.parametrize("sample", [0.0, 1.0], ids=["sampled", "not-sampled"])
async def test_surrogate_kid_aliases_return_malformed_without_session(
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    key_id: str,
    sample: float,
) -> None:
    telemetry_client = CapturingTelemetryClient()
    network_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        network_calls.append(str(request.url))
        return httpx.Response(500)

    validator = RowndClient(
        RowndPluginConfig(rownd_app_key="key", rownd_app_secret="secret"),
        transport=httpx.MockTransport(handler),
        telemetry_client=telemetry_client,
        random_value=lambda: sample,
    )
    monkeypatch.setattr(rownd_client, "validate_token", validator.validate_token)
    migrate = AsyncMock()
    create_session = AsyncMock()
    monkeypatch.setattr(impl, "migrate_rownd_user_and_create_session", migrate)
    monkeypatch.setattr(session_asyncio, "create_new_session", create_session)
    client = make_client(
        "http://localhost:3567", rownd_client,
        plugin_config={"telemetry": {"provider": "custom", "factory": lambda: telemetry_client}},
    )
    token = jwt.encode(
        {}, Ed25519PrivateKey.generate(), algorithm="EdDSA", headers={"kid": key_id},
    )
    assert token.isascii()
    response = client.post(
        path, headers={"Authorization": "Bearer %s" % token, **session_headers()},
    )

    assert_migration_error(response, "TOKEN_MALFORMED", 401, False, "token_validate")
    assert network_calls == []
    migrate.assert_not_called()
    create_session.assert_not_called()
    for header in ("st-access-token", "st-refresh-token", "front-token", "set-cookie"):
        assert header not in response.headers
    assert len(telemetry_client.events) == 1
    event = telemetry_client.events[0]
    assert event["operation"] == "migration"
    assert event["reason"] == "TOKEN_MALFORMED"
    assert event["httpStatus"] == 401


@pytest.mark.parametrize("path", ["/auth/plugin/rownd/migrate", "/auth/plugin/migrate-session"])
async def test_non_expiring_legacy_token_migrates_through_both_aliases(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    key = Ed25519PrivateKey.generate()
    jwk = json.loads(OKPAlgorithm.to_jwk(key.public_key()))
    jwk["kid"] = "legacy"
    user_id = "py-never-%s" % uuid.uuid4()
    rownd_client.user_info = {
        "data": {"user_id": user_id, "email": "%s@example.com" % user_id},
        "verified_data": {"email": True},
        "meta": {"access_token_ttl": "never"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/hub/auth/.well-known/oauth-authorization-server":
            return httpx.Response(200, json={
                "jwks_uri": "https://api.example/jwks",
                "issuer": "https://issuer.example",
            })
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [jwk]})
        if request.url.path == "/hub/app-config":
            return httpx.Response(200, json={"app": {"id": "app-id"}})
        return httpx.Response(404)

    validator = RowndClient(
        RowndPluginConfig(
            rownd_app_key="key",
            rownd_app_secret="secret",
            rownd_api_base_url="https://api.example",
        ),
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(rownd_client, "validate_token", validator.validate_token)
    token = jwt.encode(
        {
            "aud": "app:app-id",
            "iat": int(time.time()),
            "iss": "https://issuer.example",
            "https://auth.rownd.io/app_user_id": user_id,
        },
        key,
        algorithm="EdDSA",
        headers={"kid": "legacy"},
    )
    client = make_client(core_url, rownd_client)
    response = client.post(
        path, headers={"Authorization": "Bearer %s" % token, **session_headers()},
    )

    assert response.status_code == 200, response.json()
    assert response.json() == {"status": "OK"}
    assert response.headers.get("st-refresh-token")
    assert response.headers.get("front-token")
    session = await session_asyncio.get_session_without_request_response(
        response.headers["st-access-token"]
    )
    assert session is not None
    assert session.get_user_id() == user_id
    mapping = await get_user_id_mapping(user_id, "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    metadata = await usermetadata_asyncio.get_user_metadata(mapping.supertokens_user_id)
    assert metadata.metadata["rownd_migration_complete"] is True


@pytest.mark.parametrize("reference", ["Session", "UserMetadata"])
async def test_migrate_native_reference_requires_core_mapping_capability(
    core_url: str, rownd_client: MockRowndClient, reference: str,
) -> None:
    client = make_client(core_url, rownd_client)
    rownd_user_id = "mapping-reference-%s" % uuid.uuid4()
    google_id = "google-" + rownd_user_id
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email=rownd_user_id + "@example.com",
        is_verified=True,
        user_context={},
    )
    assert isinstance(provider, ManuallyCreateOrUpdateUserOkResult)
    assert provider.created_new_recipe_user
    target_id = provider.user.id
    profile = {
        "data": {"user_id": rownd_user_id, "google_id": google_id},
        "verified_data": {"google_id": True},
    }
    metadata = {"native_preferences": {"language": "en", "notifications": False}}
    native_session = None
    if reference == "Session":
        native_session = await session_asyncio.create_new_session_without_request_response(
            "public", provider.recipe_user_id, {}, {"native": True}, True,
        )
    else:
        await usermetadata_asyncio.update_user_metadata(target_id, metadata)
    original_handles = await session_asyncio.get_all_session_handles_for_user(target_id)
    assert len(original_handles) == (1 if reference == "Session" else 0)
    original_user_count = await get_user_count()

    assert isinstance(await get_user_id_mapping(target_id, "SUPERTOKENS"), UnknownMappingError)
    assert isinstance(await get_user_id_mapping(rownd_user_id, "EXTERNAL"), UnknownMappingError)

    # This SDK represents Core HTTP errors as Exception, including mapping HTTP 400.
    with pytest.raises(Exception, match=r"/recipe/userid/map'.*status code: 400") as rejected:
        await create_user_id_mapping(target_id, rownd_user_id, force=False, user_context={})
    assert "UserId is already in use in %s recipe" % reference in str(rejected.value)

    response = migrate_rownd_user(client, rownd_client, rownd_user_id, profile)

    assert isinstance(await get_user_id_mapping(target_id, "SUPERTOKENS"), UnknownMappingError)
    assert isinstance(await get_user_id_mapping(rownd_user_id, "EXTERNAL"), UnknownMappingError)
    assert await get_user_count() == original_user_count
    assert await get_user(rownd_user_id) is None
    assert await get_user(target_id) is not None
    assert set(await session_asyncio.get_all_session_handles_for_user(target_id)) == set(original_handles)
    assert await session_asyncio.get_all_session_handles_for_user(rownd_user_id) == []
    if native_session is not None:
        preserved = await session_asyncio.get_session_information(native_session.get_handle())
        assert preserved is not None
        assert preserved.user_id == target_id
        assert preserved.session_data_in_database == {"native": True}
    else:
        assert (await usermetadata_asyncio.get_user_metadata(target_id)).metadata == metadata
    for header in ("st-access-token", "st-refresh-token", "front-token", "set-cookie", "anti-csrf"):
        assert header not in response.headers
    assert_migration_error(response, "CORE_CAPABILITY_REQUIRED", 503, False, "mapping")


async def test_migrate_user_successfully(core_url: str, rownd_client: MockRowndClient):
    rownd_client.user_id = "py-migrate-user"
    rownd_client.user_info = {
        "data": {
            "user_id": "py-migrate-user",
            "email": "py-migrate-user@example.com",
            "first_name": "Ada",
        },
        "verified_data": {"email": True},
        "meta": {"created": "2026-01-01T00:00:00.000Z"},
    }
    client = make_client(core_url, rownd_client)

    res = client.post(
        "/auth/plugin/rownd/migrate",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    assert res.status_code == 200, res.json()
    assert res.json() == {"status": "OK"}
    assert res.headers.get("st-access-token")
    assert res.headers.get("st-refresh-token")
    assert res.headers.get("front-token")

    user = await get_user("py-migrate-user")
    assert user is not None
    metadata = await usermetadata_asyncio.get_user_metadata("py-migrate-user")
    assert metadata.metadata["first_name"] == "Ada"
    assert metadata.metadata["original_rownd_user"]["data"]["user_id"] == "py-migrate-user"
    mapping = await get_user_id_mapping("py-migrate-user", "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    durable_metadata = await usermetadata_asyncio.get_user_metadata(mapping.supertokens_user_id)
    assert durable_metadata.metadata["rownd_migration_complete"] is True
    session = await session_asyncio.get_session_without_request_response(
        cast(str, res.headers.get("st-access-token"))
    )
    assert session is not None


async def test_migrate_session_failure_has_stable_retryable_error(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch
):
    rownd_user_id = "py-migrate-session-failure"
    user_info = {
        "data": {"user_id": rownd_user_id, "email": "session-failure@example.com"},
        "verified_data": {"email": True},
        "meta": {"created": "2026-01-01T00:00:00.000Z"},
    }
    client = make_client(core_url, rownd_client)
    first_response = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)
    assert first_response.status_code == 200

    original_create_new_session = impl.session_asyncio.create_new_session

    async def fail_session_creation(*args: Any, **kwargs: Any) -> None:
        await original_create_new_session(*args, **kwargs)
        raise RuntimeError("private session failure")

    monkeypatch.setattr(impl.session_asyncio, "create_new_session", fail_session_creation)
    response = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)

    assert_migration_error(response, "SESSION_CREATION_FAILED", 503, True, "session_create")
    assert await get_user(rownd_user_id) is not None
    assert response.headers.get("front-token") is None
    assert response.headers.get("anti-csrf") is None
    assert response.headers.get("st-access-token") is None
    assert response.headers.get("st-refresh-token") is None
    cookies = response.headers.get("set-cookie", "")
    assert "sAccessToken=\"\"" in cookies
    assert "sRefreshToken=\"\"" in cookies


@pytest.mark.parametrize("binding_failure", ["mismatch", "inspection_error"])
async def test_migrate_session_binding_failure_revokes_and_scrubs_credentials(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    binding_failure: str,
):
    rownd_user_id = "py-migrate-session-binding-%s" % binding_failure
    user_info = {
        "data": {"user_id": rownd_user_id, "email": "%s@example.com" % rownd_user_id},
        "verified_data": {"email": True},
    }
    client = make_client(core_url, rownd_client)
    original_create_new_session = impl.session_asyncio.create_new_session
    revoked = False

    async def create_mismatched_session(*args: Any, **kwargs: Any):
        created = await original_create_new_session(*args, **kwargs)

        class MismatchedSession:
            def get_user_id(self, _context: Any) -> str:
                if binding_failure == "inspection_error":
                    raise RuntimeError("private binding inspection failure")
                return "different-user"

            def get_recipe_user_id(self, context: Any):
                return created.get_recipe_user_id(context)

            def get_tenant_id(self, context: Any) -> str:
                return created.get_tenant_id(context)

            async def revoke_session(self, context: Any) -> None:
                nonlocal revoked
                revoked = True
                await created.revoke_session(context)

        return MismatchedSession()

    monkeypatch.setattr(impl.session_asyncio, "create_new_session", create_mismatched_session)
    response = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)

    assert_migration_error(response, "SESSION_CREATION_FAILED", 503, True, "session_create")
    assert revoked is True
    assert response.headers.get("front-token") is None
    assert response.headers.get("anti-csrf") is None
    assert response.headers.get("st-access-token") is None
    assert response.headers.get("st-refresh-token") is None


async def test_migrate_missing_auth_header_returns_error(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)

    res = client.post("/auth/plugin/rownd/migrate", headers=session_headers())

    assert_migration_error(res, "TOKEN_MISSING", 401, False, "request_parse")


async def test_migrate_rownd_validation_error_returns_error(
    core_url: str, rownd_client: MockRowndClient
):
    rownd_client.validate_error = RowndPluginError("Invalid token")
    client = make_client(core_url, rownd_client)

    res = client.post(
        "/auth/plugin/rownd/migrate",
        headers={"Authorization": "Bearer bad-token", **session_headers()},
    )

    assert_migration_error(res, "INTERNAL_ERROR", 500, True, "token_validate")


async def test_migrate_rownd_fetch_error_returns_error(
    core_url: str, rownd_client: MockRowndClient
):
    rownd_client.user_id = "py-fetch-fail-user"
    rownd_client.fetch_error = RuntimeError("Fetch failed")
    client = make_client(core_url, rownd_client)

    res = client.post(
        "/auth/plugin/rownd/migrate",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    assert_migration_error(res, "ROWND_UNAVAILABLE", 503, True, "rownd_profile_fetch")


async def test_migrate_missing_rownd_user_returns_auth_error(
    core_url: str, rownd_client: MockRowndClient
):
    rownd_client.user_id = "py-missing-rownd-user"
    rownd_client.user_info = None
    client = make_client(core_url, rownd_client)

    res = client.post(
        "/auth/plugin/rownd/migrate",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    assert_migration_error(res, "ROWND_USER_NOT_FOUND", 401, False, "rownd_profile_fetch")
    assert res.headers.get("st-access-token") is None
    assert await get_user("py-missing-rownd-user") is None


async def test_root_import_primary_conflict_does_not_retry_as_nonprimary(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_client(core_url, rownd_client)
    user_id = "primary-conflict-" + str(uuid.uuid4())
    email = user_id + "@example.com"
    owner = await thirdparty_asyncio.manually_create_or_update_user(
        "public", "apple", user_id, email, True, user_context={},
    )
    assert isinstance(owner, ManuallyCreateOrUpdateUserOkResult)
    primary = await accountlinking_asyncio.create_primary_user(owner.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"
    count_before = await get_user_count()
    profile = {"data": {"user_id": user_id, "email": email}, "verified_data": {"email": True}}
    payload = impl._build_online_migration_import(impl.FreshMigrationSource(
        cast(Any, profile), create_rownd_identity_snapshot(cast(Any, profile), "public")
    ))
    original_send = httpx.AsyncClient.send
    import_errors: list[str] = []

    async def send(self, request: httpx.Request, *args, **kwargs):
        response = await original_send(self, request, *args, **kwargs)
        if request.url.path == "/bulk-import/import":
            methods = json.loads(request.content)["loginMethods"]
            assert [method.get("isPrimary") for method in methods] == [True]
            assert response.status_code == 400
            await response.aread()
            import_errors.append(response.text)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    with pytest.raises(impl._BulkImportError, match="Bulk import failed with status 400"):
        await impl.import_user(payload, SupertokensConfig(core_url), {})
    assert len(import_errors) == 1
    assert "E027:" in import_errors[0]
    assert await get_user(user_id) is None
    assert await get_user_count() == count_before
    unchanged = await get_user(owner.user.id)
    assert unchanged is not None and unchanged.is_primary_user
    assert len(unchanged.login_methods) == 1


async def test_migrate_bulk_import_500_returns_error(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch
):
    async def send(self, request: httpx.Request, *args, **kwargs):
        if request.url.path == "/bulk-import/import":
            return httpx.Response(500, text="Internal Server Error")
        return await original_send(self, request, *args, **kwargs)

    original_send = httpx.AsyncClient.send
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    client = make_client(core_url, rownd_client)

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-import-fail-user",
        {
            "data": {
                "user_id": "py-import-fail-user",
                "email": "import-fail@example.com",
            },
            "verified_data": {"email": True},
        },
    )

    assert_migration_error(res, "CORE_UNAVAILABLE", 503, True, "state_inspect")


async def test_migrate_bulk_import_mixed_errors_returns_error(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch
):
    async def send(self, request: httpx.Request, *args, **kwargs):
        if request.url.path == "/bulk-import/import":
            return httpx.Response(
                400,
                json={"errors": ["E006: duplicate identity", "E007: invalid user"]},
            )
        return await original_send(self, request, *args, **kwargs)

    original_send = httpx.AsyncClient.send
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    client = make_client(core_url, rownd_client)

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-import-mixed-error-user",
        {
            "data": {
                "user_id": "py-import-mixed-error-user",
                "email": "import-mixed-error@example.com",
            },
            "verified_data": {"email": True},
        },
    )

    assert_migration_error(res, "MIGRATION_INCOMPLETE", 503, True, "state_inspect")
    assert res.headers.get("st-access-token") is None


async def test_migrate_bulk_import_malformed_json_returns_error(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch
):
    async def send(self, request: httpx.Request, *args, **kwargs):
        if request.url.path == "/bulk-import/import":
            return httpx.Response(200, content=b"not-json")
        return await original_send(self, request, *args, **kwargs)

    original_send = httpx.AsyncClient.send
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    client = make_client(core_url, rownd_client)

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-import-malformed-user",
        {
            "data": {
                "user_id": "py-import-malformed-user",
                "email": "malformed@example.com",
            },
            "verified_data": {"email": True},
        },
    )

    assert_migration_error(res, "MIGRATION_INCOMPLETE", 503, True, "state_inspect")


async def test_migrate_bulk_import_missing_user_returns_error(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch
):
    async def send(self, request: httpx.Request, *args, **kwargs):
        if request.url.path == "/bulk-import/import":
            return httpx.Response(200, json={"status": "OK"})
        return await original_send(self, request, *args, **kwargs)

    original_send = httpx.AsyncClient.send
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    client = make_client(core_url, rownd_client)

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-import-missing-user",
        {
            "data": {
                "user_id": "py-import-missing-user",
                "email": "missing-user@example.com",
            },
            "verified_data": {"email": True},
        },
    )

    assert_migration_error(res, "MIGRATION_INCOMPLETE", 503, True, "state_inspect")


@pytest.mark.parametrize(("committed", "failure", "inspection_available"), [
    (False, "timeout", True), (True, "timeout", True),
    (False, "slow", True), (True, "slow", True),
    (False, "oversize", True), (True, "oversize", True),
    (True, "response-loss", True), (True, "response-loss", False),
])
async def test_bulk_import_transport_uncertainty_requires_fresh_inspection(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch,
    committed: bool, failure: str, inspection_available: bool,
) -> None:
    client = make_client(core_url, rownd_client)
    rownd_user_id = "import-transport-" + str(uuid.uuid4())
    initial_count = await get_user_count()
    original_send = httpx.AsyncClient.send
    events: list[str] = []
    streams: list[ImportStream] = []
    monkeypatch.setattr(impl, "_BULK_IMPORT_TOTAL_TIMEOUT_SECONDS", 1.0, raising=False)
    monkeypatch.setattr(impl, "_BULK_IMPORT_MAX_RESPONSE_BYTES", 4096, raising=False)

    async def send(self, request: httpx.Request, *args, **kwargs):
        if request.url.path != "/bulk-import/import":
            if request.method == "GET" and "import" in events:
                if not inspection_available:
                    raise httpx.ReadTimeout("private inspection failure", request=request)
                result = await original_send(self, request, *args, **kwargs)
                events.append("inspect")
                return result
            return await original_send(self, request, *args, **kwargs)
        if "import" in events:
            assert events[-1] == "inspect", "Never repeat an uncertain write without readback"
        events.append("import")
        if committed:
            result = await original_send(self, request, *args, **{**kwargs, "stream": False})
            assert result.status_code == 200, result.text
            assert result.json()["status"] == "OK", result.text
        if failure == "timeout":
            raise httpx.ReadTimeout("private import timeout", request=request)
        if failure == "response-loss":
            raise httpx.RemoteProtocolError("private lost response", request=request)
        stream = (
            ImportStream([b" "] * 20 + [b'{"status":"OK","user":{"id":"private"}}'], 0.1)
            if failure == "slow" else ImportStream([b"x" * 4097] * 2)
        )
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    response = migrate_rownd_user(client, rownd_client, rownd_user_id, {
        "data": {"user_id": rownd_user_id, "email": rownd_user_id + "@example.com"},
        "verified_data": {"email": True},
    })
    monkeypatch.setattr(httpx.AsyncClient, "send", original_send)

    assert events.count("import") == (1 if committed else 2)
    assert all(stream.closed and stream.reads < len(stream.chunks) for stream in streams)
    assert await get_user_count() == initial_count + int(committed)
    if committed and inspection_available:
        assert response.status_code == 200, response.text
        assert response.json() == {"status": "OK"}
        session = await session_asyncio.get_session_without_request_response(
            response.headers["st-access-token"],
        )
        assert session is not None and session.get_user_id() == rownd_user_id
        user = await get_user(rownd_user_id)
        assert user is not None and len(user.login_methods) == 1
        mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL")
        assert isinstance(mapping, GetUserIdMappingOkResult)
        metadata = await usermetadata_asyncio.get_user_metadata(mapping.supertokens_user_id)
        assert metadata.metadata["rownd_migration_complete"] is True
    else:
        reason = "MIGRATION_INCOMPLETE" if failure == "oversize" else "CORE_UNAVAILABLE"
        assert_migration_error(response, reason, 503, True, "state_inspect")
        assert "private" not in response.text
        for header in ("st-access-token", "st-refresh-token", "front-token", "set-cookie"):
            assert header not in response.headers
        assert await session_asyncio.get_all_session_handles_for_user(rownd_user_id) == []


@pytest.mark.parametrize("kind", [
    "email", "phone_number", "google_id", "apple_id", "guest", "instant", "filtered_phone",
])
async def test_singleton_root_import_is_primary_before_recovery(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    client = make_client(core_url, rownd_client)
    user_id = "singleton-" + str(uuid.uuid4())
    data: dict[str, Any] = {"user_id": user_id}
    if kind in {"email", "filtered_phone"}:
        data["email"] = user_id + "@example.com"
    elif kind in {"google_id", "apple_id"}:
        data[kind] = user_id
    if kind in {"phone_number", "filtered_phone"}:
        data["phone_number"] = "+1555%07d" % (uuid.uuid4().int % 10000000)
    original_import = impl.import_user
    imported_ids: list[str] = []

    async def inspect_import(payload, *args):
        assert [method.get("isPrimary", False) for method in payload["loginMethods"]] == [True]
        imported = await original_import(payload, *args)
        imported_id = imported["id"]
        assert isinstance(imported_id, str)
        imported_ids.append(imported_id)
        user = await get_user(imported_id)
        assert user is not None and user.is_primary_user
        assert len(user.login_methods) == 1
        return imported

    make_primary = AsyncMock(wraps=impl.ensure_primary_user)
    monkeypatch.setattr(impl, "import_user", inspect_import)
    monkeypatch.setattr(impl, "ensure_primary_user", make_primary)
    response = migrate_rownd_user(client, rownd_client, user_id, {
        "data": data, "auth_level": kind if kind in {"guest", "instant"} else "verified",
        "verified_data": {"phone_number": kind == "phone_number"},
    })
    assert response.status_code == 200, response.text
    assert response.headers.get("st-access-token")
    assert len(imported_ids) == 1
    make_primary.assert_not_called()
    user = await get_user(user_id)
    assert user is not None and user.is_primary_user
    if kind == "filtered_phone":
        assert user.login_methods[0].email == data["email"]
        assert user.login_methods[0].phone_number is None


async def test_migrate_phone_user_successfully(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-phone-user",
        {
            "data": {"user_id": "py-phone-user", "phone_number": "+1234567890"},
            "verified_data": {"phone_number": True},
        },
    )

    assert res.status_code == 200
    assert res.json() == {"status": "OK"}
    user = await get_user("py-phone-user")
    assert user is not None
    assert user.login_methods[0].phone_number == "+1234567890"


@pytest.mark.parametrize("field", ["google_id", "apple_id", "phone_number"])
@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize("verified", [False, True])
async def test_migrate_padded_verified_identity_converges(
    core_url: str, rownd_client: MockRowndClient, field: str, repair: bool, verified: bool,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client)
    user_id = "padded-" + str(uuid.uuid4())
    value = (
        "+1555%07d" % (uuid.uuid4().int % 10000000)
        if field == "phone_number"
        else "provider-" + user_id
    )
    profile: dict[str, Any] = {
        "data": {"user_id": user_id, field: "  " + value + "  "},
        "verified_data": {field: " " + value + " "} if verified else {},
        "meta": {"custom": "retained"},
    }
    target_id = None
    if repair:
        # Establish an exact mapping before adding the previously missing identity.
        seed = {
            "data": {"user_id": user_id, "email": user_id + "@example.com"},
            "verified_data": {"email": True},
        }
        assert migrate_rownd_user(client, rownd_client, user_id, seed).status_code == 200
        mapping = await get_user_id_mapping(user_id, "EXTERNAL")
        assert isinstance(mapping, GetUserIdMappingOkResult)
        target_id = mapping.supertokens_user_id
        profile["data"]["email"] = seed["data"]["email"]
        profile["verified_data"]["email"] = True
    original = deepcopy(profile)
    if target_id is not None:
        # Model a partial migration: original metadata persisted, identity method missing.
        await usermetadata_asyncio.update_user_metadata(
            target_id, {"original_rownd_user": original}
        )
    snapshot = create_rownd_identity_snapshot(cast(Any, profile), "public")
    before = classify_migration_snapshot(await impl.read_fresh_migration_snapshot(snapshot, {}))
    excluded_phone = field == "phone_number" and not verified
    if not (excluded_phone and repair):
        assert before.status is MigrationDispositionStatus.REPAIRABLE
        assert any(
            mutation.type == ("CREATE_IDENTITY" if repair else "IMPORT_USER")
            for mutation in before.mutations
        )

    original_import = impl.import_user

    async def inspect_import(payload, *args):
        methods = payload["loginMethods"]
        if repair:
            assert "externalUserId" not in payload
            assert all("isPrimary" not in method for method in methods)
        else:
            assert [method.get("isPrimary", False) for method in methods] == [True]
        imported = await original_import(payload, *args)
        imported_id = imported["id"]
        assert isinstance(imported_id, str)
        standalone = await get_user(imported_id)
        assert standalone is not None and standalone.is_primary_user is (not repair)
        return imported

    monkeypatch.setattr(impl, "import_user", inspect_import)
    response = migrate_rownd_user(client, rownd_client, user_id, profile)
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "OK"}
    assert response.headers.get("st-access-token")
    durable = await impl.read_fresh_migration_snapshot(snapshot, {})
    disposition = classify_migration_snapshot(durable)
    assert disposition.status is MigrationDispositionStatus.COMPLETE
    assert disposition.target is not None
    if target_id is not None:
        assert disposition.target.user_id == target_id
    user = await get_user(user_id)
    assert user is not None
    assert len(user.login_methods) == (2 if repair and not excluded_phone else 1)
    if excluded_phone:
        assert all(method.phone_number is None for method in user.login_methods)
    elif field == "phone_number":
        assert any(method.phone_number == value and method.verified for method in user.login_methods)
    else:
        method = next(method for method in user.login_methods if method.third_party is not None)
        assert method.third_party is not None
        assert method.third_party.id == field.removesuffix("_id")
        assert method.third_party.user_id == value
        assert method.email == impl.rownd_compatibility.build_supertokens_fake_email(
            value, field.removesuffix("_id")
        )
        assert not method.verified
    metadata = await impl.get_user_metadata(user_id)
    assert metadata["original_rownd_user"] == original
    assert profile == original
    assert migrate_rownd_user(client, rownd_client, user_id, profile).status_code == 200
    repeated = await get_user(user_id)
    assert repeated is not None
    assert {m.recipe_user_id.get_as_string() for m in repeated.login_methods} == {
        m.recipe_user_id.get_as_string() for m in user.login_methods
    }


@pytest.mark.parametrize("mode", ["standalone", "mixed", "phone", "repair", "interrupted_repair"])
@pytest.mark.parametrize("evidence", ["missing", "matching", "stale"])
async def test_migrate_email_eligibility_and_verification_converge_independently(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch,
    mode: str, evidence: str,
) -> None:
    client = make_client(
        core_url, rownd_client, enable_email_verification=True,
        plugin_config={"email_change": {"retirement_mode": "guard"}},
    )
    user_id = "eligibility-" + str(uuid.uuid4())
    email = user_id + "@example.com"
    old_email = "old-" + email
    profile: dict[str, Any] = {
        "data": {"user_id": user_id, "email": " " + email.upper() + " "},
    }
    if evidence != "missing":
        profile["verified_data"] = {"email": email if evidence == "matching" else old_email}
    if mode == "mixed":
        profile["data"]["google_id"] = "google-" + user_id
    if mode == "phone":
        profile["data"]["phone_number"] = "+1555%07d" % (uuid.uuid4().int % 10000000)
        profile.setdefault("verified_data", {})["phone_number"] = True
    if "repair" in mode:
        assert migrate_rownd_user(client, rownd_client, user_id, {
            "data": {"user_id": user_id, "email": old_email},
            "verified_data": {"email": old_email},
        }).status_code == 200

    verify = AsyncMock(wraps=impl._verify_migration_email)
    monkeypatch.setattr(impl, "_verify_migration_email", verify)
    original_import = impl.import_user
    interrupted = False

    async def import_with_response_loss(payload, *args):
        nonlocal interrupted
        result = await original_import(payload, *args)
        if mode == "interrupted_repair" and not interrupted:
            interrupted = True
            raise MigrationError(MigrationErrorReason.CORE_UNAVAILABLE, "bulk_import")
        return result

    monkeypatch.setattr(impl, "import_user", import_with_response_loss)
    response = migrate_rownd_user(client, rownd_client, user_id, profile)
    assert response.status_code == 200, response.text
    snapshot = create_rownd_identity_snapshot(cast(Any, profile), "public")
    state = await impl.read_fresh_migration_snapshot(snapshot, {})
    result = classify_migration_snapshot(state)
    assert result.status is MigrationDispositionStatus.COMPLETE
    assert result.mutations == ()
    assert result.target is not None
    user = await get_user(user_id)
    assert user is not None
    email_method = next(method for method in user.login_methods if method.email == email)
    # The validated Rownd JWT authorizes its current profile email independently
    # of the historical verified_data marker.
    assert email_method.verified is True
    if "repair" in mode:
        assert next(method for method in user.login_methods if method.email == old_email).verified
    if mode == "mixed":
        provider = next(method for method in user.login_methods if method.third_party is not None)
        assert provider.third_party is not None and provider.third_party.id == "google"
        assert provider.verified is False
    metadata = await impl.get_user_metadata(user_id)
    assert metadata["rownd_migration_complete"] is True
    assert cast(dict, metadata["rownd_email_recipe_user_ids"])["public"] == (
        email_method.recipe_user_id.get_as_string()
    )
    durable_metadata = await impl.get_raw_user_metadata(state.metadata_source_user_ids[result.target.user_id])
    assert durable_metadata["original_rownd_user"] == profile
    assert metadata["original_rownd_user"] == profile
    session = await session_asyncio.get_session_without_request_response(response.headers["st-access-token"])
    assert session is not None and session.get_user_id() == user_id
    assert session.get_recipe_user_id().get_as_string() == email_method.recipe_user_id.get_as_string()
    assert session.get_access_token_payload()["st-ev"]["v"] is True
    if mode in {"standalone", "mixed"}:
        assert session.get_access_token_payload()["auth_level"] == "verified"
        assert session.get_access_token_payload()["is_verified_user"] is True
    projected = client.get("/auth/plugin/rownd/user", headers=auth_headers(response.headers["st-access-token"]))
    assert projected.status_code == 200, projected.text
    assert projected.json()["data"]["email"] == email
    assert projected.json()["verified_data"].get("email") == email
    claims = impl.rownd_compatibility.build_standard_oauth_claims(user, ["email"], metadata, "public")
    assert claims["email_verified"] is True
    if evidence != "matching":
        verify.assert_not_awaited()
    assert migrate_rownd_user(client, rownd_client, user_id, profile).status_code == 200
    repeated = await get_user(user_id)
    assert repeated is not None
    assert {m.recipe_user_id.get_as_string() for m in repeated.login_methods} == {
        m.recipe_user_id.get_as_string() for m in user.login_methods
    }
    challenge = await passwordless_asyncio.create_code("public", email=email)
    authorization = await impl.authorize_passwordless_email("public", email, {})
    assert authorization.allowed, authorization
    consumed = client.post(
        "/auth/signinup/code/consume",
        headers={"rid": "passwordless", **session_headers()},
        json={"preAuthSessionId": challenge.pre_auth_session_id, "linkCode": challenge.link_code},
    )
    assert consumed.status_code == 200, consumed.text
    assert consumed.json()["status"] == "OK", consumed.text
    signed_in = await session_asyncio.get_session_without_request_response(consumed.headers["st-access-token"])
    assert signed_in is not None and signed_in.get_user_id() == user_id
    assert signed_in.get_recipe_user_id().get_as_string() == email_method.recipe_user_id.get_as_string()
    after_challenge = await get_user(user_id)
    assert after_challenge is not None
    assert {method.recipe_user_id.get_as_string() for method in after_challenge.login_methods} == {
        method.recipe_user_id.get_as_string() for method in user.login_methods
    }


@pytest.mark.parametrize("verified", [False, True])
async def test_provider_creation_race_preserves_existing_verified_core_email(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch,
    verified: bool,
) -> None:
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    user_id = "provider-race-" + str(uuid.uuid4())
    provider_email = "provider-" + user_id + "@example.com"
    profile = {
        "data": {"user_id": user_id, "email": user_id + "@example.com"},
        "verified_data": {"email": True},
    }
    assert migrate_rownd_user(client, rownd_client, user_id, profile).status_code == 200
    profile["data"]["google_id"] = user_id
    profile["verified_data"]["google_id"] = verified
    original_import = impl.import_user
    raced = None

    async def import_after_native_creation(payload, *args):
        nonlocal raced
        assert raced is None
        raced = await thirdparty_asyncio.manually_create_or_update_user(
            "public", "google", user_id, provider_email, True, user_context={},
        )
        assert isinstance(raced, ManuallyCreateOrUpdateUserOkResult)
        return await original_import(payload, *args)

    monkeypatch.setattr(impl, "import_user", import_after_native_creation)
    response = migrate_rownd_user(client, rownd_client, user_id, profile)
    assert raced is not None
    if not verified:
        assert_migration_error(response, "IDENTITY_OWNED_BY_ANOTHER_USER", 422, False, "state_inspect")
        unchanged = await get_user(cast(Any, raced).user.id)
        assert unchanged is not None and len(unchanged.login_methods) == 1
        assert unchanged.login_methods[0].email == provider_email
        assert unchanged.login_methods[0].verified is True
        return
    assert response.status_code == 200, response.text
    user = await get_user(user_id)
    assert user is not None and len(user.login_methods) == 2
    provider = next(method for method in user.login_methods if method.third_party is not None)
    assert provider.email == provider_email
    assert provider.verified is True


@pytest.mark.parametrize("provider", ["google", "apple"])
@pytest.mark.parametrize("evidence", ["missing", "false"])
@pytest.mark.parametrize("authority", ["none", "mapped", "raw"])
async def test_markerless_native_provider_collision_has_no_writes(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch,
    provider: str, evidence: str, authority: str,
) -> None:
    client = make_client(core_url, rownd_client)
    subject = "native-" + str(uuid.uuid4())
    native = await thirdparty_asyncio.manually_create_or_update_user(
        "public", provider, subject, subject + "@example.com", True,
    )
    assert isinstance(native, ManuallyCreateOrUpdateUserOkResult)
    user_id = native.user.id if authority == "raw" else "rownd-" + subject
    profile: dict[str, Any] = {"data": {"user_id": user_id, provider + "_id": subject}}
    if evidence == "false":
        profile["verified_data"] = {provider + "_id": False}
    if authority == "mapped":
        email = user_id + "@example.com"
        assert migrate_rownd_user(client, rownd_client, user_id, {
            "data": {"user_id": user_id, "email": email}, "verified_data": {"email": True},
        }).status_code == 200
        profile["data"]["email"] = email
        profile.setdefault("verified_data", {})["email"] = True
    count = await get_user_count()
    writes = []
    original_send = httpx.AsyncClient.send
    async def send(self, request, *args, **kwargs):
        if request.url.port == httpx.URL(core_url).port and request.method != "GET":
            writes.append((request.method, request.url.path))
        return await original_send(self, request, *args, **kwargs)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    response = migrate_rownd_user(client, rownd_client, user_id, profile)
    assert_migration_error(
        response, "RAW_USER_ID_COLLISION" if authority == "raw" else "IDENTITY_OWNED_BY_ANOTHER_USER",
        422, False, "state_inspect",
    )
    assert writes == []
    assert await get_user_count() == count
    for header in ("st-access-token", "st-refresh-token", "front-token", "set-cookie"):
        assert header not in response.headers


@pytest.mark.parametrize("provider", ["google", "apple"])
async def test_markerless_provider_created_for_same_rownd_user_recovers_interrupted_link(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    client = make_client(core_url, rownd_client)
    user_id = "provider-recovery-" + str(uuid.uuid4())
    profile = {
        "data": {"user_id": user_id, "email": user_id + "@example.com"},
        "verified_data": {"email": True},
    }
    assert migrate_rownd_user(client, rownd_client, user_id, profile).status_code == 200
    profile["data"][provider + "_id"] = user_id
    original_import = impl.import_user
    calls = 0
    async def lose_response(payload, *args):
        nonlocal calls
        calls += 1
        await original_import(payload, *args)
        raise MigrationError(MigrationErrorReason.CORE_UNAVAILABLE, "bulk_import")
    monkeypatch.setattr(impl, "import_user", lose_response)
    response = migrate_rownd_user(client, rownd_client, user_id, profile)
    assert response.status_code == 200, response.text
    assert calls == 1
    user = await get_user(user_id)
    assert user is not None and len(user.login_methods) == 2
    assert classify_migration_snapshot(await impl.read_fresh_migration_snapshot(
        create_rownd_identity_snapshot(cast(Any, profile), "public"), {},
    )).status is MigrationDispositionStatus.COMPLETE


@pytest.mark.parametrize("provider", ["google", "apple"])
async def test_native_provider_signin_heals_markerless_import_without_email_verification(
    core_url: str, rownd_client: MockRowndClient, provider: str,
) -> None:
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    user_id = "native-provider-" + str(uuid.uuid4())
    profile = {"data": {"user_id": user_id, provider + "_id": user_id}}
    response = migrate_rownd_user(client, rownd_client, user_id, profile)
    assert response.status_code == 200, response.text
    initial = await session_asyncio.get_session_without_request_response(response.headers["st-access-token"])
    assert initial is not None and initial.get_access_token_payload()["auth_level"] == "unverified"
    before = await get_user(user_id)
    assert before is not None
    native_email = user_id + "@example.com"
    # This trusted SDK boundary receives the identity/email asserted by the native provider.
    authenticated = await thirdparty_asyncio.manually_create_or_update_user(
        "public", provider, user_id, native_email, False,
    )
    assert isinstance(authenticated, ManuallyCreateOrUpdateUserOkResult)
    assert not authenticated.created_new_recipe_user
    assert authenticated.recipe_user_id.get_as_string() == before.login_methods[0].recipe_user_id.get_as_string()
    current = await get_user(user_id)
    assert current is not None and current.login_methods[0].email == native_email
    assert current.login_methods[0].verified is False
    native_session = await session_asyncio.create_new_session_without_request_response(
        "public", authenticated.recipe_user_id, {}, {}, True,
    )
    payload = native_session.get_access_token_payload()
    assert payload["auth_level"] == "verified" and payload["is_verified_user"] is True
    assert payload["st-ev"]["v"] is False
    projected = await impl.get_rownd_compat_user(user_id)
    assert cast(dict, projected["verified_data"])[provider + "_id"] == user_id
    assert projected["auth_level"] == "verified"
    assert (await impl.get_user_metadata(user_id))["original_rownd_user"] == profile


async def test_migrate_guest_user_successfully(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-rownd-guest-user",
        {
            "data": {"user_id": "py-rownd-guest-user"},
            "verified_data": {},
            "auth_level": "guest",
        },
    )

    assert res.status_code == 200
    access_token = res.headers.get("st-access-token")
    assert access_token is not None
    user = await get_user("py-rownd-guest-user")
    assert user is not None
    assert user.login_methods[0].recipe_id == "thirdparty"
    assert user.login_methods[0].third_party is not None
    assert user.login_methods[0].third_party.id == "guest"

    user_res = client.get("/auth/plugin/rownd/user", headers=auth_headers(access_token))
    assert user_res.status_code == 200
    assert user_res.json()["auth_level"] == "guest"


async def test_migrate_google_user_successfully(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-google-user",
        {
            "data": {
                "user_id": "py-google-user",
                "google_id": "google-123",
                "email": "google-user@example.com",
            },
            "verified_data": {"google_id": True},
        },
    )

    assert res.status_code == 200
    assert res.json() == {"status": "OK"}
    user = await get_user("py-google-user")
    assert user is not None
    assert len(user.login_methods) == 2
    thirdparty_method = next(method for method in user.login_methods if method.recipe_id == "thirdparty")
    assert thirdparty_method.third_party is not None
    assert thirdparty_method.third_party.id == "google"
    assert thirdparty_method.email is not None
    assert thirdparty_method.email.endswith("@stfakeemail.supertokens.com")
    assert thirdparty_method.verified is False
    email_method = next(method for method in user.login_methods if method.recipe_id == "passwordless")
    assert email_method.email == "google-user@example.com"
    assert email_method.verified is True


async def test_jwt_current_email_links_existing_owner_without_duplicate(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    email = "migration-unverified-collision@example.com"
    owner = await passwordless_asyncio.signinup("public", email, None, None, {})

    res = migrate_rownd_user(
        client,
        rownd_client,
        "migration-unverified-collision",
        {
            "data": {
                "user_id": "migration-unverified-collision",
                "google_id": "migration-unverified-google",
                "email": email,
            },
            "verified_data": {"google_id": True},
        },
    )

    assert res.status_code == 200, res.text
    assert res.headers.get("st-access-token")
    mapping = await get_user_id_mapping("migration-unverified-collision", "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    assert mapping.supertokens_user_id == owner.user.id
    migrated_user = await get_user("migration-unverified-collision")
    assert migrated_user is not None
    unchanged = await get_user(owner.user.id)
    assert unchanged is not None and len(unchanged.login_methods) == 2
    google_owners = await supertokens_list_users_by_account_info(
        "public",
        AccountInfoInput(third_party=ThirdPartyInfo("migration-unverified-google", "google")),
        False,
        {},
    )
    assert len(google_owners) == 1 and google_owners[0].id == migrated_user.id


async def test_migrate_reconciles_cross_recipe_primary_email_owner(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    rownd_user_id = "migration-cross-recipe-owner"
    apple_id = "migration-cross-recipe-owner-apple"
    google_id = "migration-cross-recipe-owner-google"
    email = "migration-cross-recipe-owner@example.com"
    apple = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="apple",
        third_party_user_id=apple_id,
        email=email,
        is_verified=True,
        user_context={},
    )
    apple = cast(Any, apple)
    primary = await accountlinking_asyncio.create_primary_user(apple.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"

    bulk_import_calls: list[str] = []
    original_send = httpx.AsyncClient.send

    async def send(self, request: httpx.Request, *args, **kwargs):
        if request.url.path == "/bulk-import/import":
            bulk_import_calls.append(str(request.url))
        return await original_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    user_info = {
        "auth_level": "verified",
        "data": {
            "user_id": rownd_user_id,
            "google_id": google_id,
            "email": email,
        },
        "verified_data": {"google_id": True, "email": True},
    }

    res = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)

    assert_migration_error(res, "IDENTITY_OWNED_BY_ANOTHER_USER", 422, False, "state_inspect")
    assert res.headers.get("st-access-token") is None
    unchanged = await get_user(apple.user.id)
    assert unchanged is not None
    assert len(unchanged.login_methods) == 1
    assert bulk_import_calls == []


@pytest.mark.parametrize(
    "incoming_verified, existing_verified",
    [(False, True), (True, False)],
)
async def test_migrate_fails_closed_for_cross_recipe_owner_without_mutual_verification(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    incoming_verified: bool,
    existing_verified: bool,
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    suffix = "incoming" if not incoming_verified else "existing"
    rownd_user_id = "migration-cross-recipe-unverified-%s" % suffix
    apple_id = "%s-apple" % rownd_user_id
    google_id = "%s-google" % rownd_user_id
    email = "%s@example.com" % rownd_user_id
    apple = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="apple",
        third_party_user_id=apple_id,
        email=email,
        is_verified=existing_verified,
        user_context={},
    )
    apple = cast(Any, apple)
    primary = await accountlinking_asyncio.create_primary_user(apple.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"

    bulk_import_calls: list[str] = []
    original_send = httpx.AsyncClient.send

    async def send(self, request: httpx.Request, *args, **kwargs):
        if request.url.path == "/bulk-import/import":
            bulk_import_calls.append(str(request.url))
        return await original_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "auth_level": "verified",
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "email": email,
            },
            "verified_data": {"google_id": True, "email": incoming_verified},
        },
    )

    assert_migration_error(res, "IDENTITY_OWNED_BY_ANOTHER_USER", 422, False, "state_inspect")
    assert res.headers.get("st-access-token") is None
    assert await get_user(rownd_user_id) is None
    unchanged_owner = await get_user(apple.user.id)
    assert unchanged_owner is not None
    assert unchanged_owner.is_primary_user is True
    assert len(unchanged_owner.login_methods) == 1
    email_owners = await supertokens_list_users_by_account_info(
        "public", AccountInfoInput(email=email), False, {}
    )
    assert len(email_owners) == 1
    provider_owners = await supertokens_list_users_by_account_info(
        "public",
        AccountInfoInput(third_party=ThirdPartyInfo(google_id, "google")),
        False,
        {},
    )
    assert len(provider_owners) == 0
    assert len(bulk_import_calls) == 0


async def test_migrate_links_existing_provider_and_verified_email_owner(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    rownd_user_id = "migration-verified-email-owners"
    google_id = "migration-verified-email-owners-google"
    email = "migration-verified-email-owners@example.com"
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="provider-verified-email-owners@example.com",
        is_verified=True,
        user_context={},
    )
    provider = cast(Any, provider)
    passwordless = await passwordless_asyncio.signinup("public", email, None, None, {})
    assert provider.user.id != passwordless.user.id

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "auth_level": "verified",
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "email": email,
            },
            "verified_data": {"google_id": True, "email": True},
        },
    )

    assert res.status_code == 200
    assert res.json() == {"status": "OK"}
    access_token = res.headers.get("st-access-token")
    assert access_token is not None
    session = await session_asyncio.get_session_without_request_response(access_token)
    assert session is not None
    assert session.get_user_id() == rownd_user_id
    mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert getattr(mapping, "supertokens_user_id", None) == provider.user.id

    migrated_user = await get_user(rownd_user_id)
    assert migrated_user is not None
    assert migrated_user.is_primary_user is True
    assert len(migrated_user.login_methods) == 2
    thirdparty_method = next(
        method for method in migrated_user.login_methods if method.recipe_id == "thirdparty"
    )
    passwordless_method = next(
        method for method in migrated_user.login_methods if method.recipe_id == "passwordless"
    )
    assert thirdparty_method.recipe_user_id.get_as_string() == rownd_user_id
    assert thirdparty_method.third_party is not None
    assert thirdparty_method.third_party.id == "google"
    assert thirdparty_method.third_party.user_id == google_id
    assert passwordless_method.recipe_user_id.get_as_string() == (
        passwordless.recipe_user_id.get_as_string()
    )
    assert passwordless_method.email == email
    assert passwordless_method.verified is True
    provider_owners = await supertokens_list_users_by_account_info(
        "public",
        AccountInfoInput(third_party=ThirdPartyInfo(google_id, "google")),
        False,
        {},
    )
    email_owners = await supertokens_list_users_by_account_info(
        "public", AccountInfoInput(email=email), False, {}
    )
    assert len(provider_owners) == 1
    assert len(email_owners) == 1


async def test_migrate_blocks_distinct_verified_passwordless_owners_without_mutation(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"schema": {"phone_number": {"type": "string"}}},
    )
    rownd_user_id = "migration-ambiguous-passwordless-owners"
    email = "migration-ambiguous-passwordless-owners@example.com"
    phone_number = "+15555550171"
    email_owner = await passwordless_asyncio.signinup("public", email, None, None, {})
    phone_owner = await passwordless_asyncio.signinup("public", None, phone_number, None, {})
    assert email_owner.user.id != phone_owner.user.id

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "email": email,
                "phone_number": phone_number,
            },
            "verified_data": {"email": True, "phone_number": True},
        },
    )

    assert_migration_error(res, "IDENTITY_AMBIGUOUS", 422, False, "state_inspect")
    assert res.headers.get("st-access-token") is None
    assert (await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})).__class__.__name__ == (
        "UnknownMappingError"
    )
    unchanged_email_owner = await get_user(email_owner.user.id)
    unchanged_phone_owner = await get_user(phone_owner.user.id)
    assert unchanged_email_owner is not None
    assert unchanged_phone_owner is not None
    assert len(unchanged_email_owner.login_methods) == 1
    assert len(unchanged_phone_owner.login_methods) == 1


async def test_migrate_does_not_link_verified_email_owner_mapped_to_another_rownd_user(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-conflicting-email-owner"
    existing_rownd_user_id = "migration-existing-email-owner"
    google_id = "migration-conflicting-email-owner-google"
    email = "migration-conflicting-email-owner@example.com"
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="provider-conflicting-email-owner@example.com",
        is_verified=True,
        user_context={},
    )
    provider = cast(Any, provider)
    passwordless = await passwordless_asyncio.signinup("public", email, None, None, {})
    mapping = await create_user_id_mapping(
        passwordless.user.id,
        existing_rownd_user_id,
        user_context={},
    )
    assert getattr(mapping, "status", "OK") == "OK"

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "auth_level": "verified",
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "email": email,
            },
            "verified_data": {"google_id": True, "email": True},
        },
    )

    assert_migration_error(res, "IDENTITY_OWNED_BY_ANOTHER_USER", 422, False, "state_inspect")
    assert res.headers.get("st-access-token") is None
    unchanged_provider = await get_user(provider.user.id)
    unchanged_passwordless = await get_user(existing_rownd_user_id)
    assert unchanged_provider is not None
    assert unchanged_passwordless is not None
    assert len(unchanged_provider.login_methods) == 1
    assert len(unchanged_passwordless.login_methods) == 1
    assert (await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})).__class__.__name__ == (
        "UnknownMappingError"
    )
    existing_mapping = await get_user_id_mapping(existing_rownd_user_id, "EXTERNAL", {})
    assert getattr(existing_mapping, "supertokens_user_id", None) == passwordless.user.id


async def test_jwt_current_email_overrides_stale_rownd_verification_marker(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-mismatched-verified-email"
    google_id = "migration-mismatched-verified-email-google"
    email = "migration-mismatched-verified-email@example.com"
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="provider-mismatched-verified-email@example.com",
        is_verified=True,
        user_context={},
    )
    provider = cast(Any, provider)
    passwordless = await passwordless_asyncio.signinup("public", email, None, None, {})

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "email": email,
            },
            "verified_data": {
                "google_id": True,
                "email": "another@example.com",
            },
        },
    )

    assert res.status_code == 200, res.text
    current_provider = await get_user(provider.user.id)
    current_passwordless = await get_user(passwordless.user.id)
    assert current_provider is not None and current_passwordless is not None
    assert current_provider.id == current_passwordless.id
    assert len(current_provider.login_methods) == 2
    assert isinstance(await get_user_id_mapping(rownd_user_id, "EXTERNAL", {}), GetUserIdMappingOkResult)


async def test_migration_finalization_failure_keeps_linked_email_owner_and_mapping(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-existing-link-compensation"
    google_id = "migration-existing-link-compensation-google"
    email = "migration-existing-link-compensation@example.com"
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="provider-existing-link-compensation@example.com",
        is_verified=True,
        user_context={},
    )
    provider = cast(Any, provider)
    await passwordless_asyncio.signinup("public", email, None, None, {})

    async def fail_metadata_finalization(*_args: Any, **_kwargs: Any):
        raise RuntimeError("metadata finalization failed")

    monkeypatch.setattr(
        impl.usermetadata_asyncio, "update_user_metadata", fail_metadata_finalization
    )
    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "email": email,
            },
            "verified_data": {"google_id": True, "email": True},
        },
    )

    assert_migration_error(res, "MIGRATION_INCOMPLETE", 503, True, "state_inspect")
    retained_user = await get_user(rownd_user_id)
    assert retained_user is not None
    assert len(retained_user.login_methods) == 2
    assert {method.recipe_id for method in retained_user.login_methods} == {
        "thirdparty",
        "passwordless",
    }
    mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    assert mapping.supertokens_user_id == provider.user.id


async def test_migration_preflights_later_collision_before_creating_phone_method(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-later-collision"
    google_id = "migration-later-collision-google"
    phone_number = "+15555550129"
    collision_email = "migration-later-collision@example.com"
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="provider-before-collision@example.com",
        is_verified=True,
        user_context={},
    )
    provider = cast(Any, provider)
    collision = await passwordless_asyncio.signinup("public", collision_email, None, None, {})
    await create_user_id_mapping(collision.user.id, "another-rownd-source", force=False)

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "phone_number": phone_number,
                "email": collision_email,
            },
            "verified_data": {"google_id": True, "phone_number": True},
        },
    )

    assert_migration_error(res, "IDENTITY_OWNED_BY_ANOTHER_USER", 422, False, "state_inspect")
    unchanged_provider = await get_user(provider.user.id)
    assert unchanged_provider is not None
    assert len(unchanged_provider.login_methods) == 1
    assert not any(method.phone_number == phone_number for method in unchanged_provider.login_methods)
    assert isinstance(await get_user_id_mapping(rownd_user_id, "EXTERNAL"), UnknownMappingError)


async def test_migration_finalization_failure_keeps_created_method_and_mapping(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-compensation"
    google_id = "migration-compensation-google"
    phone_number = "+15555550130"
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="migration-compensation-provider@example.com",
        is_verified=True,
        user_context={},
    )
    provider = cast(Any, provider)

    async def fail_metadata_finalization(*_args: Any, **_kwargs: Any):
        raise RuntimeError("metadata finalization failed")

    monkeypatch.setattr(
        impl.usermetadata_asyncio, "update_user_metadata", fail_metadata_finalization
    )
    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "phone_number": phone_number,
            },
            "verified_data": {"google_id": True, "phone_number": True},
        },
    )

    assert_migration_error(res, "MIGRATION_INCOMPLETE", 503, True, "state_inspect")
    retained_user = await get_user(rownd_user_id)
    assert retained_user is not None
    assert len(retained_user.login_methods) == 2
    assert any(method.phone_number == phone_number for method in retained_user.login_methods)
    mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    assert mapping.supertokens_user_id == provider.user.id


async def test_native_metadata_blocks_mapping_without_losing_existing_methods(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "py-existing-google-plus-phone"
    email = "py-existing-google-plus-phone@example.com"
    google_id = "py-google-existing-plus-phone"
    phone_number = "+15555550123"
    existing = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email=email,
        is_verified=True,
        user_context={},
    )
    existing = cast(Any, existing)
    await usermetadata_asyncio.update_user_metadata(
        existing.user.id,
        {"existing_metadata": "preserved"},
    )
    existing_metadata = await usermetadata_asyncio.get_user_metadata(existing.user.id)
    assert existing_metadata.metadata["existing_metadata"] == "preserved"

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "phone_number": phone_number,
                "email": email,
            },
            "verified_data": {"google_id": True, "phone_number": True},
        },
    )

    assert_migration_error(res, "CORE_CAPABILITY_REQUIRED", 503, False, "mapping")
    user = await get_user(existing.user.id)
    assert user is not None
    assert len(user.login_methods) >= 1
    assert any(
        method.third_party is not None and method.third_party.user_id == google_id
        for method in user.login_methods
    )
    mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert mapping.__class__.__name__ == "UnknownMappingError"
    metadata = await usermetadata_asyncio.get_user_metadata(existing.user.id)
    assert metadata.metadata == {"existing_metadata": "preserved"}


async def test_migrate_does_not_modify_user_mapped_to_another_external_id(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "py-conflicting-mapping"
    email = "py-conflicting-mapping@example.com"
    google_id = "py-google-conflicting-mapping"
    phone_number = "+15555550124"
    existing = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email=email,
        is_verified=True,
        user_context={},
    )
    existing = cast(Any, existing)
    mapping = await create_user_id_mapping(
        existing.user.id,
        "another-rownd-user",
        user_context={},
    )
    assert getattr(mapping, "status", "OK") == "OK"

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "phone_number": phone_number,
                "email": email,
            },
            "verified_data": {"google_id": True, "phone_number": True},
        },
    )

    assert_migration_error(res, "IDENTITY_OWNED_BY_ANOTHER_USER", 422, False, "state_inspect")
    unchanged_user = await get_user(existing.user.id)
    assert unchanged_user is not None
    assert unchanged_user.is_primary_user is False
    assert len(unchanged_user.login_methods) == 1
    assert all(method.phone_number != phone_number for method in unchanged_user.login_methods)


async def test_migrate_checks_external_mapping_before_mutating_target(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "py-external-preflight-conflict"
    google_id = "py-external-preflight-google"
    phone_number = "+15555550139"
    mapping_owner = await passwordless_asyncio.signinup(
        "public", "py-external-preflight-owner@example.com", None, None, {}
    )
    mapping_owner = cast(Any, mapping_owner)
    target = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="py-external-preflight-target@example.com",
        is_verified=True,
        user_context={},
    )
    target = cast(Any, target)
    mapping = await create_user_id_mapping(mapping_owner.user.id, rownd_user_id, user_context={})
    assert getattr(mapping, "status", "OK") == "OK"

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "phone_number": phone_number,
            },
            "verified_data": {"google_id": True, "phone_number": True},
        },
    )

    assert res.status_code == 200
    assert res.json() == {"status": "OK"}
    repaired = await get_user(rownd_user_id)
    assert repaired is not None
    assert any(method.phone_number == phone_number for method in repaired.login_methods)
    assert any(
        method.third_party is not None and method.third_party.user_id == google_id
        for method in repaired.login_methods
    )
    existing_mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(existing_mapping, GetUserIdMappingOkResult)
    assert existing_mapping.supertokens_user_id == mapping_owner.user.id


async def test_migrate_links_distinct_apple_and_google_owners_to_mapped_target(
    memory_core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(memory_core_url, rownd_client)
    rownd_user_id = "py-multi-provider-rownd"
    google_id = "py-multi-provider-google"
    apple_id = "py-multi-provider-apple"
    target = await passwordless_asyncio.signinup(
        "public", "py-multi-provider-target@example.com", None, None, {}
    )
    providers = []
    for provider_id, provider_user_id in (("google", google_id), ("apple", apple_id)):
        result = await thirdparty_asyncio.manually_create_or_update_user(
            tenant_id="public",
            third_party_id=provider_id,
            third_party_user_id=provider_user_id,
            email="py-multi-provider-%s@example.com" % provider_id,
            is_verified=True,
            user_context={"rowndDisableAutomaticAccountLinking": True},
        )
        providers.append(cast(Any, result))
    assert providers[0].user.id != providers[1].user.id
    mapping = await create_user_id_mapping(target.user.id, rownd_user_id, user_context={})
    assert getattr(mapping, "status", "OK") == "OK"

    original_create_new_session = impl.session_asyncio.create_new_session
    session_topologies = []

    async def create_session_after_complete_topology(*args: Any, **kwargs: Any):
        current_mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
        assert isinstance(current_mapping, GetUserIdMappingOkResult)
        assert current_mapping.supertokens_user_id == target.user.id
        current_user = await get_user(target.user.id)
        assert current_user is not None
        linked_providers = {
            (method.third_party.id, method.third_party.user_id)
            for method in current_user.login_methods
            if method.third_party is not None
        }
        assert linked_providers == {("google", google_id), ("apple", apple_id)}
        metadata = await usermetadata_asyncio.get_user_metadata(target.user.id)
        assert metadata.metadata["rownd_migration_complete"] is True
        session_topologies.append(linked_providers)
        return await original_create_new_session(*args, **kwargs)

    monkeypatch.setattr(
        impl.session_asyncio, "create_new_session", create_session_after_complete_topology
    )
    user_info = {
        "data": {
            "user_id": rownd_user_id,
            "google_id": google_id,
            "apple_id": apple_id,
        },
        "verified_data": {"google_id": True, "apple_id": True},
    }

    first = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)
    repeated = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)

    assert first.status_code == 200, first.json()
    assert repeated.status_code == 200, repeated.json()
    assert first.headers.get("st-access-token")
    assert repeated.headers.get("st-access-token")
    assert len(session_topologies) == 2
    current_mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(current_mapping, GetUserIdMappingOkResult)
    assert current_mapping.supertokens_user_id == target.user.id
    internal_mapping = await get_user_id_mapping(target.user.id, "SUPERTOKENS", {})
    assert isinstance(internal_mapping, GetUserIdMappingOkResult)
    assert internal_mapping.external_user_id == rownd_user_id
    linked_user = await get_user(target.user.id)
    assert linked_user is not None
    assert linked_user.is_primary_user is True
    assert len(linked_user.login_methods) == 3
    for provider in providers:
        linked_provider = await get_user(provider.user.id)
        assert linked_provider is not None
        assert linked_provider.id == rownd_user_id
        assert len(linked_provider.login_methods) == 3


async def test_migrate_blocks_foreign_primary_third_party_owner_without_mutation(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "py-primary-provider-merge"
    google_id = "py-primary-provider-merge-google"
    phone_number = "+15555550172"
    mapping_owner = await passwordless_asyncio.signinup(
        "public", "py-primary-provider-target@example.com", None, None, {}
    )
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="py-primary-provider-owner@example.com",
        is_verified=True,
        user_context={},
    )
    provider = cast(Any, provider)
    primary = await accountlinking_asyncio.create_primary_user(provider.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"
    mapping = await create_user_id_mapping(mapping_owner.user.id, rownd_user_id, user_context={})
    assert getattr(mapping, "status", "OK") == "OK"

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {
                "user_id": rownd_user_id,
                "google_id": google_id,
                "phone_number": phone_number,
            },
            "verified_data": {"google_id": True, "phone_number": True},
        },
    )

    assert_migration_error(res, "PRIMARY_ACCOUNT_MERGE_REQUIRED", 422, False, "state_inspect")
    unchanged_provider = await get_user(provider.user.id)
    unchanged_target = await get_user(mapping_owner.user.id)
    assert unchanged_provider is not None
    assert unchanged_target is not None
    assert len(unchanged_provider.login_methods) == 1
    assert len(unchanged_target.login_methods) == 1
    phone_owners = await supertokens_list_users_by_account_info(
        "public", AccountInfoInput(phone_number=phone_number), False, {}
    )
    assert phone_owners == []


async def test_migrate_existing_user_does_not_duplicate(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    user_info = {
        "data": {"user_id": "py-duplicate-user", "email": "duplicate@example.com"},
        "verified_data": {"email": True},
    }

    first = migrate_rownd_user(client, rownd_client, "py-duplicate-user", user_info)
    second = migrate_rownd_user(client, rownd_client, "py-duplicate-user", user_info)

    assert first.json() == {"status": "OK"}
    assert second.json() == {"status": "OK"}
    user = await get_user("py-duplicate-user")
    assert user is not None
    assert len(user.login_methods) == 1


@pytest.mark.parametrize("missing", ["email", "phone"])
@pytest.mark.parametrize("next_invocation", [False, True])
async def test_migrate_recovers_split_passwordless_owner_after_create_response_loss(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
    next_invocation: bool,
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    rownd_user_id = "split-%s-%s" % (missing, next_invocation)
    email = "%s@example.com" % rownd_user_id.lower()
    phone = "+155555508%02d" % (["email", "phone"].index(missing) * 2 + next_invocation)
    target = await passwordless_asyncio.signinup(
        "public", email if missing == "phone" else None,
        phone if missing == "email" else None, None, {},
    )
    mapping = await create_user_id_mapping(target.user.id, rownd_user_id, user_context={})
    assert getattr(mapping, "status", "OK") == "OK"
    user_info = {
        "data": {"user_id": rownd_user_id, "email": email, "phone_number": phone},
        "verified_data": {"email": True, "phone_number": True},
    }
    original_create = impl.create_missing_login_method
    original_link = impl._link_fresh_migration_method
    created_ids: list[str] = []

    async def create_then_lose_response(*args: Any, **kwargs: Any):
        recipe_user_id, _ = await original_create(*args, **kwargs)
        created_ids.append(recipe_user_id.get_as_string())
        standalone = await get_user(created_ids[-1])
        assert standalone is not None and not standalone.is_primary_user
        assert len(standalone.login_methods) == 1
        assert standalone.login_methods[0].verified
        raise TimeoutError("Identity committed, response lost")

    async def unavailable_link(*args: Any, **kwargs: Any):
        raise TimeoutError("Link unavailable for the rest of this invocation")

    monkeypatch.setattr(impl, "create_missing_login_method", create_then_lose_response)
    if next_invocation:
        monkeypatch.setattr(impl, "_link_fresh_migration_method", unavailable_link)
    first = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)
    assert len(created_ids) == 1
    if next_invocation:
        assert first.status_code == 503, first.json()
        assert first.headers.get("st-access-token") is None
        standalone = await get_user(created_ids[0])
        assert standalone is not None and not standalone.is_primary_user
        unchanged_target = await get_user(target.user.id)
        assert unchanged_target is not None and len(unchanged_target.login_methods) == 1
        monkeypatch.setattr(impl, "_link_fresh_migration_method", original_link)
    else:
        assert first.status_code == 200, first.json()
        assert first.headers.get("st-access-token")

    # A new HTTP invocation has no pinned target or request-local recovery state.
    for _ in range(2):
        recovered = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)
        assert recovered.status_code == 200, recovered.json()
        assert recovered.headers.get("st-access-token")
    assert len(created_ids) == 1
    final_mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(final_mapping, GetUserIdMappingOkResult)
    assert final_mapping.supertokens_user_id == target.user.id
    linked = await get_user(created_ids[0])
    assert linked is not None and linked.id == rownd_user_id and linked.is_primary_user
    assert len(linked.login_methods) == 2
    assert all(method.verified for method in linked.login_methods)
    metadata = await usermetadata_asyncio.get_user_metadata(target.user.id)
    assert metadata.metadata["rownd_migration_complete"] is True
    email_method = next(method for method in linked.login_methods if method.email == email)
    assert metadata.metadata["rownd_email_recipe_user_ids"]["public"] == (
        email_method.recipe_user_id.get_as_string()
    )


async def test_migrate_repairs_changed_verified_email_on_mapped_target(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    rownd_user_id = "migration-changed-email"
    old_email = "migration-old@example.com"
    new_email = "migration-new@example.com"

    first = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {"user_id": rownd_user_id, "email": old_email},
            "verified_data": {"email": True},
        },
    )
    assert first.status_code == 200
    first_mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(first_mapping, GetUserIdMappingOkResult)

    second = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {"user_id": rownd_user_id, "email": new_email},
            "verified_data": {"email": True},
        },
    )

    assert second.status_code == 200, second.json()
    second_mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(second_mapping, GetUserIdMappingOkResult)
    assert second_mapping.supertokens_user_id == first_mapping.supertokens_user_id
    user = await get_user(rownd_user_id)
    assert user is not None
    assert {
        method.email for method in user.login_methods if method.recipe_id == "passwordless"
    } == {
        old_email,
        new_email,
    }
    old_method = next(method for method in user.login_methods if method.email == old_email)
    new_method = next(method for method in user.login_methods if method.email == new_email)
    assert old_method.verified is True
    assert new_method.verified is True
    metadata = await usermetadata_asyncio.get_user_metadata(second_mapping.supertokens_user_id)
    assert metadata.metadata["rownd_migration_complete"] is True
    source_metadata = await usermetadata_asyncio.get_user_metadata(rownd_user_id)
    assert source_metadata.metadata["original_rownd_user"]["data"]["email"] == new_email
    assert metadata.metadata["rownd_email_recipe_user_ids"]["public"] == (
        new_method.recipe_user_id.get_as_string()
    )

    await emailverification_asyncio.unverify_email(old_method.recipe_user_id, old_email, {})
    rownd_plugin.rownd_config.get_active_rownd_config().email_change["retirement_mode"] = "guard"
    retired_consume_code = await passwordless_asyncio.create_code("public", email=old_email)
    retired_resend_code = await passwordless_asyncio.create_code("public", email=old_email)
    canonical_create = client.post(
        "/auth/signinup/code",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={"email": new_email},
    )
    retired_create = client.post(
        "/auth/signinup/code",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={"email": old_email},
    )
    canonical_resend_code = await passwordless_asyncio.create_code("public", email=new_email)
    canonical_resend = client.post(
        "/auth/signinup/code/resend",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "deviceId": canonical_resend_code.device_id,
            "preAuthSessionId": canonical_resend_code.pre_auth_session_id,
        },
    )
    canonical_code = await passwordless_asyncio.create_code("public", email=new_email)
    canonical_consume = client.post(
        "/auth/signinup/code/consume",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "preAuthSessionId": canonical_code.pre_auth_session_id,
            "linkCode": canonical_code.link_code,
        },
    )
    retired_resend = client.post(
        "/auth/signinup/code/resend",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "deviceId": retired_resend_code.device_id,
            "preAuthSessionId": retired_resend_code.pre_auth_session_id,
        },
    )
    retired_consume = client.post(
        "/auth/signinup/code/consume",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "preAuthSessionId": retired_consume_code.pre_auth_session_id,
            "linkCode": retired_consume_code.link_code,
        },
    )

    assert canonical_create.json()["status"] == "OK"
    assert retired_create.json()["status"] == "GENERAL_ERROR"
    assert canonical_resend.json()["status"] == "OK"
    assert retired_resend.json()["status"] == "RESTART_FLOW_ERROR"
    assert canonical_consume.json()["status"] == "OK"
    assert canonical_consume.headers.get("st-access-token")
    assert retired_consume.json()["status"] == "RESTART_FLOW_ERROR"
    assert "st-access-token" not in retired_consume.headers


async def test_concurrent_fresh_migrations_recover_bulk_import_race(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-concurrent-fresh-import"
    email = "migration-concurrent-fresh-import@example.com"
    user_info = {
        "data": {"user_id": rownd_user_id, "email": email},
        "verified_data": {"email": True},
    }
    rownd_client.user_id = rownd_user_id
    rownd_client.user_info = user_info
    initial_count = await get_user_count(tenant_id="public")
    both_at_import = threading.Event()
    winner_finished = threading.Event()
    invocation_lock = threading.Lock()
    import_count = 0
    import_responses: list[tuple[int, str]] = []
    original_send = httpx.AsyncClient.send

    async def controlled_send(self, request: httpx.Request, *args: Any, **kwargs: Any):
        nonlocal import_count
        if request.url.path != "/bulk-import/import":
            return await original_send(self, request, *args, **kwargs)
        with invocation_lock:
            import_count += 1
            invocation = import_count
        if invocation == 1:
            if not await asyncio.to_thread(both_at_import.wait, 10):
                raise RuntimeError("Second migration did not reach bulk import")
            try:
                response = await original_send(self, request, *args, **kwargs)
                await response.aread()
                import_responses.append((response.status_code, response.text))
                return response
            finally:
                winner_finished.set()
        if invocation == 2:
            both_at_import.set()
            if not await asyncio.to_thread(winner_finished.wait, 10):
                raise RuntimeError("Winning bulk import did not finish")
            response = await original_send(self, request, *args, **kwargs)
            await response.aread()
            import_responses.append((response.status_code, response.text))
            return response
        raise RuntimeError("Unexpected additional bulk import")

    monkeypatch.setattr(httpx.AsyncClient, "send", controlled_send)

    def migrate():
        return client.post(
            "/auth/plugin/rownd/migrate",
            headers={"Authorization": "Bearer rownd-token", **session_headers()},
        )

    responses = await asyncio.gather(
        asyncio.to_thread(migrate),
        asyncio.to_thread(migrate),
    )

    assert import_count == 2
    assert import_responses[0][0] == 200
    assert import_responses[1][0] == 400
    # Core checks primary-account conflicts before duplicate recipe identities.
    assert all(
        isinstance(error, str) and error.startswith("E027:")
        for error in cast(dict[str, Any], json.loads(import_responses[1][1]))["errors"]
    ), import_responses[1][1]
    assert [response.json() for response in responses] == [
        {"status": "OK"},
        {"status": "OK"},
    ]
    assert all(response.headers.get("st-access-token") for response in responses)
    sessions = await asyncio.gather(
        *(
            session_asyncio.get_session_without_request_response(
                cast(str, response.headers.get("st-access-token"))
            )
            for response in responses
        )
    )
    assert all(session is not None for session in sessions)
    assert all(
        session is not None and session.get_user_id() == rownd_user_id for session in sessions
    )
    assert await get_user_count(tenant_id="public") == initial_count + 1
    user = await get_user(rownd_user_id)
    assert user is not None and user.is_primary_user
    assert len(user.login_methods) == 1
    assert user.login_methods[0].recipe_id == "passwordless"
    assert user.login_methods[0].email == email
    mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    metadata = await usermetadata_asyncio.get_user_metadata(mapping.supertokens_user_id)
    assert metadata.metadata["rownd_migration_complete"] is True


async def test_e006_recovery_rejects_passwordless_owner_mapped_to_another_rownd_user(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-e006-conflicting-owner"
    existing_rownd_user_id = "migration-e006-existing-owner"
    email = "migration-e006-conflicting-owner@example.com"
    telemetry_reasons: list[Optional[MigrationErrorReason]] = []

    async def racing_import(*args: Any, **kwargs: Any):
        owner = await passwordless_asyncio.signinup("public", email, None, None, {})
        mapping = await create_user_id_mapping(
            owner.user.id,
            existing_rownd_user_id,
            user_context={},
        )
        assert getattr(mapping, "status", "OK") == "OK"
        raise impl._BulkImportError(400, '{"errors":["E006: duplicate identity"]}')

    async def capture_terminal(
        _telemetry_client: Any,
        _started_at: float,
        _operation_id: str,
        _outcome: str,
        _stage: MigrationStage,
        _http_status: int,
        _retryable: bool,
        _migration_state: dict,
        reason: Optional[MigrationErrorReason] = None,
    ):
        telemetry_reasons.append(reason)

    monkeypatch.setattr(impl, "import_user", racing_import)
    monkeypatch.setattr(telemetry, "record_migration_terminal", capture_terminal)

    res = migrate_rownd_user(
        client,
        rownd_client,
        rownd_user_id,
        {
            "data": {"user_id": rownd_user_id, "email": email},
            "verified_data": {"email": True},
        },
    )

    assert_migration_error(res, "IDENTITY_OWNED_BY_ANOTHER_USER", 422, False, "state_inspect")
    assert res.headers.get("st-access-token") is None
    assert telemetry_reasons == [MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER]
    existing_mapping = await get_user_id_mapping(existing_rownd_user_id, "EXTERNAL", {})
    assert isinstance(existing_mapping, GetUserIdMappingOkResult)
    owner = await get_user(existing_rownd_user_id)
    assert owner is not None
    assert len(owner.login_methods) == 1
    assert owner.login_methods[0].email == email


async def test_concurrent_reconciliation_normalizes_late_passwordless_owner(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-concurrent-passwordless-owner"
    google_id = "migration-concurrent-passwordless-owner-google"
    email = "migration-concurrent-passwordless-owner@example.com"
    user_info = {
        "data": {
            "user_id": rownd_user_id,
            "google_id": google_id,
            "email": email,
        },
        "verified_data": {"google_id": True, "email": True},
    }
    provider = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="concurrent-provider@example.com",
        is_verified=True,
        user_context={},
    )
    provider = cast(Any, provider)
    parent_paused = threading.Event()
    resume_parent = threading.Event()
    invocation_lock = threading.Lock()
    first_invocation = True
    parent_signinup_result: list[Any] = []
    original_signinup = impl.passwordless_asyncio.signinup

    async def controlled_signinup(*args: Any, **kwargs: Any):
        nonlocal first_invocation
        with invocation_lock:
            pause = first_invocation
            first_invocation = False
        if pause:
            parent_paused.set()
            await asyncio.to_thread(resume_parent.wait)
        result = await original_signinup(*args, **kwargs)
        if pause:
            parent_signinup_result.append(result)
        return result

    monkeypatch.setattr(impl.passwordless_asyncio, "signinup", controlled_signinup)
    parent_request = asyncio.create_task(
        asyncio.to_thread(
            migrate_rownd_user,
            client,
            rownd_client,
            rownd_user_id,
            user_info,
        )
    )
    try:
        assert await asyncio.to_thread(parent_paused.wait, 10)
        reconciled = await impl.reconcile_rownd_user_with_existing_login_methods(
            map_rownd_user_to_supertokens(cast(Any, user_info)),
            "public",
            {},
        )
        assert reconciled is True
    finally:
        resume_parent.set()

    response = await parent_request
    assert response.status_code == 200
    assert response.json() == {"status": "OK"}
    assert len(parent_signinup_result) == 1
    assert parent_signinup_result[0].created_new_recipe_user is False
    assert parent_signinup_result[0].user.id == rownd_user_id

    mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    assert mapping.supertokens_user_id == provider.user.id
    user = await get_user(rownd_user_id)
    assert user is not None
    assert len(user.login_methods) == 2
    assert {method.recipe_id for method in user.login_methods} == {
        "thirdparty",
        "passwordless",
    }
    method_ids = sorted(method.recipe_user_id.get_as_string() for method in user.login_methods)
    metadata = await usermetadata_asyncio.get_user_metadata(mapping.supertokens_user_id)
    assert metadata.metadata["rownd_migration_complete"] is True
    provider_owners = await supertokens_list_users_by_account_info(
        "public",
        AccountInfoInput(third_party=ThirdPartyInfo(google_id, "google")),
        False,
        {},
    )
    passwordless_owners = await supertokens_list_users_by_account_info(
        "public", AccountInfoInput(email=email), False, {}
    )
    assert len(provider_owners) == 1
    assert len(passwordless_owners) == 1

    repeated = migrate_rownd_user(client, rownd_client, rownd_user_id, user_info)
    assert repeated.json() == {"status": "OK"}
    repeated_mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(repeated_mapping, GetUserIdMappingOkResult)
    assert repeated_mapping.supertokens_user_id == mapping.supertokens_user_id
    repeated_user = await get_user(rownd_user_id)
    assert repeated_user is not None
    assert (
        sorted(method.recipe_user_id.get_as_string() for method in repeated_user.login_methods)
        == method_ids
    )


async def test_failed_parent_does_not_rollback_state_finalized_by_sibling(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client)
    rownd_user_id = "migration-concurrent-finalization"
    google_id = "migration-concurrent-finalization-google"
    phone_number = "+15555550131"
    user_info = {
        "data": {
            "user_id": rownd_user_id,
            "google_id": google_id,
            "phone_number": phone_number,
        },
        "verified_data": {"google_id": True, "phone_number": True},
    }
    await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id=google_id,
        email="concurrent-finalization-provider@example.com",
        is_verified=True,
        user_context={},
    )
    parent_finalizing = threading.Event()
    release_parent = threading.Event()
    invocation_lock = threading.Lock()
    first_invocation = True
    original_update_metadata = impl.usermetadata_asyncio.update_user_metadata

    async def controlled_update_metadata(*args: Any, **kwargs: Any):
        nonlocal first_invocation
        with invocation_lock:
            fail = first_invocation
            first_invocation = False
        if fail:
            parent_finalizing.set()
            await asyncio.to_thread(release_parent.wait)
            raise RuntimeError("parent metadata finalization failed")
        return await original_update_metadata(*args, **kwargs)

    monkeypatch.setattr(
        impl.usermetadata_asyncio, "update_user_metadata", controlled_update_metadata
    )
    parent_request = asyncio.create_task(
        asyncio.to_thread(migrate_rownd_user, client, rownd_client, rownd_user_id, user_info)
    )
    try:
        assert await asyncio.to_thread(parent_finalizing.wait, 10)
        sibling_response = await asyncio.to_thread(
            migrate_rownd_user, client, rownd_client, rownd_user_id, user_info
        )
        assert sibling_response.json() == {"status": "OK"}
    finally:
        release_parent.set()

    parent_response = await parent_request
    assert parent_response.status_code == 200
    assert parent_response.json() == {"status": "OK"}
    mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    user = await get_user(rownd_user_id)
    assert user is not None
    assert len(user.login_methods) == 2
    assert any(method.phone_number == phone_number for method in user.login_methods)
    metadata = await usermetadata_asyncio.get_user_metadata(mapping.supertokens_user_id)
    assert metadata.metadata["rownd_migration_complete"] is True


async def test_migrate_with_emailverification_enabled_succeeds(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-emailverification-migrate-user",
        {
            "data": {
                "user_id": "py-emailverification-migrate-user",
                "email": "ev-migrate@example.com",
            },
            "verified_data": {"email": True},
        },
    )

    assert res.status_code == 200
    assert res.json() == {"status": "OK"}
    assert res.headers.get("st-access-token")
    user = await get_user("py-emailverification-migrate-user")
    assert user is not None
    assert user.login_methods[0].recipe_id == "passwordless"
    assert user.login_methods[0].email == "ev-migrate@example.com"


async def test_migrate_records_success_telemetry(core_url: str, rownd_client: MockRowndClient):
    telemetry = CapturingTelemetryClient()
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"telemetry": {"provider": "custom", "factory": lambda: telemetry}},
    )

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-telemetry-success-user",
        {
            "data": {
                "user_id": "py-telemetry-success-user",
                "email": "telemetry@example.com",
            },
            "verified_data": {"email": True},
        },
    )

    assert res.json() == {"status": "OK"}
    await wait_for_telemetry(telemetry)
    assert len(telemetry.events) == 1
    assert telemetry.events[0]["operation"] == "migration"
    assert telemetry.events[0]["outcome"] == "success"
    assert telemetry.events[0]["httpStatus"] == 200
    assert telemetry.events[0]["forcedMappingUsed"] is False
    mapping = await get_user_id_mapping("py-telemetry-success-user", "EXTERNAL", {})
    assert isinstance(mapping, GetUserIdMappingOkResult)
    assert "rowndUserId" not in telemetry.events[0]
    assert "superTokensUserId" not in telemetry.events[0]


async def test_migrate_records_error_telemetry(core_url: str, rownd_client: MockRowndClient):
    telemetry = CapturingTelemetryClient()
    rownd_client.user_id = "py-telemetry-error-user"
    rownd_client.fetch_error = RuntimeError("Fetch failed")
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"telemetry": {"provider": "custom", "factory": lambda: telemetry}},
    )

    res = client.post(
        "/auth/plugin/rownd/migrate",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    assert_migration_error(res, "ROWND_UNAVAILABLE", 503, True, "rownd_profile_fetch")
    await wait_for_telemetry(telemetry)
    assert len(telemetry.events) == 1
    assert telemetry.events[0]["outcome"] == "error"
    assert telemetry.events[0]["reason"] == "ROWND_UNAVAILABLE"
    assert telemetry.events[0]["httpStatus"] == 503
    assert "rowndUserId" not in telemetry.events[0]
    assert "error" not in telemetry.events[0]


async def test_telemetry_failure_does_not_affect_response(
    core_url: str, rownd_client: MockRowndClient
):
    telemetry = CapturingTelemetryClient(fail=True)
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"telemetry": {"provider": "custom", "factory": lambda: telemetry}},
    )

    res = migrate_rownd_user(
        client,
        rownd_client,
        "py-telemetry-fail-user",
        {
            "data": {
                "user_id": "py-telemetry-fail-user",
                "email": "telemetry-fail@example.com",
            },
            "verified_data": {"email": True},
        },
    )

    assert res.json() == {"status": "OK"}
    await wait_for_telemetry(telemetry)


async def test_legacy_session_migration_adds_configured_claims(
    core_url: str, rownd_client: MockRowndClient
):
    rownd_client.user_id = "py-session-user"
    rownd_client.user_info = {
        "data": {
            "user_id": "py-session-user",
            "email": "session@example.com",
            "employee_id": "emp-123",
        },
        "verified_data": {"email": True},
    }
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "schema": {
                "employee_id": {
                    "display_name": "Employee ID",
                    "type": "string",
                    "user_visible": False,
                    "include_in_session_claims": True,
                    "session_claim_name": "employee_id_claim",
                }
            },
            "app_config": {"id": "app_123"},
        },
    )

    res = client.post(
        "/auth/plugin/migrate-session",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    assert res.status_code == 200
    access_token = res.headers.get("st-access-token")
    assert access_token is not None
    payload = jwt.decode(access_token, options={"verify_signature": False, "verify_aud": False})
    assert payload["employee_id_claim"] == "emp-123"
    assert payload["app_user_id"] == "py-session-user"
    assert payload[ROWND_JWT_CLAIMS["app_user_id"]] == "py-session-user"
    assert "aud" not in payload

    user_res = client.get("/auth/plugin/rownd/user", headers=auth_headers(access_token))
    assert user_res.status_code == 200
    assert user_res.json()["status"] == "OK"


async def test_legacy_session_migration_uses_metadata_fallback_for_claims(
    core_url: str, rownd_client: MockRowndClient
):
    rownd_client.user_id = "py-session-metadata-user"
    rownd_client.user_info = {
        "data": {
            "user_id": "py-session-metadata-user",
            "email": "metadata-session@example.com",
        },
        "verified_data": {"email": True},
        "meta": {"employee_id": "emp-meta-123"},
    }
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "schema": {
                "employee_id": {
                    "display_name": "Employee ID",
                    "type": "string",
                    "include_in_session_claims": True,
                    "session_claim_name": "employee_id_claim",
                }
            }
        },
    )

    res = client.post(
        "/auth/plugin/migrate-session",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    access_token = res.headers.get("st-access-token")
    assert access_token is not None
    payload = jwt.decode(access_token, options={"verify_signature": False, "verify_aud": False})
    assert payload["employee_id_claim"] == "emp-meta-123"


async def test_legacy_session_migration_missing_auth_header_returns_error(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)

    res = client.post("/auth/plugin/migrate-session", headers=session_headers())

    assert_migration_error(res, "TOKEN_MISSING", 401, False, "request_parse")


async def test_legacy_session_migration_validation_error_returns_error(
    core_url: str, rownd_client: MockRowndClient
):
    rownd_client.validate_error = RowndPluginError("Invalid token")
    client = make_client(core_url, rownd_client)

    res = client.post(
        "/auth/plugin/migrate-session",
        headers={"Authorization": "Bearer bad-token", **session_headers()},
    )

    assert_migration_error(res, "INTERNAL_ERROR", 500, True, "token_validate")


async def test_legacy_session_migration_fetch_error_returns_error(
    core_url: str, rownd_client: MockRowndClient
):
    rownd_client.user_id = "py-session-fetch-fail-user"
    rownd_client.fetch_error = RuntimeError("Fetch failed")
    client = make_client(core_url, rownd_client)

    res = client.post(
        "/auth/plugin/migrate-session",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    assert_migration_error(res, "ROWND_UNAVAILABLE", 503, True, "rownd_profile_fetch")


async def test_legacy_session_migration_adds_instant_claims(
    core_url: str, rownd_client: MockRowndClient
):
    rownd_client.user_id = "py-session-instant-user"
    rownd_client.user_info = {
        "data": {"user_id": "py-session-instant-user"},
        "verified_data": {},
        "auth_level": "instant",
    }
    client = make_client(core_url, rownd_client)

    res = client.post(
        "/auth/plugin/migrate-session",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    access_token = res.headers.get("st-access-token")
    assert access_token is not None
    payload = jwt.decode(access_token, options={"verify_signature": False, "verify_aud": False})
    assert payload["auth_level"] == "instant"
    assert payload["is_anonymous"]["v"] is True
    assert payload[ROWND_JWT_CLAIMS["is_anonymous"]] is True
    assert "anonymous_id" not in payload


async def test_records_app_variant_membership_once(core_url: str, rownd_client: MockRowndClient):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"sub_brands": {"variant_123": {"id": "app_xyz", "name": "Variant App"}}},
    )
    rownd_client.user_id = "py-variant-member-user"
    rownd_client.user_info = {
        "data": {
            "user_id": "py-variant-member-user",
            "email": "variant-member@example.com",
        },
        "verified_data": {"email": True},
    }

    first = client.post(
        "/auth/plugin/rownd/migrate?app_variant_id=variant_123",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )
    second = client.post(
        "/auth/plugin/rownd/migrate?app_variant_id=variant_123",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )

    assert first.json() == {"status": "OK"}
    assert second.json() == {"status": "OK"}
    metadata = await usermetadata_asyncio.get_user_metadata("py-variant-member-user")
    assert metadata.metadata["original_rownd_user"]["attributes"]["rownd:app_variants"] == [
        "variant_123"
    ]


async def test_app_config_defaults_do_not_require_auth(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)

    res = client.get("/auth/plugin/rownd/app-config")

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "OK"
    assert body["app"]["id"] == ""
    assert body["app"]["name"] == "Test App"
    assert body["app"]["schema"]["first_name"]["display_name"] == "First name"
    methods = body["app"]["config"]["hub"]["auth"]["sign_in_methods"]
    assert methods["email"]["enabled"] is False
    assert methods["google"]["enabled"] is False
    assert "email" not in body["app"]["schema"]
    assert "google_id" not in body["app"]["schema"]


async def test_app_config_unknown_sub_brand_returns_error(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "sub_brands": {
                "known": {"id": "app_1", "variant": {"id": "known"}},
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config?app_variant_id=unknown")

    assert res.status_code == 400
    assert res.json() == {
        "status": "ERROR",
        "reason": "UNKNOWN_APP_VARIANT",
        "message": "Unknown Rownd app variant: unknown",
    }


async def test_app_config_returns_sign_in_methods_from_plugin_config(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "app_config": {
                "signInMethods": [
                    {"method": "email"},
                    {"method": "phone"},
                    {"method": "google", "clientId": "google-client-id"},
                    {"method": "apple", "clientId": "apple-client-id"},
                ]
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")
    methods = res.json()["app"]["config"]["hub"]["auth"]["sign_in_methods"]

    assert res.status_code == 200
    assert methods["email"]["enabled"] is True
    assert methods["phone"]["enabled"] is True
    assert methods["google"]["enabled"] is True
    assert methods["google"]["client_id"] == "google-client-id"
    assert methods["apple"]["enabled"] is True
    assert methods["apple"]["client_id"] == "apple-client-id"


async def test_app_config_returns_platform_specific_auth_order(
    core_url: str, rownd_client: MockRowndClient
):
    auth_order = {
        "default": [
            {"name": "email", "type": "input"},
            {"name": "google", "type": "button"},
        ],
        "ios": [
            {"name": "apple", "type": "button"},
            {"name": "google", "type": "button", "hidden": True},
            {"name": "email", "type": "input"},
        ],
        "android": [
            {"name": "google", "type": "button"},
            {"name": "apple", "type": "button", "hidden": True},
        ],
    }
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "app_config": {
                "auth": {"order": auth_order},
                "signInMethods": [{"method": "email"}, {"method": "google"}, {"method": "apple"}],
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")

    assert res.status_code == 200
    assert res.json()["app"]["config"]["hub"]["auth"]["order"] == auth_order


async def test_app_config_returns_branding_and_legal_fields(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "app_config": {
                "id": "app_xyz",
                "name": "Acme App",
                "icon": "https://cdn.acme.com/icon.png",
                "branding": {
                    "primaryColor": "#ff0000",
                    "roundedCorners": False,
                    "darkMode": "dark",
                    "showAppIcon": True,
                },
                "legal": {
                    "companyName": "Acme Corp",
                    "privacyPolicyUrl": "https://acme.com/privacy",
                    "termsConditionsUrl": "https://acme.com/terms",
                    "supportEmail": "support@acme.com",
                },
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")
    app = res.json()["app"]

    assert app["id"] == "app_xyz"
    assert app["name"] == "Acme App"
    assert app["icon"] == "https://cdn.acme.com/icon.png"
    assert app["config"]["customizations"]["primary_color"] == "#ff0000"
    assert app["config"]["hub"]["customizations"]["rounded_corners"] is False
    assert app["config"]["hub"]["customizations"]["dark_mode"] == "dark"
    assert app["config"]["hub"]["auth"]["show_app_icon"] is True
    assert app["config"]["hub"]["legal"] == {
        "company_name": "Acme Corp",
        "privacy_policy_url": "https://acme.com/privacy",
        "terms_conditions_url": "https://acme.com/terms",
        "support_email": "support@acme.com",
    }


async def test_app_config_returns_sub_brand_variant(core_url: str, rownd_client: MockRowndClient):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "app_config": {
                "id": "app_xyz",
                "name": "Base App",
                "branding": {"primaryColor": "#111111"},
                "signInMethods": [{"method": "email"}],
            },
            "sub_brands": {
                "variant_123": {
                    "id": "app_xyz",
                    "name": "Variant App",
                    "branding": {"primaryColor": "#222222"},
                    "variant": {"id": "variant_123", "name": "Variant App"},
                }
            },
        },
    )

    res = client.get("/auth/plugin/rownd/app-config?app_variant_id=variant_123")
    body = res.json()

    assert body["status"] == "OK"
    assert body["config_type"] == "variant"
    assert body["variant"]["id"] == "variant_123"
    assert body["app"]["name"] == "Variant App"
    assert body["app"]["config"]["customizations"]["primary_color"] == "#222222"


async def test_app_config_returns_operator_schema_and_custom_provider(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "schema": {
                "employee_id": {
                    "display_name": "Employee ID",
                    "type": "string",
                    "owned_by": "app",
                    "user_visible": False,
                    "read_only": True,
                },
                "nickname": {"display_name": "Nickname", "type": "string", "user_visible": True},
            },
            "app_config": {
                "signInMethods": [
                    {
                        "method": "github",
                        "displayName": "GitHub",
                        "iconLightUrl": "https://cdn.example.com/github.png",
                    }
                ]
            },
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")
    app = res.json()["app"]
    github = app["config"]["hub"]["auth"]["sign_in_methods"]["github"]

    assert app["schema"]["employee_id"]["owned_by"] == "app"
    assert app["schema"]["employee_id"]["read_only"] is True
    assert app["schema"]["nickname"]["owned_by"] == "user"
    assert app["schema"]["nickname"]["read_only"] is False
    assert github["enabled"] is True
    assert github["display_name"] == "GitHub"
    assert github["icon_light_url"] == "https://cdn.example.com/github.png"


async def test_app_config_fills_optional_schema_defaults(core_url: str, rownd_client: MockRowndClient):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "schema": {
                "nickname": {"display_name": "Nickname", "type": "string", "user_visible": True}
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")
    field = res.json()["app"]["schema"]["nickname"]

    assert res.status_code == 200
    assert field["owned_by"] == "user"
    assert field["read_only"] is False
    assert field["show_empty"] is False


async def test_app_config_schema_from_plugin_config_appears_in_response(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "schema": {
                "first_name": {"display_name": "First name", "type": "string", "user_visible": True},
                "last_name": {"display_name": "Last name", "type": "string", "user_visible": True},
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")
    schema = res.json()["app"]["schema"]

    assert res.status_code == 200
    assert schema["first_name"]["display_name"] == "First name"
    assert schema["last_name"]["display_name"] == "Last name"


async def test_app_config_returns_auth_mobile_verification_and_capabilities(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "app_config": {
                "userVerificationFields": ["email", "employee_id"],
                "capabilities": {
                    "ios_app": {
                        "enabled": True,
                        "app_store_url": "https://apps.apple.com/app/acme",
                        "team_id": "TEAM123",
                        "bundle_ids": ["com.acme.app"],
                    },
                    "android_app": {
                        "enabled": True,
                        "play_store_url": "https://play.google.com/store/apps/details?id=com.acme.app",
                        "package_names": ["com.acme.app"],
                    },
                    "web_app": {"enabled": True},
                },
                "auth": {
                    "allowUnverifiedUsers": True,
                    "enforceSameDevicePasswordlessSignIn": True,
                    "email": {
                        "fromAddress": "Acme <login@acme.com>",
                        "image": "https://cdn.acme.com/email.png",
                        "subject": "Sign in to Acme",
                        "callToActionText": "Continue",
                        "verifyTemplate": "postmark-template",
                        "customContent": "Use this link to continue.",
                        "customClosingContent": "Thanks, Acme",
                    },
                    "mobile": {
                        "title": "Get Acme",
                        "image": "https://cdn.acme.com/mobile.png",
                        "callToActionText": "Download",
                        "hyperlinkText": "Continue on web",
                        "hyperlinkRedirectUrl": "https://acme.com/web",
                        "customContent": "Install the app for the best experience.",
                    },
                },
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")
    body = res.json()
    auth = body["app"]["config"]["hub"]["auth"]

    assert body["app"]["user_verification_fields"] == ["email", "employee_id"]
    assert body["app"]["config"]["capabilities"]["ios_app"]["team_id"] == "TEAM123"
    assert body["app"]["config"]["capabilities"]["android_app"]["package_names"] == [
        "com.acme.app"
    ]
    assert auth["allow_unverified_users"] is True
    assert auth["enforce_same_device_passwordless_sign_in"] is True
    assert auth["email"] == {
        "from_address": "Acme <login@acme.com>",
        "image": "https://cdn.acme.com/email.png",
        "subject": "Sign in to Acme",
        "call_to_action_text": "Continue",
        "verify_template": "postmark-template",
        "custom_content": "Use this link to continue.",
        "custom_closing_content": "Thanks, Acme",
    }
    assert auth["mobile"] == {
        "title": "Get Acme",
        "image": "https://cdn.acme.com/mobile.png",
        "call_to_action_text": "Download",
        "hyperlink_text": "Continue on web",
        "hyperlink_redirect_url": "https://acme.com/web",
        "custom_content": "Install the app for the best experience.",
    }


async def test_app_config_returns_selected_hub_ui_fields(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "app_config": {
                "web": {"enabled": True},
                "bottomSheet": {"enabled": True},
                "profileStorageVersion": "v2",
                "allowedWebOrigins": ["https://app.acme.com"],
                "branding": {
                    "animations": {"loading": "https://cdn.acme.com/loading.json"},
                    "hubPrimaryColor": "#111111",
                    "backgroundColor": "#222222",
                    "fontFamily": "Inter",
                    "hideVerificationIcons": True,
                    "blurBackgroundOpacity": 0.5,
                    "offsetX": 12,
                    "offsetY": 24,
                    "propertyOverrides": {"--rph-button-radius": "20px"},
                    "customScripts": [
                        {"type": "application/javascript", "content": "window.acme = true;"}
                    ],
                },
                "customContent": {
                    "signInModal": {"signInButton": "Log in", "signUpButton": "Create account"},
                    "noAccountMessage": {"title": "No account found"},
                    "mobile": {"origins_to_show_in_bottom_sheet": ["https://app.acme.com"]},
                },
                "profile": {"addSignInMethodsButton": {"enabled": False}},
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")
    config = res.json()["app"]["config"]
    hub = config["hub"]

    assert config["web"] == {"enabled": True}
    assert config["bottom_sheet"] == {"enabled": True}
    assert config["profile_storage_version"] == "v2"
    assert config["customizations"]["animations"] == {
        "loading": "https://cdn.acme.com/loading.json"
    }
    assert hub["allowed_web_origins"] == ["https://app.acme.com"]
    assert hub["customizations"]["primary_color"] == "#111111"
    assert hub["customizations"]["background_color"] == "#222222"
    assert hub["customizations"]["font_family"] == "Inter"
    assert hub["customizations"]["hide_verification_icons"] is True
    assert hub["customizations"]["blur_background_opacity"] == 0.5
    assert hub["customizations"]["offset_x"] == 12
    assert hub["customizations"]["offset_y"] == 24
    assert hub["customizations"]["property_overrides"] == {"--rph-button-radius": "20px"}
    assert hub["custom_scripts"] == [
        {"type": "application/javascript", "content": "window.acme = true;"}
    ]
    assert hub["custom_content"]["sign_in_modal"] == {
        "sign_in_button": "Log in",
        "sign_up_button": "Create account",
    }
    assert hub["custom_content"]["no_account_message"] == {"title": "No account found"}
    assert hub["custom_content"]["mobile"] == {
        "origins_to_show_in_bottom_sheet": ["https://app.acme.com"]
    }
    assert hub["profile"]["add_sign_in_methods_button"] == {"enabled": False}


async def test_app_config_returns_verification_modal_custom_content(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "app_config": {
                "customContent": {
                    "verificationModal": {
                        "title": "Verify your account",
                        "subtitle": "Enter the code we sent you",
                    }
                }
            }
        },
    )

    res = client.get("/auth/plugin/rownd/app-config")

    assert res.status_code == 200
    assert res.json()["app"]["config"]["hub"]["custom_content"]["verification_modal"] == {
        "title": "Verify your account",
        "subtitle": "Enter the code we sent you",
    }


async def test_app_config_returns_anonymous_instant_config(
    core_url: str, rownd_client: MockRowndClient
):
    instant_client = make_client(
        core_url,
        rownd_client,
        plugin_config={"app_config": {"signInMethods": [{"method": "anonymous", "type": "instant"}]}},
    )
    instant_body = instant_client.get("/auth/plugin/rownd/app-config").json()
    assert instant_body["app"]["config"]["hub"]["auth"]["instant_user"] == {"enabled": True}
    assert (
        instant_body["app"]["config"]["hub"]["auth"]["sign_in_methods"]["anonymous"]["enabled"]
        is False
    )


async def test_app_config_returns_anonymous_guest_config(
    core_url: str, rownd_client: MockRowndClient
):
    guest_client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "app_config": {
                "signInMethods": [
                    {"method": "anonymous", "type": "guest", "displayName": "Continue as guest"}
                ]
            }
        },
    )
    guest_auth = guest_client.get("/auth/plugin/rownd/app-config").json()["app"]["config"]["hub"]["auth"]
    assert "instant_user" not in guest_auth
    assert guest_auth["sign_in_methods"]["anonymous"] == {
        "enabled": True,
        "type": "guest",
        "display_name": "Continue as guest",
    }


async def test_guest_login_creates_session_with_claims(core_url: str, rownd_client: MockRowndClient):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"sub_brands": {"variant_123": {"id": "app_xyz"}},
                       "app_config": {"signInMethods": [{"method": "anonymous", "type": "guest"}]}},
    )

    res = client.post(
        "/auth/plugin/rownd/guest?app_variant_id=variant_123",
        headers={"Content-Type": "application/json", **session_headers()},
        json={"auth_level": "guest"},
    )

    assert res.status_code == 200
    assert res.json()["status"] == "OK"
    access_token = res.headers.get("st-access-token")
    assert access_token is not None
    st_session = await session_asyncio.get_session_without_request_response(access_token)
    assert st_session is not None
    payload = st_session.get_access_token_payload()
    assert payload["auth_level"] == "guest"
    assert payload["is_anonymous"]["v"] is True
    metadata = await usermetadata_asyncio.get_user_metadata(st_session.get_user_id())
    assert metadata.metadata["original_rownd_user"]["attributes"]["rownd:app_variants"] == [
        "variant_123"
    ]


async def test_guest_login_uses_instant_provider_for_instant_auth_level(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, plugin_config={
        "app_config": {"signInMethods": [{"method": "anonymous", "type": "instant"}]},
    })

    res = client.post(
        "/auth/plugin/rownd/guest",
        headers={"Content-Type": "application/json", **session_headers()},
        json={"auth_level": "instant"},
    )

    assert res.status_code == 200
    access_token = res.headers.get("st-access-token")
    assert access_token is not None
    st_session = await session_asyncio.get_session_without_request_response(access_token)
    assert st_session is not None
    payload = st_session.get_access_token_payload()
    user = await get_user(st_session.get_user_id())

    assert payload["auth_level"] == "instant"
    assert "anonymous_id" not in payload
    assert user is not None
    assert user.login_methods[0].third_party is not None
    assert user.login_methods[0].third_party.id == "instant"


async def test_creates_confirmation_bypass_magic_link_for_allowlisted_redirect(
    core_url: str, rownd_client: MockRowndClient
):
    make_client(
        core_url,
        rownd_client,
        plugin_config={
            "client_domains": {"browser_local": "http://localhost:3000"},
            "cross_device_confirmation_bypass": {
                "allowed_redirect_paths": ["/profile?tab=security"],
            },
        },
    )

    link = await create_magic_link_with_confirmation_bypass(
        email="bypass@example.com",
        client_domain="browser_local",
        redirect_to_path="http://localhost:3000/profile?tab=security",
        display_context="browser",
    )
    parsed = urlparse(link)
    query = parse_qs(parsed.query)

    assert parsed.scheme == "http"
    assert parsed.netloc == "localhost:3000"
    assert parsed.path == "/account/login"
    assert query["bypassDeviceConfirmation"] == ["true"]
    assert query["redirectToPath"] == ["/profile?tab=security"]
    assert query["clientDomain"] == ["browser_local"]
    assert query["displayContext"] == ["browser"]
    assert parsed.fragment


async def test_confirmation_bypass_magic_link_rejects_unconfigured_allowlist(
    core_url: str, rownd_client: MockRowndClient
):
    make_client(
        core_url,
        rownd_client,
        plugin_config={"client_domains": {"browser": "http://localhost:3000"}},
    )

    with pytest.raises(RowndPluginError, match="allowed_redirect_paths must be configured"):
        await create_magic_link_with_confirmation_bypass(
            email="bypass@example.com",
            redirect_to_path="/profile",
            client_domain="browser",
        )


async def test_confirmation_bypass_validation_endpoint_accepts_allowed_redirect(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "client_domains": {"browser_local": "http://localhost:3000"},
            "cross_device_confirmation_bypass": {"allowed_redirect_paths": ["/profile"]},
        },
    )

    res = client.post(
        "/auth/plugin/passwordless-cross-device-confirmation/validate",
        headers={"Content-Type": "application/json"},
        json={
            "clientDomain": "browser_local",
            "redirectToPath": "http://localhost:3000/profile",
        },
    )

    assert res.status_code == 200
    assert res.json() == {"status": "OK", "bypass": True}


async def test_confirmation_bypass_validation_endpoint_rejects_disallowed_redirect(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "client_domains": {"browser_local": "http://localhost:3000"},
            "cross_device_confirmation_bypass": {"allowed_redirect_paths": ["/profile"]},
        },
    )

    res = client.post(
        "/auth/plugin/passwordless-cross-device-confirmation/validate",
        headers={"Content-Type": "application/json"},
        json={
            "clientDomain": "browser_local",
            "redirectToPath": "https://evil.example.com/profile",
        },
    )

    assert res.status_code == 200
    assert res.json() == {"status": "ERROR", "bypass": False}


async def test_get_user_returns_compatibility_payload(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)
    migrate = migrate_rownd_user(
        client,
        rownd_client,
        "py-compat-user",
        {
            "data": {"user_id": "py-compat-user", "email": "compat@example.com"},
            "verified_data": {"email": True},
            "meta": {"created": "2026-01-01T00:00:00.000Z"},
        },
    )
    access_token = migrate.headers["st-access-token"]

    res = client.get("/auth/plugin/rownd/user", headers=auth_headers(access_token))
    body = res.json()

    assert res.status_code == 200
    assert body["status"] == "OK"
    assert body["rownd_user"] == "py-compat-user"
    assert body["data"]["email"] == "compat@example.com"
    assert body["data"]["first_name"] == ""
    assert body["verified_data"]["email"] == "compat@example.com"
    assert body["state"] == "enabled"
    assert body["auth_level"] == "verified"


async def test_user_endpoint_rejects_without_session(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)

    res = client.get("/auth/plugin/rownd/user")

    assert res.json().get("status") != "OK"


async def test_get_user_returns_payload_for_existing_passwordless_user(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    sign_in = await passwordless_asyncio.signinup(
        "public", "non-migrated@example.com", None, None, {}
    )
    session_res = migrate_rownd_user(
        client,
        rownd_client,
        sign_in.user.id,
        {
            "data": {"user_id": sign_in.user.id, "email": "non-migrated@example.com"},
            "verified_data": {"email": True},
        },
    )
    access_token = session_res.headers["st-access-token"]

    res = client.get("/auth/plugin/rownd/user", headers=auth_headers(access_token))
    body = res.json()

    assert res.status_code == 200
    assert body["rownd_user"] == sign_in.user.id
    assert body["data"]["email"] == "non-migrated@example.com"
    assert body["verified_data"]["email"] == "non-migrated@example.com"


@pytest.mark.parametrize(
    ("provider_id", "field"),
    [("google", "google_id"), ("apple", "apple_id")],
)
async def test_get_user_includes_provider_id_for_thirdparty_only_user(
    core_url: str, rownd_client: MockRowndClient, provider_id: str, field: str
):
    client = make_client(core_url, rownd_client)
    email = "%s-thirdparty-only@example.com" % provider_id
    provider_user_id = "%s-thirdparty-only-id" % provider_id
    result = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id=provider_id,
        third_party_user_id=provider_user_id,
        email=email,
        is_verified=True,
        user_context={},
    )
    result = cast(Any, result)
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", result.recipe_user_id, {}, {}, True
    )

    res = client.get(
        "/auth/plugin/rownd/user", headers=auth_headers(st_session.get_access_token())
    )
    body = res.json()

    assert res.status_code == 200
    assert body["status"] == "OK"
    assert body["rownd_user"] == result.user.id
    assert body["data"]["user_id"] == result.user.id
    assert body["data"]["email"] == email
    assert body["data"][field] == provider_user_id
    assert body["verified_data"]["email"] == email
    assert body["verified_data"][field] == provider_user_id
    assert body["auth_level"] == "verified"


async def test_get_user_includes_provider_id_for_linked_thirdparty_user(
    memory_core_url: str, rownd_client: MockRowndClient
):
    client = make_client(memory_core_url, rownd_client)
    passwordless = await passwordless_asyncio.signinup(
        "public", "linked-thirdparty@example.com", None, None, {}
    )
    thirdparty = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id="google-linked-thirdparty-id",
        email="linked-thirdparty@example.com",
        is_verified=True,
        user_context={},
    )
    thirdparty = cast(Any, thirdparty)
    primary = await accountlinking_asyncio.create_primary_user(passwordless.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"
    link_result = await accountlinking_asyncio.link_accounts(
        thirdparty.recipe_user_id, passwordless.user.id, {}
    )
    assert getattr(link_result, "status", "OK") == "OK"
    await usermetadata_asyncio.update_user_metadata(
        passwordless.user.id,
        {
            "original_rownd_user": {
                "data": {"user_id": passwordless.user.id, "email": "linked-thirdparty@example.com"},
                "verified_data": {"email": True},
            }
        },
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", passwordless.recipe_user_id, {}, {}, True
    )

    res = client.get(
        "/auth/plugin/rownd/user", headers=auth_headers(st_session.get_access_token())
    )
    body = res.json()

    assert res.status_code == 200
    assert body["data"]["google_id"] == "google-linked-thirdparty-id"
    assert body["verified_data"]["google_id"] == "google-linked-thirdparty-id"


async def test_linked_rownd_metadata_survives_primary_metadata_write(
    memory_core_url: str, rownd_client: MockRowndClient
):
    client = make_client(memory_core_url, rownd_client)
    email = "linked-metadata@example.com"
    rownd_user_id = "rownd-linked-metadata"
    passwordless = await passwordless_asyncio.signinup("public", email, None, None, {})
    mapping = await create_user_id_mapping(passwordless.user.id, rownd_user_id, user_context={})
    assert getattr(mapping, "status", "OK") == "OK"
    thirdparty = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id="google-linked-metadata",
        email=email,
        is_verified=True,
        user_context={"rowndDisableAutomaticAccountLinking": True},
    )
    thirdparty = cast(Any, thirdparty)
    await usermetadata_asyncio.update_user_metadata(
        passwordless.user.id, {"primary_metadata": "preserved"}
    )
    await usermetadata_asyncio.update_user_metadata(
        thirdparty.recipe_user_id.get_as_string(),
        {
            "original_rownd_user": {
                "state": "enabled",
                "auth_level": "verified",
                "data": {"user_id": rownd_user_id, "email": email, "first_name": "Jane"},
                "verified_data": {"email": email},
                "attributes": {},
            },
            "secondary_metadata": "preserved",
        },
    )
    primary = await accountlinking_asyncio.create_primary_user(passwordless.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"
    linked = await accountlinking_asyncio.link_accounts(
        thirdparty.recipe_user_id, passwordless.user.id, {}
    )
    assert getattr(linked, "status", "OK") == "OK"
    secondary_before = await usermetadata_asyncio.get_user_metadata(
        thirdparty.recipe_user_id.get_as_string()
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", passwordless.recipe_user_id, {}, {}, True
    )
    headers = auth_headers(st_session.get_access_token())

    user_res = client.get("/auth/plugin/rownd/user", headers=headers)
    update_res = client.put(
        "/auth/plugin/rownd/user/meta",
        headers={**headers, "Content-Type": "application/json"},
        json={"meta": {"profile_note": "updated"}},
    )

    assert user_res.status_code == 200
    assert user_res.json()["rownd_user"] == rownd_user_id
    assert user_res.json()["data"]["first_name"] == "Jane"
    assert user_res.json()["meta"]["primary_metadata"] == "preserved"
    assert user_res.json()["meta"]["secondary_metadata"] == "preserved"
    assert update_res.status_code == 200
    assert update_res.json()["id"] == "rownd-linked-metadata"
    primary_after = await usermetadata_asyncio.get_user_metadata(passwordless.user.id)
    assert primary_after.metadata == {
        "primary_metadata": "preserved",
        "profile_note": "updated",
        "rownd_profile_authoritative_fields": ["profile_note"],
    }
    assert (
        await usermetadata_asyncio.get_user_metadata(thirdparty.recipe_user_id.get_as_string())
    ).metadata == secondary_before.metadata


async def test_verified_thirdparty_login_links_existing_passwordless_account(
    core_url: str, rownd_client: MockRowndClient
):
    make_client(core_url, rownd_client)
    email = "automatic-link-passwordless-thirdparty@example.com"
    initial_count = await get_user_count(tenant_id="public")
    passwordless = await passwordless_asyncio.signinup("public", email, None, None, {})

    thirdparty = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id="automatic-link-google-user",
        email=email,
        is_verified=True,
        user_context={},
    )
    assert getattr(thirdparty, "status", "OK") == "OK"
    thirdparty = cast(Any, thirdparty)

    assert thirdparty.user.id == passwordless.user.id
    assert await get_user_count(tenant_id="public") == initial_count + 1
    linked_user = await get_user(passwordless.user.id)
    assert linked_user is not None
    assert {method.recipe_id for method in linked_user.login_methods} == {
        "passwordless",
        "thirdparty",
    }

    later_login = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id="automatic-link-google-user",
        email=email,
        is_verified=True,
        user_context={},
    )
    assert getattr(later_login, "status", "OK") == "OK"
    later_login = cast(Any, later_login)

    assert later_login.user.id == passwordless.user.id
    assert later_login.recipe_user_id == thirdparty.recipe_user_id
    assert await get_user_count(tenant_id="public") == initial_count + 1


async def test_update_user_data_and_reject_app_owned_fields(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={
            "schema": {
                "first_name": {"display_name": "First name", "type": "string"},
                "employee_id": {
                    "display_name": "Employee ID",
                    "type": "string",
                    "owned_by": "app",
                },
            }
        },
    )
    migrate = migrate_rownd_user(
        client,
        rownd_client,
        "py-update-user",
        {
            "data": {"user_id": "py-update-user", "email": "update@example.com"},
            "verified_data": {"email": True},
        },
    )
    access_token = migrate.headers["st-access-token"]

    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"first_name": "Ada"}},
    )
    reject_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"employee_id": "E-123"}},
    )

    assert update_res.status_code == 200
    assert update_res.json()["data"]["first_name"] == "Ada"
    assert reject_res.status_code == 403
    assert reject_res.json()["message"] == "field is not writable: employee_id"


async def test_user_email_update_stores_pending_verification(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    sign_in = await passwordless_asyncio.signinup(
        "public", "pending-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    access_token = st_session.get_access_token()
    user_id = sign_in.user.id

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": " New-Email@Example.com ", "first_name": "Grace"}},
    )

    assert res.status_code == 200
    body = res.json()
    assert body["email_verification_pending"] is True
    assert body["data"].get("email") != "new-email@example.com"
    assert body["data"]["first_name"] == "Grace"
    assert body["verified_data"]["email"] == "pending-current@example.com"
    metadata = await usermetadata_asyncio.get_user_metadata(user_id)
    assert metadata.metadata["first_name"] == "Grace"
    pending = metadata.metadata["rownd_pending_verification"]
    assert len(pending) == 1
    assert pending[0]["field"] == "email"
    assert pending[0] == {
        "id": pending[0]["id"],
        "field": "email",
        "value": " New-Email@Example.com ",
        "created_at": pending[0]["created_at"],
        "tenantId": "public",
        "purpose": "UPDATE_PASSWORDLESS",
        "initiatingSessionHandle": st_session.get_handle(),
        "verificationRecipeUserId": sign_in.recipe_user_id.get_as_string(),
        "status": "PENDING",
    }

    result = await complete_pending_email_verification(
        sign_in.recipe_user_id,
        "new-email@example.com",
        {},
        "public",
        st_session.get_handle(),
    )

    assert result is not None
    user = await get_user(user_id)
    assert user is not None
    passwordless_methods = [
        method for method in user.login_methods if method.recipe_id == "passwordless"
    ]
    assert {method.email for method in passwordless_methods} == {
        "new-email@example.com",
    }
    canonical_method = next(
        method for method in passwordless_methods if method.email == "new-email@example.com"
    )
    assert canonical_method.recipe_user_id.get_as_string() != sign_in.recipe_user_id.get_as_string()
    metadata = await usermetadata_asyncio.get_user_metadata(user_id)
    assert "original_rownd_user" not in metadata.metadata
    assert canonical_method.verified
    assert metadata.metadata["rownd_email_recipe_user_id"] == (
        canonical_method.recipe_user_id.get_as_string()
    )
    assert metadata.metadata["rownd_email_recipe_user_ids"] == {
        "public": canonical_method.recipe_user_id.get_as_string()
    }
    assert metadata.metadata["rownd_pending_verification"] == []


async def test_completed_email_change_retires_old_credential_without_reserving_address(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        plugin_config={
            "website_domain": "http://website.example.com",
            "cross_device_confirmation_bypass": {"allowed_redirect_paths": ["/profile"]},
        },
    )
    old_email = "retirement-old@example.com"
    new_email = "retirement-new@example.com"
    old_consume_code = await passwordless_asyncio.create_code("public", email=old_email)
    old_resend_code = await passwordless_asyncio.create_code("public", email=old_email)
    sign_in = await passwordless_asyncio.signinup("public", old_email, None, None, {})
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    update = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(st_session.get_access_token()), "Content-Type": "application/json"},
        json={"data": {"email": new_email}},
    )
    assert update.status_code == 200
    completion = await complete_pending_email_verification(
        sign_in.recipe_user_id,
        new_email,
        {},
        "public",
        st_session.get_handle(),
    )
    assert completion is not None
    linked_user = await get_user(sign_in.user.id)
    assert linked_user is not None
    canonical_method = next(method for method in linked_user.login_methods if method.email == new_email)
    assert cast(Any, completion["recipe_user_id"]).get_as_string() == (
        canonical_method.recipe_user_id.get_as_string()
    )
    assert (
        rownd_plugin.rownd_config.get_active_rownd_config().email_change.get("retirement_mode")
        == "enforce"
    )

    old_create = client.post(
        "/auth/signinup/code",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={"email": old_email},
    )
    new_create = client.post(
        "/auth/signinup/code",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={"email": new_email},
    )
    old_consume = client.post(
        "/auth/signinup/code/consume",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "preAuthSessionId": old_consume_code.pre_auth_session_id,
            "linkCode": old_consume_code.link_code,
        },
    )
    old_resend = client.post(
        "/auth/signinup/code/resend",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "deviceId": old_resend_code.device_id,
            "preAuthSessionId": old_resend_code.pre_auth_session_id,
        },
    )
    canonical_code = await passwordless_asyncio.create_code("public", email=new_email)
    canonical_consume = client.post(
        "/auth/signinup/code/consume",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "preAuthSessionId": canonical_code.pre_auth_session_id,
            "linkCode": canonical_code.link_code,
        },
    )
    first_time_code = await passwordless_asyncio.create_code(
        "public", email="retirement-first-time@example.com"
    )
    first_time_consume = client.post(
        "/auth/signinup/code/consume",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "preAuthSessionId": first_time_code.pre_auth_session_id,
            "linkCode": first_time_code.link_code,
        },
    )

    # The combined sign-in/up endpoint can register a new account at a freed
    # address; it must never authenticate the original identity through old codes.
    assert old_create.json()["status"] == "OK"
    assert new_create.json()["status"] == "OK"
    assert old_resend.json()["status"] == "RESTART_FLOW_ERROR"
    assert old_consume.json() == {"status": "RESTART_FLOW_ERROR"}
    assert "st-access-token" not in old_consume.headers
    assert canonical_consume.json()["status"] == "OK"
    assert canonical_consume.headers.get("st-access-token")
    assert first_time_consume.json()["status"] == "OK"
    assert first_time_consume.headers.get("st-access-token")
    fresh_code = await passwordless_asyncio.create_code("public", email=old_email)
    fresh_signup = client.post(
        "/auth/signinup/code/consume",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={"preAuthSessionId": fresh_code.pre_auth_session_id, "linkCode": fresh_code.link_code},
    )
    assert fresh_signup.json()["status"] == "OK"
    assert fresh_signup.json()["user"]["id"] != sign_in.user.id


async def test_guard_mode_blocks_email_change_start(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        plugin_config={"email_change": {"retirement_mode": "guard"}},
    )
    sign_in = await passwordless_asyncio.signinup(
        "public", "guard-start-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )

    response = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(st_session.get_access_token()), "Content-Type": "application/json"},
        json={"data": {"email": "guard-start-target@example.com"}},
    )

    assert response.status_code == 409
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert "rownd_pending_verification" not in metadata.metadata


async def test_guard_http_consume_denies_after_core_postcheck_without_session(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"email_change": {"retirement_mode": "guard"}},
    )
    email = "guard-postcheck-denied@example.com"
    code = await passwordless_asyncio.create_code("public", email=email)
    authorization_count = 0

    async def authorize(*_args: Any, **_kwargs: Any):
        nonlocal authorization_count
        authorization_count += 1
        if authorization_count == 1:
            return EmailCredentialAuthorization(
                EmailCredentialState.ALLOW,
                EmailCredentialReason.NO_OWNER,
            )
        return EmailCredentialAuthorization(
            EmailCredentialState.MALFORMED,
            EmailCredentialReason.OWNER_CHANGED,
        )

    monkeypatch.setattr(impl, "authorize_passwordless_email", authorize)

    response = client.post(
        "/auth/signinup/code/consume",
        headers={"rid": "passwordless", "Content-Type": "application/json"},
        json={
            "preAuthSessionId": code.pre_auth_session_id,
            "linkCode": code.link_code,
        },
    )

    assert response.json() == {"status": "RESTART_FLOW_ERROR"}
    assert "st-access-token" not in response.headers
    assert authorization_count == 2
    owners = await supertokens_list_users_by_account_info(
        "public", AccountInfoInput(email=email), False, {}
    )
    assert len(owners) == 1
    assert await session_asyncio.get_all_session_handles_for_user(
        owners[0].id, True, "public", {}
    ) == []


async def test_guard_http_api_postcheck_revokes_real_returned_session_and_clears_response(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"email_change": {"retirement_mode": "guard"}},
    )
    email = "guard-api-postcheck-denied@example.com"
    code = await passwordless_asyncio.create_code("public", email=email)
    marker_checks: list[tuple[str, str]] = []

    async def reject_api_marker(
        sdk_user_id: str,
        expected_internal_user_id: str,
        _user_context: Any,
    ) -> bool:
        marker_checks.append((sdk_user_id, expected_internal_user_id))
        return False

    monkeypatch.setattr(
        impl,
        "sdk_user_id_matches_internal_target",
        reject_api_marker,
    )

    response = client.post(
        "/auth/signinup/code/consume",
        headers={
            "rid": "passwordless",
            "Content-Type": "application/json",
            "st-auth-mode": "header",
        },
        json={
            "preAuthSessionId": code.pre_auth_session_id,
            "linkCode": code.link_code,
        },
    )

    assert response.json() == {"status": "RESTART_FLOW_ERROR"}
    assert response.headers.get("st-access-token") in {None, "", "remove"}
    assert not response.cookies.get("sAccessToken")
    assert not response.cookies.get("sRefreshToken")
    assert len(marker_checks) == 1
    owners = await supertokens_list_users_by_account_info(
        "public", AccountInfoInput(email=email), False, {}
    )
    assert len(owners) == 1
    assert await session_asyncio.get_all_session_handles_for_user(
        owners[0].id, True, "public", {}
    ) == []


async def test_guard_mode_blocks_pending_completion_before_token_consumption(
    core_url: str, rownd_client: MockRowndClient
):
    delivery_links: list[str] = []
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    sign_in, st_session = await start_native_email_change(
        client,
        "guard-complete-current@example.com",
        "guard-complete-target@example.com",
    )
    query = parse_qs(urlparse(delivery_links[0]).query)
    verify_path = "/auth/user/email/verify?rowndPendingVerificationId=%s" % (
        query["rowndPendingVerificationId"][0]
    )
    headers = {
        **auth_headers(st_session.get_access_token()),
        "Content-Type": "application/json",
        "rid": "emailverification",
    }
    rownd_plugin.rownd_config.get_active_rownd_config().email_change["retirement_mode"] = "guard"

    blocked = client.post(
        verify_path,
        headers=headers,
        json={"method": "token", "token": query["token"][0]},
    )
    rownd_plugin.rownd_config.get_active_rownd_config().email_change["retirement_mode"] = "observe"
    retry = client.post(
        verify_path,
        headers=headers,
        json={"method": "token", "token": query["token"][0]},
    )

    assert blocked.json()["status"] == "GENERAL_ERROR"
    assert retry.json()["status"] == "OK"
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert any(method.email == "guard-complete-target@example.com" for method in user.login_methods)


async def test_fresh_migrated_session_can_start_email_change(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    migrate = migrate_rownd_user(
        client,
        rownd_client,
        "migration-email-change-user",
        {
            "data": {
                "user_id": "migration-email-change-user",
                "email": "migration-current@example.com",
            },
            "verified_data": {"email": True},
        },
    )

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(migrate.headers["st-access-token"]),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "migration-target@example.com"}},
    )

    assert res.status_code == 200
    assert res.json()["status"] == "OK"
    user = await get_user("migration-email-change-user")
    assert user is not None
    mapping = await get_user_id_mapping("migration-email-change-user", "EXTERNAL")
    assert isinstance(mapping, GetUserIdMappingOkResult)
    metadata = await usermetadata_asyncio.get_user_metadata(mapping.supertokens_user_id)
    assert metadata.metadata["rownd_pending_verification"][0]["value"] == (
        "migration-target@example.com"
    )


async def test_repeated_fresh_migrated_sessions_can_start_email_change(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    user_info = {
        "data": {
            "user_id": "repeated-migration-email-user",
            "email": "repeated-migration-current@example.com",
        },
        "verified_data": {"email": True},
    }
    first = migrate_rownd_user(
        client, rownd_client, "repeated-migration-email-user", user_info
    )
    second = migrate_rownd_user(
        client, rownd_client, "repeated-migration-email-user", user_info
    )
    access_tokens = [first.headers["st-access-token"], second.headers["st-access-token"]]
    for index, access_token in enumerate(access_tokens):
        res = client.put(
            "/auth/plugin/rownd/user",
            headers={
                **auth_headers(access_token),
                "Content-Type": "application/json",
            },
            json={"data": {"email": f"repeated-migration-target-{index}@example.com"}},
        )
        assert res.status_code == 200
        assert res.json()["status"] == "OK"


async def test_stale_native_session_cannot_start_email_change(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"email_change": {"max_session_age_seconds": 0.001}},
        enable_email_verification=True,
    )
    sign_in = await passwordless_asyncio.signinup(
        "public", "stale-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    await asyncio.sleep(0.01)

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "stale-target@example.com"}},
    )

    assert res.status_code == 403
    assert res.json()["message"] == "recent authentication is required to change email"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/auth/plugin/rownd/user",
            {
                "data": {"email": "mobile-upgrade-user-target@example.com"},
                "context": {"rowndDisplayContext": "mobile_app"},
            },
        ),
        (
            "/auth/plugin/rownd/user/field?field=email",
            {
                "value": "mobile-upgrade-field-target@example.com",
                "context": {
                    "rowndDisplayContext": "mobile_app",
                    "rowndNativeEmailVerification": False,
                },
            },
        ),
    ],
)
async def test_mobile_email_change_requires_native_verification_before_side_effects(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    body: dict[str, Any],
):
    delivery_links: list[str] = []
    send_calls = 0
    original_send = impl.emailverification_asyncio.send_email_verification_email

    async def capture_send(*args: Any, **kwargs: Any):
        nonlocal send_calls
        send_calls += 1
        return await original_send(*args, **kwargs)

    monkeypatch.setattr(
        impl.emailverification_asyncio,
        "send_email_verification_email",
        capture_send,
    )
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    current_email = (
        "mobile-upgrade-field-current@example.com"
        if "field=email" in path
        else "mobile-upgrade-user-current@example.com"
    )
    sign_in = await passwordless_asyncio.signinup(
        "public", current_email, None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    metadata_before = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)

    response = client.put(
        path,
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json=body,
    )

    assert response.status_code == 426
    assert response.json() == {
        "status": "ERROR",
        "code": 426,
        "message": "native email verification requires a Rownd SDK upgrade",
    }
    metadata_after = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert metadata_after.metadata == metadata_before.metadata
    assert send_calls == 0
    assert delivery_links == []
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert user.login_methods[0].email == current_email


async def test_refresh_preserves_original_authentication_age_for_email_change(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"email_change": {"max_session_age_seconds": 0.001}},
        enable_email_verification=True,
    )
    sign_in = await passwordless_asyncio.signinup(
        "public", "refreshed-stale-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    refresh_token = st_session.get_all_session_tokens_dangerously()["refreshToken"]
    assert refresh_token is not None
    original_info = await session_asyncio.get_session_information(st_session.get_handle())
    assert original_info is not None
    await asyncio.sleep(0.01)

    refreshed = await session_asyncio.refresh_session_without_request_response(
        refresh_token, True
    )
    refreshed_info = await session_asyncio.get_session_information(refreshed.get_handle())
    assert refreshed_info is not None
    assert refreshed.get_handle() == st_session.get_handle()
    assert refreshed_info.time_created == original_info.time_created

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(refreshed.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "refreshed-stale-target@example.com"}},
    )

    assert res.status_code == 403
    assert res.json()["message"] == "recent authentication is required to change email"


async def test_email_change_rejects_global_owner(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    await multitenancy_asyncio.create_or_update_tenant("ownership-tenant", None, {})
    await passwordless_asyncio.signinup(
        "ownership-tenant", "globally-owned@example.com", None, None, {}
    )
    changing_user = await passwordless_asyncio.signinup(
        "public", "ownership-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", changing_user.recipe_user_id, {}, {}, True
    )

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": " GLOBALLY-OWNED@example.com "}},
    )

    assert res.status_code == 409
    assert res.json() == {
        "status": "ERROR",
        "code": 409,
        "message": "email cannot be used for this account",
        "error_code": "EMAIL_CHANGE_EMAIL_UNAVAILABLE",
    }
    metadata = await usermetadata_asyncio.get_user_metadata(changing_user.user.id)
    assert "rownd_pending_verification" not in metadata.metadata


async def test_email_change_rejects_multiple_passwordless_email_methods(
    memory_core_url: str, rownd_client: MockRowndClient
):
    client = make_client(memory_core_url, rownd_client, enable_email_verification=True)
    first = await passwordless_asyncio.signinup(
        "public", "ambiguous-first@example.com", None, None, {}
    )
    second = await passwordless_asyncio.signinup(
        "public", "ambiguous-second@example.com", None, None, {}
    )
    primary = await accountlinking_asyncio.create_primary_user(first.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"
    linked = await accountlinking_asyncio.link_accounts(
        second.recipe_user_id, first.user.id, {}
    )
    assert getattr(linked, "status", "OK") == "OK"
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", first.recipe_user_id, {}, {}, True
    )

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "ambiguous-target@example.com"}},
    )

    assert res.status_code == 409
    assert res.json()["message"] == (
        "the account has multiple email sign-in methods without a canonical method"
    )


async def test_email_change_uses_recorded_canonical_among_multiple_passwordless_methods(
    memory_core_url: str, rownd_client: MockRowndClient
):
    client = make_client(memory_core_url, rownd_client, enable_email_verification=True)
    first = await passwordless_asyncio.signinup(
        "public", "recorded-canonical-first@example.com", None, None, {}
    )
    second = await passwordless_asyncio.signinup(
        "public", "recorded-canonical-second@example.com", None, None, {}
    )
    primary = await accountlinking_asyncio.create_primary_user(first.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"
    linked = await accountlinking_asyncio.link_accounts(second.recipe_user_id, first.user.id, {})
    assert getattr(linked, "status", "OK") == "OK"
    await usermetadata_asyncio.update_user_metadata(
        first.user.id,
        {"rownd_email_recipe_user_ids": {"public": second.recipe_user_id.get_as_string()}},
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", first.recipe_user_id, {}, {}, True
    )

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "recorded-canonical-target@example.com"}},
    )

    assert res.status_code == 200
    metadata = await usermetadata_asyncio.get_user_metadata(first.user.id)
    pending = metadata.metadata["rownd_pending_verification"][0]
    assert pending["verificationRecipeUserId"] == second.recipe_user_id.get_as_string()
    await complete_pending_email_verification(
        second.recipe_user_id,
        "recorded-canonical-target@example.com",
        {},
        "public",
        st_session.get_handle(),
    )
    user = await get_user(first.user.id)
    assert user is not None
    assert {method.email for method in user.login_methods if method.recipe_id == "passwordless"} == {
        "recorded-canonical-target@example.com",
    }


@pytest.mark.parametrize("native_variant", [False, True])
async def test_email_change_finalization_preserves_profile_before_retiring_linked_method(
    memory_core_url: str, rownd_client: MockRowndClient, native_variant: bool,
):
    delivery_links: list[str] = []
    client = make_client(
        memory_core_url, rownd_client, enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    suffix = str(uuid.uuid4())
    primary_method = await passwordless_asyncio.signinup(
        "public", "linked-metadata-primary-" + suffix + "@example.com", None, None, {}
    )
    canonical_method = await passwordless_asyncio.signinup(
        "public", "linked-metadata-canonical-" + suffix + "@example.com", None, None, {}
    )
    primary = await accountlinking_asyncio.create_primary_user(
        primary_method.recipe_user_id, {}
    )
    assert getattr(primary, "status", "OK") == "OK"
    linked = await accountlinking_asyncio.link_accounts(
        canonical_method.recipe_user_id, primary_method.user.id, {}
    )
    assert getattr(linked, "status", "OK") == "OK"
    linked_snapshot = {
        "state": "enabled",
        "auth_level": "verified",
        "data": {
            "user_id": "linked-rownd-user",
            "email": canonical_method.user.emails[0],
            "first_name": "Linked",
            "profile": {"theme": "dark"},
        },
        "verified_data": {"email": canonical_method.user.emails[0]},
        "groups": [{"id": "linked-group"}],
        "meta": {"created": "2026-01-01T00:00:00.000Z"},
    }
    native_metadata = (
        {"original_rownd_user": {"attributes": {"rownd:app_variants": ["native"]}}}
        if native_variant else {}
    )
    linked_recipe_user_id = canonical_method.recipe_user_id.get_as_string()
    await usermetadata_asyncio.update_user_metadata(
        linked_recipe_user_id,
        {
            "original_rownd_user": linked_snapshot,
            "linked_only": "do-not-copy",
        },
    )
    await usermetadata_asyncio.update_user_metadata(
        primary_method.user.id,
        {
            **native_metadata,
            "primary_only": "keep",
            "rownd_email_recipe_user_ids": {
                "public": linked_recipe_user_id,
                "tenant-b": "tenant-b-canonical",
            },
        },
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", primary_method.recipe_user_id, {}, {}, True
    )
    target_email = "linked-metadata-target-" + suffix + "@example.com"

    unchanged_response = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": canonical_method.user.emails[0]}},
    )
    unchanged_primary = await usermetadata_asyncio.get_user_metadata(
        primary_method.user.id
    )
    assert unchanged_response.status_code == 200
    assert unchanged_response.json()["email_verification_pending"] is False
    assert unchanged_primary.metadata.get("original_rownd_user") == native_metadata.get(
        "original_rownd_user"
    )
    assert "linked_only" not in unchanged_primary.metadata

    response = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )

    assert response.status_code == 200
    pending_primary = await usermetadata_asyncio.get_user_metadata(primary_method.user.id)
    assert pending_primary.metadata.get("original_rownd_user") == native_metadata.get(
        "original_rownd_user"
    )
    assert "linked_only" not in pending_primary.metadata
    pending = pending_primary.metadata["rownd_pending_verification"][0]
    assert pending["verificationRecipeUserId"] == linked_recipe_user_id

    query = parse_qs(urlparse(delivery_links[-1]).query)
    completion = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=" + query["rowndPendingVerificationId"][0],
        headers={**auth_headers(st_session.get_access_token()), "rid": "emailverification"},
        json={"method": "token", "token": query["token"][0]},
    )

    assert completion.json() == {"status": "OK"}
    assert completion.headers.get("st-access-token")
    user = await get_user(primary_method.user.id)
    assert user is not None
    target_method = next(method for method in user.login_methods if method.email == target_email)
    primary_metadata = (
        await usermetadata_asyncio.get_user_metadata(primary_method.user.id)
    ).metadata
    original = cast(dict[str, Any], primary_metadata["original_rownd_user"])
    assert original["data"] == {
        **linked_snapshot["data"],
        "email": target_email,
    }
    assert original["verified_data"] == {"email": target_email}
    assert original["groups"] == linked_snapshot["groups"]
    assert original["meta"] == linked_snapshot["meta"]
    if native_variant:
        assert original["attributes"] == {"rownd:app_variants": ["native"]}
    assert target_method.verified
    assert primary_metadata["primary_only"] == "keep"
    assert primary_metadata["rownd_pending_verification"] == []
    assert primary_metadata["rownd_email_recipe_user_ids"] == {
        "public": target_method.recipe_user_id.get_as_string(),
        "tenant-b": "tenant-b-canonical",
    }
    assert "linked_only" not in primary_metadata
    linked_metadata = (
        await usermetadata_asyncio.get_user_metadata(linked_recipe_user_id)
    ).metadata
    assert linked_metadata == {}


@pytest.mark.parametrize("profile", ["valid-stale-primary", "malformed-primary", "conflicting-linked"])
async def test_mapped_profile_email_completion_uses_authoritative_linked_snapshot(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch, profile: str,
):
    links: list[str] = []
    client = make_client(
        core_url, rownd_client, enable_email_verification=True, email_verification_links=links,
    )
    suffix = str(uuid.uuid4())
    rownd_id = "mapped-email-" + suffix
    primary = await passwordless_asyncio.signinup("public", suffix + "@example.com", None)
    native_id = primary.user.id
    mapping = await create_user_id_mapping(native_id, rownd_id, force=False)
    assert getattr(mapping, "status", "OK") == "OK"
    linked = await passwordless_asyncio.signinup("public", "linked-" + suffix + "@example.com", None)
    await accountlinking_asyncio.create_primary_user(primary.recipe_user_id)
    await accountlinking_asyncio.link_accounts(linked.recipe_user_id, rownd_id)
    linked_id = linked.recipe_user_id.get_as_string()
    linked_snapshot = {
        "data": {"user_id": rownd_id, "email": linked.user.emails[0], "name": "Linked"},
        "verified_data": {"email": linked.user.emails[0]},
        "attributes": {"rownd:app_variants": ["linked"]},
    }
    primary_snapshot = {
        "data": {"user_id": "stale-" + suffix},
        "attributes": {"rownd:app_variants": ["primary"]},
    }
    await usermetadata_asyncio.update_user_metadata(native_id, {
        "original_rownd_user": primary_snapshot,
        "ordinary": {"keep": None},
        "rownd_email_recipe_user_ids": {"public": linked_id, "tenant-b": "other-credential"},
    })
    await usermetadata_asyncio.update_user_metadata(linked_id, {"original_rownd_user": linked_snapshot})
    inspection = await impl.inspect_linked_user_metadata(rownd_id, {})
    assert inspection["primary_user_id"] == native_id
    assert inspection["rownd_metadata_source_user_id"] == linked_id
    session = await session_asyncio.create_new_session_without_request_response(
        "public", RecipeUserId(rownd_id), {}, {}, True
    )
    assert session.get_user_id() == rownd_id
    target_email = "target-" + suffix + "@example.com"
    update = client.put(
        "/auth/plugin/rownd/user", headers=auth_headers(session.get_access_token()),
        json={"data": {"email": target_email}},
    )
    assert update.status_code == 200, update.text
    pending = (await usermetadata_asyncio.get_user_metadata(native_id)).metadata["rownd_pending_verification"][0]
    assert pending["initiatingSessionHandle"] == session.get_handle()
    assert pending["verificationRecipeUserId"] == linked_id
    assert pending["tenantId"] == "public"
    if profile == "malformed-primary":
        primary_snapshot = {"data": {}, "attributes": {"rownd:app_variants": ["primary"]}}
        await usermetadata_asyncio.update_user_metadata(native_id, {"original_rownd_user": primary_snapshot})
    elif profile == "conflicting-linked":
        other = await passwordless_asyncio.signinup("public", "other-" + suffix + "@example.com", None)
        await accountlinking_asyncio.link_accounts(other.recipe_user_id, rownd_id)
        await usermetadata_asyncio.update_user_metadata(other.recipe_user_id.get_as_string(), {
            "original_rownd_user": {"data": {"user_id": "unresolved-" + suffix}},
        })
    get_raw = impl.get_raw_user_metadata

    async def read_with_persisted_null(user_id: str, user_context=None):
        metadata = await get_raw(user_id, user_context)
        # The SDK's patch API cannot insert a top-level null; model that persisted read value.
        return {**metadata, "unrelated_top_null": None} if user_id == native_id else metadata

    monkeypatch.setattr(impl, "get_raw_user_metadata", read_with_persisted_null)
    create = AsyncMock(wraps=passwordless_asyncio.signinup)
    revoke = AsyncMock(wraps=session_asyncio.revoke_session)
    revoke_all = AsyncMock(wraps=session_asyncio.revoke_all_sessions_for_user)
    writer = AsyncMock(wraps=usermetadata_asyncio.update_user_metadata)
    monkeypatch.setattr(passwordless_asyncio, "signinup", create)
    monkeypatch.setattr(session_asyncio, "revoke_session", revoke)
    monkeypatch.setattr(session_asyncio, "revoke_all_sessions_for_user", revoke_all)
    monkeypatch.setattr(usermetadata_asyncio, "update_user_metadata", writer)
    query = parse_qs(urlparse(links[-1]).query)
    session_information = await session_asyncio.get_session_information(session.get_handle())
    assert session_information is not None and session_information.user_id == rownd_id
    resolved = await impl.resolve_pending_email_verification_token(
        query["token"][0], query["rowndPendingVerificationId"][0], "public", session, {}
    )
    assert resolved["status"] == "OK", resolved
    completion = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=" + query["rowndPendingVerificationId"][0],
        headers={**auth_headers(session.get_access_token()), "rid": "emailverification"},
        json={"method": "token", "token": query["token"][0]},
    )
    assert completion.status_code == 200
    metadata = (await usermetadata_asyncio.get_user_metadata(native_id)).metadata
    assert metadata["rownd_pending_verification"] == [], completion.text
    assert metadata["ordinary"] == {"keep": None}
    expected_linked = {} if profile == "valid-stale-primary" else {"original_rownd_user": linked_snapshot}
    assert (await usermetadata_asyncio.get_user_metadata(linked_id)).metadata == expected_linked
    if profile != "valid-stale-primary":
        assert completion.json() == {
            "status": "GENERAL_ERROR",
            "message": "the account has %s Rownd metadata" % (
                "malformed" if profile == "malformed-primary" else "conflicting"
            ),
        }
        create.assert_not_awaited()
        revoke.assert_not_awaited()
        revoke_all.assert_not_awaited()
        assert metadata["original_rownd_user"] == primary_snapshot
        assert await session_asyncio.get_session_information(session.get_handle()) is not None
        assert not await emailverification_asyncio.is_email_verified(linked.recipe_user_id, target_email)
        return
    assert completion.json() == {"status": "OK"}
    replacement = await session_asyncio.get_session_without_request_response(completion.headers["st-access-token"])
    assert replacement is not None and replacement.get_user_id() == rownd_id
    assert await session_asyncio.get_session_information(session.get_handle()) is None
    user = await get_user(rownd_id)
    assert user is not None
    canonical = next(method for method in user.login_methods if method.email == target_email)
    assert canonical.verified
    assert replacement.get_recipe_user_id().get_as_string() == canonical.recipe_user_id.get_as_string()
    assert metadata["original_rownd_user"] == {
        **linked_snapshot,
        "data": {**linked_snapshot["data"], "email": target_email},
        "verified_data": {"email": target_email},
        "attributes": {"rownd:app_variants": ["linked", "primary"]},
    }
    assert metadata["rownd_email_recipe_user_ids"] == {
        "public": canonical.recipe_user_id.get_as_string(), "tenant-b": "other-credential",
    }
    final_patch = next(
        call.args[1] for call in writer.await_args_list if "original_rownd_user" in call.args[1]
    )
    assert set(final_patch) == {
        "original_rownd_user",
        "rownd_email_recipe_user_id",
        "rownd_email_recipe_user_ids",
        "rownd_pending_verification",
        "rownd_email_metadata_version",
    }
    assert all("unrelated_top_null" not in call.args[1] for call in writer.await_args_list)


@pytest.mark.parametrize("profile", ["absent", "variant", "existing-id"])
async def test_marked_native_profile_email_completion_preserves_provenance_boundary(
    core_url: str, rownd_client: MockRowndClient, profile: str,
):
    links: list[str] = []
    client = make_client(
        core_url, rownd_client, enable_email_verification=True, email_verification_links=links,
        plugin_config={"sub_brands": {"native": {"id": "native-app"}}},
    )
    suffix = str(uuid.uuid4())
    old_email = suffix + "@example.com"
    new_email = "new-" + old_email
    challenge = await passwordless_asyncio.create_code("public", email=old_email)
    sign_in = client.post(
        "/auth/signinup/code/consume" + ("?app_variant_id=native" if profile == "variant" else ""),
        headers={"rid": "passwordless", **session_headers()},
        json={"preAuthSessionId": challenge.pre_auth_session_id, "linkCode": challenge.link_code},
    )
    assert sign_in.json()["status"] == "OK"
    session = await session_asyncio.get_session_without_request_response(
        sign_in.headers["st-access-token"]
    )
    assert session is not None
    user_id = session.get_user_id()
    original = (
        {"attributes": {"rownd:app_variants": ["native"]}} if profile == "variant" else None
    )
    if profile == "existing-id":
        # A self-ID is not evidence that a persisted snapshot can safely be erased.
        original = {
            "data": {"user_id": user_id, "email": old_email},
            "verified_data": {"email": old_email},
        }
        await usermetadata_asyncio.update_user_metadata(user_id, {"original_rownd_user": original})
    before = (await usermetadata_asyncio.get_user_metadata(user_id)).metadata
    assert before.get("original_rownd_user") == original
    await usermetadata_asyncio.update_user_metadata(user_id, {
        "ordinary": {"keep": [False, None]},
        "rownd_email_recipe_user_ids": {"tenant-b": "other-credential"},
    })
    update = client.put(
        "/auth/plugin/rownd/user", headers=auth_headers(session.get_access_token()),
        json={"data": {"email": new_email}},
    )
    assert update.status_code == 200, update.text
    query = parse_qs(urlparse(links[-1]).query)
    completion = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=" + query["rowndPendingVerificationId"][0],
        headers={**auth_headers(session.get_access_token()), "rid": "emailverification"},
        json={"method": "token", "token": query["token"][0]},
    )
    assert completion.json() == {"status": "OK"}
    replacement = await session_asyncio.get_session_without_request_response(
        completion.headers["st-access-token"]
    )
    assert replacement is not None and replacement.get_user_id() == user_id
    assert replacement.get_handle() != session.get_handle()
    assert await session_asyncio.get_session_information(session.get_handle()) is None
    user = await get_user(user_id)
    assert user is not None
    canonical = next(method for method in user.login_methods if method.email == new_email)
    assert canonical.verified
    assert replacement.get_recipe_user_id().get_as_string() == canonical.recipe_user_id.get_as_string()
    metadata = (await usermetadata_asyncio.get_user_metadata(user_id)).metadata
    assert metadata["ordinary"] == {"keep": [False, None]}
    assert metadata["rownd_pending_verification"] == []
    assert metadata["rownd_email_recipe_user_id"] == canonical.recipe_user_id.get_as_string()
    assert metadata["rownd_email_recipe_user_ids"] == {
        "public": canonical.recipe_user_id.get_as_string(), "tenant-b": "other-credential",
    }
    if profile == "existing-id":
        assert metadata["original_rownd_user"] == {
            "data": {"user_id": user_id, "email": new_email},
            "verified_data": {"email": new_email},
        }
    else:
        assert metadata.get("original_rownd_user") == original
    projected = client.get(
        "/auth/plugin/rownd/user", headers=auth_headers(replacement.get_access_token())
    ).json()
    assert projected["data"]["email"] == new_email
    assert projected["verified_data"]["email"] == new_email
    rownd_profile = {
        "data": {"user_id": "rownd-" + suffix, "email": new_email},
        "verified_data": {"email": new_email},
    }
    source = create_rownd_identity_snapshot(cast(Any, rownd_profile), "public")
    state = await impl.read_fresh_migration_snapshot(source, {})
    disposition = classify_migration_snapshot(state)
    if profile == "existing-id":
        assert disposition.reason is MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER
    else:
        assert disposition.reason is not MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER
        assert all(item.valid for item in state.metadata.values())
        assert disposition.status is MigrationDispositionStatus.REPAIRABLE, disposition
        migration_response = migrate_rownd_user(
            client, rownd_client, "rownd-" + suffix, rownd_profile
        )
        # Session/metadata references can block Core's mapping API, not identity ownership.
        assert_migration_error(migration_response, "CORE_CAPABILITY_REQUIRED", 503, False, "mapping")


@pytest.mark.parametrize("invalid", ["malformed-primary", "malformed-linked", "conflicting"])
async def test_profile_email_metadata_conflict_precedes_credential_and_session_mutations(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch, invalid: str,
):
    links: list[str] = []
    client = make_client(
        core_url, rownd_client, enable_email_verification=True, email_verification_links=links,
    )
    suffix = str(uuid.uuid4())
    target_email = "target-" + suffix + "@example.com"
    sign_in, session = await start_native_email_change(client, suffix + "@example.com", target_email)
    linked = await passwordless_asyncio.signinup("public", "linked-" + suffix + "@example.com", None)
    await accountlinking_asyncio.create_primary_user(sign_in.recipe_user_id)
    await accountlinking_asyncio.link_accounts(linked.recipe_user_id, sign_in.user.id)
    primary_original = (
        {"data": {"email": "missing-id@example.com"}} if invalid == "malformed-primary"
        else {"data": {"user_id": "primary-rownd"}}
    )
    linked_original = (
        {"data": {"user_id": "primary-rownd"}, "verified_data": []}
        if invalid == "malformed-linked" else {"data": {"user_id": "linked-rownd"}}
    )
    await usermetadata_asyncio.update_user_metadata(
        sign_in.user.id, {"original_rownd_user": primary_original}
    )
    await usermetadata_asyncio.update_user_metadata(
        linked.recipe_user_id.get_as_string(), {"original_rownd_user": linked_original}
    )
    create = AsyncMock(wraps=passwordless_asyncio.signinup)
    revoke = AsyncMock(wraps=session_asyncio.revoke_session)
    revoke_all = AsyncMock(wraps=session_asyncio.revoke_all_sessions_for_user)
    monkeypatch.setattr(passwordless_asyncio, "signinup", create)
    monkeypatch.setattr(session_asyncio, "revoke_session", revoke)
    monkeypatch.setattr(session_asyncio, "revoke_all_sessions_for_user", revoke_all)
    query = parse_qs(urlparse(links[-1]).query)
    completion = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=" + query["rowndPendingVerificationId"][0],
        headers={**auth_headers(session.get_access_token()), "rid": "emailverification"},
        json={"method": "token", "token": query["token"][0]},
    )
    assert completion.status_code == 200
    assert completion.json() == {
        "status": "GENERAL_ERROR",
        "message": "the account has %s Rownd metadata" % (
            "conflicting" if invalid == "conflicting" else "malformed"
        ),
    }
    create.assert_not_awaited()
    revoke.assert_not_awaited()
    revoke_all.assert_not_awaited()
    assert await session_asyncio.get_all_session_handles_for_user(sign_in.user.id) == [
        session.get_handle()
    ]
    assert await session_asyncio.get_session_information(session.get_handle()) is not None
    user = await get_user(sign_in.user.id)
    assert user is not None and target_email not in user.emails
    assert not await emailverification_asyncio.is_email_verified(sign_in.recipe_user_id, target_email)
    primary_metadata = (await usermetadata_asyncio.get_user_metadata(sign_in.user.id)).metadata
    assert primary_metadata["original_rownd_user"] == primary_original
    assert primary_metadata["rownd_pending_verification"] == []
    assert (await usermetadata_asyncio.get_user_metadata(
        linked.recipe_user_id.get_as_string()
    )).metadata["original_rownd_user"] == linked_original


async def test_email_update_clears_pending_verification_when_reset_to_current_email(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    sign_in = await passwordless_asyncio.signinup(
        "public", "email-reset-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    access_token = st_session.get_access_token()
    await usermetadata_asyncio.update_user_metadata(
        sign_in.user.id,
        {
            "original_rownd_user": {
                "data": {"user_id": sign_in.user.id, "email": "email-reset-current@example.com"},
                "verified_data": {"email": "email-reset-current@example.com"},
            }
        },
    )

    pending_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": "email-reset-pending@example.com"}},
    )
    reset_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": "email-reset-current@example.com"}},
    )

    assert pending_res.status_code == 200
    assert reset_res.status_code == 200
    assert pending_res.json()["email_verification_pending"] is True
    assert reset_res.json()["email_verification_pending"] is False
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert metadata.metadata["rownd_pending_verification"] == []


async def test_email_field_update_reports_whether_verification_is_pending(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    current_email = "field-pending-current@example.com"
    sign_in = await passwordless_asyncio.signinup(
        "public", current_email, None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    headers = {
        **auth_headers(st_session.get_access_token()),
        "Content-Type": "application/json",
    }

    unchanged = client.put(
        "/auth/plugin/rownd/user/field?field=email",
        headers=headers,
        json={"value": current_email.upper()},
    )
    changed = client.put(
        "/auth/plugin/rownd/user/field?field=email",
        headers=headers,
        json={"value": "field-pending-target@example.com"},
    )

    assert unchanged.status_code == 200
    assert unchanged.json()["email_verification_pending"] is False
    assert changed.status_code == 200
    assert changed.json()["email_verification_pending"] is True


async def test_instant_user_cannot_start_email_verification_when_required(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        plugin_config={"app_config": {"signInMethods": [{"method": "email"}, {"method": "anonymous", "type": "instant"}]}},
        enable_email_verification=True,
        email_verification_mode="REQUIRED",
    )
    guest = client.post(
        "/auth/plugin/rownd/guest",
        headers={"Content-Type": "application/json", **session_headers()},
        json={"auth_level": "instant"},
    )
    access_token = guest.headers["st-access-token"]
    st_session = await session_asyncio.get_session_without_request_response(
        access_token,
        override_global_claim_validators=lambda validators, _session, _user_context: [],
    )
    assert st_session is not None

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": "required-instant@example.com"}},
    )

    assert res.status_code == 409
    body = res.json()
    assert body == {
        "status": "ERROR",
        "code": 409,
        "message": "the account has no passwordless sign-in method",
    }
    metadata = await usermetadata_asyncio.get_user_metadata(st_session.get_user_id())
    assert "rownd_pending_verification" not in metadata.metadata


async def test_required_email_verification_does_not_bypass_missing_session(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_mode="REQUIRED",
    )

    res = client.put(
        "/auth/plugin/rownd/user",
        headers={"Content-Type": "application/json"},
        json={"data": {"email": "missing-session@example.com"}},
    )

    assert res.json().get("status") != "OK"


async def test_instant_profile_email_change_is_rejected(
    memory_core_url: str, rownd_client: MockRowndClient
):
    client = make_client(memory_core_url, rownd_client, enable_email_verification=True, plugin_config={
        "app_config": {"signInMethods": [{"method": "email"}, {"method": "anonymous", "type": "instant"}]},
    })
    guest = client.post(
        "/auth/plugin/rownd/guest",
        headers={"Content-Type": "application/json", **session_headers()},
        json={"auth_level": "instant"},
    )
    access_token = guest.headers["st-access-token"]
    st_session = await session_asyncio.get_session_without_request_response(access_token)
    assert st_session is not None
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": "guest-linked@example.com"}},
    )
    assert update_res.status_code == 409
    assert update_res.json()["message"] == "the account has no passwordless sign-in method"
    user = await get_user(st_session.get_user_id())
    assert user is not None
    assert len(user.login_methods) == 1
    metadata = await usermetadata_asyncio.get_user_metadata(user.id)
    assert "rownd_pending_verification" not in metadata.metadata


async def test_email_verify_route_completes_pending_verification(
    memory_core_url: str, rownd_client: MockRowndClient
):
    client = make_client(memory_core_url, rownd_client, enable_email_verification=True)
    sign_in = await passwordless_asyncio.signinup(
        "public", "route-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    access_token = st_session.get_access_token()

    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": "route-verified@example.com"}},
    )
    assert update_res.status_code == 200
    assert update_res.json()["email_verification_pending"] is True
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    pending_id = metadata.metadata["rownd_pending_verification"][0]["id"]
    token_result = await emailverification_asyncio.create_email_verification_token(
        "public", st_session.get_recipe_user_id(), "route-verified@example.com", {}
    )
    token = getattr(token_result, "token", None)
    assert isinstance(token, str)

    mismatched_res = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=wrong-pending-id",
        headers={
            **auth_headers(access_token),
            "Content-Type": "application/json",
            "rid": "emailverification",
        },
        json={"method": "token", "token": token},
    )
    assert mismatched_res.json() == {
        "status": "GENERAL_ERROR",
        "message": "email change verification requires the initiating session",
    }

    verify_res = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=%s" % pending_id,
        headers={
            **auth_headers(access_token),
            "Content-Type": "application/json",
            "rid": "emailverification",
        },
        json={"method": "token", "token": token},
    )

    assert verify_res.status_code == 200
    assert verify_res.json() == {"status": "OK"}
    replacement_access_token = verify_res.headers.get("st-access-token")
    assert replacement_access_token
    linked_user = await get_user(st_session.get_user_id())
    assert linked_user is not None
    metadata = await usermetadata_asyncio.get_user_metadata(linked_user.id)
    assert metadata.metadata["rownd_pending_verification"] == []
    assert "original_rownd_user" not in metadata.metadata
    canonical_method = next(
        method for method in linked_user.login_methods if method.email == "route-verified@example.com"
    )
    assert canonical_method.verified
    assert metadata.metadata["rownd_email_recipe_user_id"] == (
        canonical_method.recipe_user_id.get_as_string()
    )
    replacement_payload = jwt.decode(
        replacement_access_token, options={"verify_signature": False}
    )
    replacement_session = await session_asyncio.get_session_information(
        replacement_payload["sessionHandle"]
    )
    assert replacement_session is not None
    assert replacement_session.recipe_user_id.get_as_string() == (
        canonical_method.recipe_user_id.get_as_string()
    )


async def test_unmarked_email_verification_is_session_optional_and_does_not_change_profile(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    current_email = "ordinary-pending-current@example.com"
    target_email = "ordinary-pending-target@example.com"
    sign_in = await passwordless_asyncio.signinup("public", current_email, None, None, {})
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert update_res.status_code == 200
    token_result = await emailverification_asyncio.create_email_verification_token(
        "public", sign_in.recipe_user_id, target_email, {}
    )
    token = getattr(token_result, "token", None)
    assert isinstance(token, str)

    verify_res = client.post(
        "/auth/user/email/verify",
        headers={
            "Content-Type": "application/json",
            "rid": "emailverification",
        },
        json={"method": "token", "token": token},
    )

    assert verify_res.json() == {"status": "OK"}
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert user.login_methods[0].email == current_email
    metadata = await usermetadata_asyncio.get_user_metadata(user.id)
    assert len(metadata.metadata["rownd_pending_verification"]) == 1


async def test_route_replacement_session_failure_keeps_verified_email_change(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    delivery_links: list[str] = []
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    current_email = "route-rollback-current@example.com"
    target_email = "route-rollback-target@example.com"
    sign_in = await passwordless_asyncio.signinup("public", current_email, None, None, {})
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert update_res.status_code == 200
    delivered_query = parse_qs(urlparse(delivery_links[0]).query)

    async def fail_replacement_session(*_args: Any, **_kwargs: Any):
        raise RuntimeError("replacement session failed")

    monkeypatch.setattr(
        rownd_plugin.session_asyncio,
        "create_new_session",
        fail_replacement_session,
    )
    verify_res = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=%s"
        % delivered_query["rowndPendingVerificationId"][0],
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
            "rid": "emailverification",
        },
        json={"method": "token", "token": delivered_query["token"][0]},
    )

    assert verify_res.status_code == 200
    assert verify_res.json() == {
        "status": "GENERAL_ERROR",
        "message": "email change completed; sign in again with the verified email",
    }
    assert verify_res.headers.get("front-token") == "remove"
    assert not verify_res.headers.get("st-access-token")
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert {method.email for method in user.login_methods if method.recipe_id == "passwordless"} == {
        target_email
    }
    metadata = await usermetadata_asyncio.get_user_metadata(user.id)
    assert metadata.metadata.get("rownd_pending_verification") == []
    target = next(method for method in user.login_methods if method.email == target_email)
    assert metadata.metadata["rownd_email_recipe_user_ids"]["public"] == target.recipe_user_id.get_as_string()
    assert "original_rownd_user" not in metadata.metadata
    assert target.verified
    assert await session_asyncio.get_all_session_handles_for_user(user.id) == []


@pytest.mark.parametrize(
    ("failure", "stage"),
    [
        ("recovery-tenant", "tenant-lookup"),
        ("deferred-recovery", "apply-recovery-tokens"),
        ("immediate-header", "write-removal-headers"),
        ("deferred-header", "write-deferred-removal-headers"),
        ("queue-sdk", "queue-sdk-clear"),
        ("deferred-sdk", "apply-sdk-clear"),
        ("public-revoke-mutator", "apply-public-revoke-mutator"),
        ("post-commit-tenant", "replacement-tenant-lookup"),
        ("post-commit-authorization", "authorize-replacement"),
    ],
)
async def test_email_change_faults_keep_http_json_error(
    memory_core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    stage: str,
):
    delivery_links: list[str] = []
    client = make_client(
        memory_core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    sign_in, initiating_session = await start_native_email_change(
        client, f"{failure}-current@example.com", f"{failure}-target@example.com"
    )
    query = parse_qs(urlparse(delivery_links[0]).query)
    original_set_header = FastApiResponse.set_header
    original_complete = rownd_plugin.complete_pending_email_verification
    original_create_session = session_asyncio.create_new_session
    recovery_handles: list[str] = []

    def fail(*_args: Any, **_kwargs: Any):
        raise RuntimeError("injected email change fault")

    async def fail_deferred_recovery(*args: Any, **kwargs: Any):
        recovered = await original_create_session(*args, **kwargs)
        recovery_handles.append(recovered.get_handle())
        # Fail after SDK token writes to exercise cleanup of a partial response.
        recovered.response_mutators.append(fail)
        return recovered

    def fail_removal_header(response, name, value):
        if name.lower() == "front-token" and value == "remove":
            fail()
        return original_set_header(response, name, value)

    async def complete(recipe_user_id, _email, _context, _tenant, handle, *_args):
        if failure.startswith("post-commit-"):
            result = await original_complete(
                recipe_user_id, _email, _context, _tenant, handle, *_args
            )
            assert result is not None
            if failure == "post-commit-tenant":
                monkeypatch.setattr(type(initiating_session), "get_tenant_id", fail)
            else:
                monkeypatch.setattr(
                    impl, "authorize_passwordless_email", AsyncMock(side_effect=fail)
                )
            return result
        assert await session_asyncio.revoke_session(handle)
        if failure == "recovery-tenant":
            monkeypatch.setattr(type(initiating_session), "get_tenant_id", fail)
        elif failure == "deferred-recovery":
            monkeypatch.setattr(session_asyncio, "create_new_session", fail_deferred_recovery)
        elif failure == "queue-sdk":
            monkeypatch.setattr(rownd_plugin, "clear_session_response_mutator", fail)
        elif failure == "deferred-sdk":
            monkeypatch.setattr(rownd_plugin, "clear_session_response_mutator", lambda *_: fail)
        elif failure == "public-revoke-mutator":
            monkeypatch.setattr(rownd_plugin, "clear_session_response_mutator", None)
            monkeypatch.setattr(FastApiResponse, "set_header", fail_removal_header)
        else:
            monkeypatch.setattr(rownd_plugin, "clear_session_response_mutator", None)
            monkeypatch.setattr(type(initiating_session), "revoke_session", AsyncMock())
            if failure == "deferred-header":
                def fail_on_second_removal(response, name, value):
                    if name.lower() == "front-token" and value == "remove":
                        monkeypatch.setattr(FastApiResponse, "set_header", fail_removal_header)
                    return original_set_header(response, name, value)

                monkeypatch.setattr(FastApiResponse, "set_header", fail_on_second_removal)
            elif failure == "immediate-header":
                monkeypatch.setattr(FastApiResponse, "set_header", fail_removal_header)
        raise RowndEmailChangeSessionsRevokedError(
            "CONFLICT",
            500,
            "email change could not be completed; try again",
            user_id=sign_in.user.id,
            step="injected-completion-failure",
            recoverable_recipe_user_id=(
                recipe_user_id.get_as_string()
                if failure in {"recovery-tenant", "deferred-recovery"}
                else None
            ),
        )

    monkeypatch.setattr(rownd_plugin, "complete_pending_email_verification", complete)
    verify_res = client.post(
        f"/auth/user/email/verify?rowndPendingVerificationId={query['rowndPendingVerificationId'][0]}",
        headers={**auth_headers(initiating_session.get_access_token()), "rid": "emailverification"},
        json={"method": "token", "token": query["token"][0]},
    )

    assert verify_res.status_code == 200
    assert verify_res.headers["content-type"].split(";")[0] == "application/json"
    assert verify_res.json() == {
        "status": "GENERAL_ERROR",
        "message": (
            "email change completed; sign in again with the verified email"
            if failure.startswith("post-commit-")
            else "email change could not be completed; try again"
        ),
    }
    assert f"stage={stage}" in caplog.text
    assert not verify_res.headers.get("st-access-token")
    if failure in {"recovery-tenant", "deferred-recovery", "queue-sdk", "deferred-sdk"} or (
        failure.startswith("post-commit-")
    ):
        assert verify_res.headers["front-token"] == "remove"
    if failure == "deferred-recovery":
        assert len(recovery_handles) == 1
        assert not verify_res.headers.get("st-refresh-token")
        assert await session_asyncio.get_session_information(recovery_handles[0]) is None


@pytest.mark.parametrize("pending_cleanup_fails", [False, True])
async def test_email_change_loser_does_not_revoke_other_sessions_or_clear_client(
    memory_core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
    pending_cleanup_fails: bool,
):
    delivery_links: list[str] = []
    client = make_client(
        memory_core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    sign_in, initiating_session = await start_native_email_change(
        client,
        f"revoke-loser-{pending_cleanup_fails}-current@example.com",
        f"revoke-loser-{pending_cleanup_fails}-target@example.com",
    )
    other_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    query = parse_qs(urlparse(delivery_links[0]).query)
    original_revoke = session_asyncio.revoke_session

    async def lose_revoke(handle, context):
        assert handle == initiating_session.get_handle()
        assert await original_revoke(handle, context)
        return False

    revoke = AsyncMock(side_effect=lose_revoke)
    revoke_all = AsyncMock(wraps=session_asyncio.revoke_all_sessions_for_user)
    monkeypatch.setattr(impl.session_asyncio, "revoke_session", revoke)
    monkeypatch.setattr(impl.session_asyncio, "revoke_all_sessions_for_user", revoke_all)
    if pending_cleanup_fails:
        monkeypatch.setattr(
            impl, "cleanup_pending_email_verification", AsyncMock(side_effect=RuntimeError)
        )
    verify_res = client.post(
        f"/auth/user/email/verify?rowndPendingVerificationId={query['rowndPendingVerificationId'][0]}",
        headers={**auth_headers(initiating_session.get_access_token()), "rid": "emailverification"},
        json={"method": "token", "token": query["token"][0]},
    )

    revoke.assert_awaited_once()
    revoke_all.assert_not_awaited()
    assert verify_res.status_code == 200
    assert verify_res.headers["content-type"].split(";")[0] == "application/json"
    assert verify_res.json() == {
        "status": "GENERAL_ERROR",
        "message": "email change session is no longer active; start the email change again",
    }
    assert verify_res.headers.get("front-token") != "remove"
    assert await session_asyncio.get_session_information(other_session.get_handle()) is not None


async def test_marked_email_change_fails_closed_when_target_becomes_owned_before_completion(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    delivery_links: list[str] = []
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    current_email = "ownership-race-current@example.com"
    target_email = "ownership-race-target@example.com"
    sign_in = await passwordless_asyncio.signinup(
        "public", current_email, None, None, {}
    )
    initiating_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )

    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(initiating_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert update_res.status_code == 200
    assert len(delivery_links) == 1
    delivered_query = parse_qs(urlparse(delivery_links[0]).query)
    original_assert_email_available = impl.assert_email_available_for_user
    new_owner: Any = None

    async def claim_email_after_completion_preflight(*args: Any, **kwargs: Any):
        nonlocal new_owner
        await original_assert_email_available(*args, **kwargs)
        new_owner = await passwordless_asyncio.signinup(
            "public", target_email, None, None, {}
        )

    monkeypatch.setattr(
        impl, "assert_email_available_for_user", claim_email_after_completion_preflight
    )

    verify_res = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=%s"
        % delivered_query["rowndPendingVerificationId"][0],
        headers={
            **auth_headers(initiating_session.get_access_token()),
            "Content-Type": "application/json",
            "rid": "emailverification",
        },
        json={"method": "token", "token": delivered_query["token"][0]},
    )

    assert verify_res.json() == {
        "status": "GENERAL_ERROR",
        "message": "email cannot be used for this account",
        "error_code": "EMAIL_CHANGE_EMAIL_UNAVAILABLE",
    }
    unchanged_user = await get_user(sign_in.user.id)
    assert unchanged_user is not None
    assert unchanged_user.login_methods[0].email == current_email
    owner = await get_user(new_owner.user.id)
    assert owner is not None
    assert owner.login_methods[0].email == target_email
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert metadata.metadata["rownd_pending_verification"] == []
    assert not await emailverification_asyncio.is_email_verified(
        sign_in.recipe_user_id, target_email
    )
    # Completion revoked every session, then restored only the initiating identity.
    restored_access = verify_res.headers.get("st-access-token")
    assert restored_access
    restored = await session_asyncio.get_session_without_request_response(restored_access)
    assert restored is not None
    assert restored.get_recipe_user_id().get_as_string() == (
        sign_in.recipe_user_id.get_as_string()
    )
    assert await session_asyncio.get_all_session_handles_for_user(
        sign_in.user.id, True, None, {}
    ) == [restored.get_handle()]


async def test_add_passwordless_finalization_failure_removes_created_method_and_cleans_security_state(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    delivery_links: list[str] = []
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    target_email = "add-passwordless-finalization@example.com"
    third_party = cast(
        Any,
        await thirdparty_asyncio.manually_create_or_update_user(
            tenant_id="public",
            third_party_id="google",
            third_party_user_id="add-passwordless-finalization-google",
            email="add-passwordless-provider@example.com",
            is_verified=True,
            user_context={},
        ),
    )
    initiating_session = await session_asyncio.create_new_session_without_request_response(
        "public", third_party.recipe_user_id, {}, {}, True
    )
    await session_asyncio.create_new_session_without_request_response(
        "public", third_party.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(initiating_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert update_res.status_code == 200
    assert len(delivery_links) == 1
    delivered_query = parse_qs(urlparse(delivery_links[0]).query)
    original_update_user_metadata = impl.usermetadata_asyncio.update_user_metadata
    linked_method_seen = False

    async def fail_finalization(user_id: str, metadata_update: dict, *args: Any, **kwargs: Any):
        nonlocal linked_method_seen
        if "rownd_email_recipe_user_id" in metadata_update:
            user_at_failure = await get_user(user_id)
            linked_method_seen = user_at_failure is not None and any(
                method.recipe_id == "passwordless" and method.email == target_email
                for method in user_at_failure.login_methods
            )
            raise RuntimeError("email metadata finalization failed")
        return await original_update_user_metadata(user_id, metadata_update, *args, **kwargs)

    monkeypatch.setattr(
        impl.usermetadata_asyncio, "update_user_metadata", fail_finalization
    )
    verify_res = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=%s"
        % delivered_query["rowndPendingVerificationId"][0],
        headers={
            **auth_headers(initiating_session.get_access_token()),
            "Content-Type": "application/json",
            "rid": "emailverification",
        },
        json={"method": "token", "token": delivered_query["token"][0]},
    )

    assert verify_res.status_code == 200
    assert verify_res.json() == {
        "status": "GENERAL_ERROR",
        "message": "email change could not be completed; try again",
    }
    assert linked_method_seen is True
    compensated_user = await get_user(third_party.user.id)
    assert compensated_user is not None
    assert len(compensated_user.login_methods) == 1
    assert compensated_user.login_methods[0].recipe_id == "thirdparty"
    metadata = await usermetadata_asyncio.get_user_metadata(third_party.user.id)
    assert metadata.metadata.get("rownd_pending_verification") == []
    assert await supertokens_list_users_by_account_info(
        "public", AccountInfoInput(email=target_email), False, {}
    ) == []
    assert not await emailverification_asyncio.is_email_verified(
        third_party.recipe_user_id, target_email
    )
    restored_access = verify_res.headers.get("st-access-token")
    assert restored_access
    restored = await session_asyncio.get_session_without_request_response(restored_access)
    assert restored is not None
    assert restored.get_recipe_user_id().get_as_string() == (
        third_party.recipe_user_id.get_as_string()
    )
    assert await session_asyncio.get_all_session_handles_for_user(
        third_party.user.id, True, None, {}
    ) == [restored.get_handle()]


@pytest.mark.parametrize("callback_session", ["missing", "revoked", "different"])
async def test_marked_verification_rejects_invalid_callback_session_before_token_consumption(
    core_url: str,
    rownd_client: MockRowndClient,
    callback_session: str,
):
    delivery_links: list[str] = []
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    current_email = "marked-%s-current@example.com" % callback_session
    target_email = "marked-%s-target@example.com" % callback_session
    sign_in = await passwordless_asyncio.signinup(
        "public", current_email, None, None, {}
    )
    initiating_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(initiating_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert update_res.status_code == 200
    delivered_query = parse_qs(urlparse(delivery_links[0]).query)
    marker = delivered_query["rowndPendingVerificationId"][0]
    token = delivered_query["token"][0]
    callback_headers = {"Content-Type": "application/json", "rid": "emailverification"}
    if callback_session == "different":
        different_session = await session_asyncio.create_new_session_without_request_response(
            "public", sign_in.recipe_user_id, {}, {}, True
        )
        callback_headers.update(auth_headers(different_session.get_access_token()))
        callback_headers["rid"] = "emailverification"
    elif callback_session == "revoked":
        assert await session_asyncio.revoke_session(initiating_session.get_handle())
        callback_headers.update(auth_headers(initiating_session.get_access_token()))
        callback_headers["rid"] = "emailverification"

    rejected_res = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=%s" % marker,
        headers=callback_headers,
        json={"method": "token", "token": token},
    )
    assert rejected_res.json().get("status") != "OK"

    if callback_session == "revoked":
        retry_headers = {"Content-Type": "application/json", "rid": "emailverification"}
        retry_path = "/auth/user/email/verify"
    else:
        retry_headers = {
            **auth_headers(initiating_session.get_access_token()),
            "Content-Type": "application/json",
            "rid": "emailverification",
        }
        retry_path = "/auth/user/email/verify?rowndPendingVerificationId=%s" % marker
    retry_res = client.post(
        retry_path,
        headers=retry_headers,
        json={"method": "token", "token": token},
    )
    assert retry_res.json() == {"status": "OK"}


async def test_completion_session_lookup_failure_preserves_pending_and_session(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    current_email = "committing-failure-current@example.com"
    target_email = "committing-failure-target@example.com"
    sign_in, st_session = await start_native_email_change(
        client, current_email, target_email
    )
    status_at_failure: Optional[str] = None
    original_get_session_information = impl.session_asyncio.get_session_information

    async def fail_session_lookup(*_args: Any, **_kwargs: Any):
        nonlocal status_at_failure
        metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
        status_at_failure = metadata.metadata["rownd_pending_verification"][0]["status"]
        raise RuntimeError("session lookup unavailable")

    monkeypatch.setattr(
        impl.session_asyncio, "get_session_information", fail_session_lookup
    )
    with pytest.raises(RuntimeError, match="session lookup unavailable"):
        await complete_pending_email_verification(
            sign_in.recipe_user_id,
            target_email,
            {},
            "public",
            st_session.get_handle(),
        )

    assert status_at_failure == "PENDING"
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert user.login_methods[0].email == current_email
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert metadata.metadata["rownd_pending_verification"][0]["status"] == "PENDING"
    monkeypatch.setattr(
        impl.session_asyncio, "get_session_information", original_get_session_information
    )
    assert await session_asyncio.get_session_information(st_session.get_handle()) is not None


async def test_later_completion_failure_retains_plan_for_forward_recovery(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    current_email = "credential-rollback-current@example.com"
    target_email = "credential-rollback-target@example.com"
    sign_in, st_session = await start_native_email_change(
        client, current_email, target_email
    )
    original_revoke_all = impl.session_asyncio.revoke_all_sessions_for_user
    revoke_count = 0
    email_at_failure: Optional[str] = None

    async def fail_second_revocation(*args: Any, **kwargs: Any):
        nonlocal revoke_count, email_at_failure
        revoke_count += 1
        if revoke_count == 2:
            user = await get_user(sign_in.user.id)
            assert user is not None
            email_at_failure = user.login_methods[0].email
            raise RuntimeError("second account revocation failed")
        return await original_revoke_all(*args, **kwargs)

    monkeypatch.setattr(
        impl.session_asyncio, "revoke_all_sessions_for_user", fail_second_revocation
    )
    with pytest.raises(RowndEmailChangeError, match="cleanup incomplete"):
        await complete_pending_email_verification(
            sign_in.recipe_user_id,
            target_email,
            {},
            "public",
            st_session.get_handle(),
        )

    assert revoke_count == 3
    assert email_at_failure == target_email
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert {method.email for method in user.login_methods if method.recipe_id == "passwordless"} == {
        target_email
    }
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    plan = metadata.metadata["rownd_pending_verification"][0]
    assert plan["status"] == "COMMITTING"
    assert await session_asyncio.get_all_session_handles_for_user(
        sign_in.user.id, True, None, {}
    ) == []
    with pytest.raises(RowndEmailChangeError, match="cleanup incomplete"):
        await complete_pending_email_verification(
            sign_in.recipe_user_id, target_email, {}, "public", st_session.get_handle(),
        )
    assert (await usermetadata_asyncio.get_user_metadata(user.id)).metadata["rownd_pending_verification"] == [plan]
    await impl.reconcile_committing_email_verification(user.id, plan, {})
    assert (await usermetadata_asyncio.get_user_metadata(user.id)).metadata["rownd_pending_verification"] == []


async def test_completion_revokes_session_raced_between_account_revocations(
    core_url: str,
    rownd_client: MockRowndClient,
    monkeypatch: pytest.MonkeyPatch,
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    current_email = "revocation-race-current@example.com"
    target_email = "revocation-race-target@example.com"
    sign_in, st_session = await start_native_email_change(
        client, current_email, target_email
    )
    original_revoke_all = impl.session_asyncio.revoke_all_sessions_for_user
    revoke_count = 0
    raced_session_handle: Optional[str] = None

    async def create_raced_session(*args: Any, **kwargs: Any):
        nonlocal revoke_count, raced_session_handle
        result = await original_revoke_all(*args, **kwargs)
        revoke_count += 1
        if revoke_count == 1:
            # Credential consumption may have completed before the commit fence.
            raced_session = await session_asyncio.create_new_session_without_request_response(
                "public", sign_in.recipe_user_id, {}, {}, True
            )
            raced_session_handle = raced_session.get_handle()
        return result

    monkeypatch.setattr(
        impl.session_asyncio, "revoke_all_sessions_for_user", create_raced_session
    )
    result = await complete_pending_email_verification(
        sign_in.recipe_user_id,
        target_email,
        {},
        "public",
        st_session.get_handle(),
    )

    assert result is not None
    assert revoke_count == 2
    assert raced_session_handle is not None
    assert await session_asyncio.get_session_information(raced_session_handle) is None
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert {method.email for method in user.login_methods if method.recipe_id == "passwordless"} == {
        target_email,
    }


async def test_email_verification_rejects_revoked_initiating_session(
    memory_core_url: str, rownd_client: MockRowndClient
):
    client = make_client(memory_core_url, rownd_client, enable_email_verification=True)
    sign_in = await passwordless_asyncio.signinup(
        "public", "revoked-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    access_token = st_session.get_access_token()
    old_session_handle = st_session.get_handle()
    verified_email = "revoked-target@example.com"

    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": verified_email}},
    )
    assert update_res.status_code == 200

    assert await session_asyncio.revoke_session(old_session_handle)
    with pytest.raises(RowndEmailChangeError, match="email change session is no longer active"):
        await complete_pending_email_verification(
            sign_in.recipe_user_id,
            verified_email,
            {},
            "public",
            old_session_handle,
        )
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert user.login_methods[0].email == "revoked-current@example.com"
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert metadata.metadata["rownd_pending_verification"] == []


async def test_email_verification_rejects_unsupported_pending_purpose(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    current_email = "unsupported-purpose-current@example.com"
    target_email = "unsupported-purpose-target@example.com"
    sign_in, st_session = await start_native_email_change(client, current_email, target_email)
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    pending = metadata.metadata["rownd_pending_verification"][0]
    await usermetadata_asyncio.update_user_metadata(
        sign_in.user.id,
        {"rownd_pending_verification": [{**pending, "purpose": "UPGRADE_GUEST"}]},
    )

    with pytest.raises(RowndEmailChangeError, match="email change session is no longer active"):
        await complete_pending_email_verification(
            sign_in.recipe_user_id, target_email, {}, "public", st_session.get_handle()
        )

    user = await get_user(sign_in.user.id)
    assert user is not None
    assert user.login_methods[0].email == current_email
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert metadata.metadata["rownd_pending_verification"] == []


async def test_email_verification_rejects_detached_initiating_method(
    core_url: str, rownd_client: MockRowndClient, monkeypatch: pytest.MonkeyPatch
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    current_email = "detached-session-current@example.com"
    target_email = "detached-session-target@example.com"
    sign_in, st_session = await start_native_email_change(client, current_email, target_email)
    original_get_user = impl.get_user
    get_user_calls = 0

    async def get_user_with_detached_method(*args: Any, **kwargs: Any):
        nonlocal get_user_calls
        user = await original_get_user(*args, **kwargs)
        get_user_calls += 1
        if get_user_calls == 2 and user is not None:
            return SimpleNamespace(
                id=user.id, is_primary_user=user.is_primary_user, login_methods=[]
            )
        return user

    monkeypatch.setattr(impl, "get_user", get_user_with_detached_method)
    with pytest.raises(RowndEmailChangeError, match="email change session is no longer active"):
        await complete_pending_email_verification(
            sign_in.recipe_user_id, target_email, {}, "public", st_session.get_handle()
        )

    monkeypatch.setattr(impl, "get_user", original_get_user)
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert user.login_methods[0].email == current_email


async def test_email_verification_rejects_changed_passwordless_topology(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    target_email = "topology-target@example.com"
    third_party = cast(
        Any,
        await thirdparty_asyncio.manually_create_or_update_user(
            tenant_id="public",
            third_party_id="google",
            third_party_user_id="topology-google-user",
            email="topology-google@example.com",
            is_verified=True,
            user_context={},
        ),
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", third_party.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert update_res.status_code == 200
    primary = await accountlinking_asyncio.create_primary_user(third_party.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"
    passwordless = await passwordless_asyncio.signinup(
        "public", "topology-added@example.com", None, None, {}
    )
    linked = await accountlinking_asyncio.link_accounts(
        passwordless.recipe_user_id, third_party.user.id, {}
    )
    assert getattr(linked, "status", "OK") == "OK"

    with pytest.raises(
        RowndEmailChangeError,
        match="email change session is no longer active",
    ):
        await complete_pending_email_verification(
            third_party.recipe_user_id, target_email, {}, "public", st_session.get_handle()
        )

    user = await get_user(third_party.user.id)
    assert user is not None
    assert all(method.email != target_email for method in user.login_methods)


@pytest.mark.parametrize("mixed_method", ["guest", "emailpassword"])
async def test_email_change_rejects_mixed_non_passwordless_topology(
    core_url: str,
    rownd_client: MockRowndClient,
    mixed_method: str,
):
    delivery_links: list[str] = []
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
        enable_email_password=mixed_method == "emailpassword",
    )
    third_party = cast(
        Any,
        await thirdparty_asyncio.manually_create_or_update_user(
            tenant_id="public",
            third_party_id="google",
            third_party_user_id="mixed-%s-google" % mixed_method,
            email="mixed-%s-google@example.com" % mixed_method,
            is_verified=True,
            user_context={},
        ),
    )
    primary = await accountlinking_asyncio.create_primary_user(
        third_party.recipe_user_id, {}
    )
    assert getattr(primary, "status", "OK") == "OK"
    if mixed_method == "guest":
        additional_method = cast(
            Any,
            await thirdparty_asyncio.manually_create_or_update_user(
                tenant_id="public",
                third_party_id="guest",
                third_party_user_id="mixed-guest-id",
                email="mixed-guest@anonymous.local",
                is_verified=False,
                user_context={},
            ),
        )
    else:
        additional_method = cast(
            Any,
            await emailpassword_asyncio.sign_up(
                "public",
                "mixed-emailpassword@example.com",
                "correct horse battery staple",
                None,
                {},
            ),
        )
    linked = await accountlinking_asyncio.link_accounts(
        additional_method.recipe_user_id, third_party.user.id, {}
    )
    assert getattr(linked, "status", "OK") == "OK"
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", third_party.recipe_user_id, {}, {}, True
    )

    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "mixed-%s-target@example.com" % mixed_method}},
    )

    assert update_res.status_code == 409
    assert update_res.json()["message"] == "the account has no passwordless sign-in method"
    metadata = await usermetadata_asyncio.get_user_metadata(third_party.user.id)
    assert "rownd_pending_verification" not in metadata.metadata
    assert delivery_links == []


async def test_replacing_legacy_pending_verification_revokes_tokens_for_all_methods(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    current_email = "legacy-revocation-current@example.com"
    old_target_email = "legacy-revocation-old@example.com"
    sign_in, st_session = await start_native_email_change(
        client, current_email, old_target_email
    )
    primary = await accountlinking_asyncio.create_primary_user(sign_in.recipe_user_id, {})
    assert getattr(primary, "status", "OK") == "OK"
    third_party = cast(
        Any,
        await thirdparty_asyncio.manually_create_or_update_user(
            tenant_id="public",
            third_party_id="google",
            third_party_user_id="legacy-revocation-google-user",
            email="legacy-revocation-google@example.com",
            is_verified=True,
            user_context={},
        ),
    )
    linked = await accountlinking_asyncio.link_accounts(
        third_party.recipe_user_id, sign_in.user.id, {}
    )
    assert getattr(linked, "status", "OK") == "OK"
    token_result = await emailverification_asyncio.create_email_verification_token(
        "public", third_party.recipe_user_id, old_target_email, {}
    )
    token = getattr(token_result, "token", None)
    assert isinstance(token, str)
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    pending = metadata.metadata["rownd_pending_verification"][0]
    legacy_pending = {
        key: value
        for key, value in pending.items()
        if key not in {"verificationRecipeUserId", "status"}
    }
    await usermetadata_asyncio.update_user_metadata(
        sign_in.user.id, {"rownd_pending_verification": [legacy_pending]}
    )

    replacement_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "legacy-revocation-new@example.com"}},
    )

    assert replacement_res.status_code == 200
    verification_result = await emailverification_asyncio.verify_email_using_token(
        "public", token, False, {}
    )
    assert verification_result.__class__.__name__ == "VerifyEmailUsingTokenInvalidTokenError"


async def test_email_verification_completes_valid_legacy_pending_record_without_status(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    target_email = "legacy-completion-target@example.com"
    sign_in, st_session = await start_native_email_change(
        client, "legacy-completion-current@example.com", target_email
    )
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    pending = metadata.metadata["rownd_pending_verification"][0]
    legacy_pending = {
        key: pending[key]
        for key in (
            "id",
            "field",
            "value",
            "created_at",
            "tenantId",
            "purpose",
            "initiatingSessionHandle",
            "verificationRecipeUserId",
        )
    }
    await usermetadata_asyncio.update_user_metadata(
        sign_in.user.id, {"rownd_pending_verification": [legacy_pending]}
    )

    result = await complete_pending_email_verification(
        sign_in.recipe_user_id,
        target_email,
        {},
        "public",
        st_session.get_handle(),
    )

    assert result is not None
    user = await get_user(sign_in.user.id)
    assert user is not None
    assert {method.email for method in user.login_methods if method.recipe_id == "passwordless"} == {
        target_email,
    }
    canonical_method = next(method for method in user.login_methods if method.email == target_email)
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert "original_rownd_user" not in metadata.metadata
    assert canonical_method.verified
    assert metadata.metadata["rownd_email_recipe_user_id"] == (
        canonical_method.recipe_user_id.get_as_string()
    )
    assert metadata.metadata["rownd_pending_verification"] == []


async def test_email_update_replaces_only_pending_email_entry(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    sign_in = await passwordless_asyncio.signinup(
        "public", "replace-pending-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    access_token = st_session.get_access_token()
    user_id = sign_in.user.id

    old_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": "old-pending@example.com"}},
    )
    assert old_res.status_code == 200
    metadata = await usermetadata_asyncio.get_user_metadata(user_id)
    old_pending = metadata.metadata["rownd_pending_verification"][0]
    await usermetadata_asyncio.update_user_metadata(
        user_id,
        {
            **metadata.metadata,
            "rownd_pending_verification": [
                old_pending,
                {
                    "id": "phone-pending",
                    "field": "phone_number",
                    "value": "+15555550123",
                    "created_at": "2026-01-01T00:00:00Z",
                },
            ],
        },
    )

    new_res = client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"email": "new-pending@example.com"}},
    )

    assert new_res.status_code == 200
    metadata = await usermetadata_asyncio.get_user_metadata(user_id)
    pending = metadata.metadata["rownd_pending_verification"]
    assert len(pending) == 2
    assert pending[0] == {
        "id": "phone-pending",
        "field": "phone_number",
        "value": "+15555550123",
        "created_at": "2026-01-01T00:00:00Z",
    }
    assert pending[1]["field"] == "email"
    assert pending[1]["value"] == "new-pending@example.com"


async def test_email_verification_removes_duplicate_matching_pending_entries(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    sign_in = await passwordless_asyncio.signinup(
        "public", "duplicate-pending-current@example.com", None, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "duplicate-target@example.com"}},
    )
    assert update_res.status_code == 200
    pending_metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    pending = pending_metadata.metadata["rownd_pending_verification"][0]
    await usermetadata_asyncio.update_user_metadata(
        sign_in.user.id,
        {
            "rownd_pending_verification": [
                pending,
                {**pending, "id": "duplicate-email-2"},
                {
                    "id": "future-phone",
                    "field": "phone_number",
                    "value": "+15555550123",
                    "created_at": "2026-01-01T00:00:00Z",
                },
            ]
        },
    )

    await complete_pending_email_verification(
        sign_in.recipe_user_id,
        "duplicate-target@example.com",
        {},
        "public",
        st_session.get_handle(),
    )

    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert metadata.metadata["rownd_pending_verification"] == [
        {
            "id": "future-phone",
            "field": "phone_number",
            "value": "+15555550123",
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]


@pytest.mark.parametrize("authenticated_recipe", ["passwordless", "thirdparty"])
async def test_linked_guest_claims_keep_exact_anonymous_id_but_clear_anonymous_flags(
    memory_core_url: str,
    rownd_client: MockRowndClient,
    authenticated_recipe: str,
):
    client = make_client(memory_core_url, rownd_client, plugin_config={
        "app_config": {"signInMethods": [{"method": "anonymous", "type": "guest"}]},
    })
    guest = client.post(
        "/auth/plugin/rownd/guest",
        headers={"Content-Type": "application/json", **session_headers()},
        json={"auth_level": "guest"},
    )
    access_token = guest.headers["st-access-token"]
    st_session = await session_asyncio.get_session_without_request_response(access_token)
    assert st_session is not None
    pre_link_payload = st_session.get_access_token_payload()
    anonymous_id = pre_link_payload["anonymous_id"]
    if authenticated_recipe == "passwordless":
        authenticated_result = await passwordless_asyncio.signinup(
            "public", "linked@example.com", None, None, {}
        )
    else:
        authenticated_result = await thirdparty_asyncio.manually_create_or_update_user(
            "public", "google", "linked-google-id", "linked-google@example.com", True, None, {}
        )
    authenticated_result = cast(Any, authenticated_result)

    primary = await accountlinking_asyncio.create_primary_user(
        st_session.get_recipe_user_id(), {}
    )
    assert getattr(primary, "status", "OK") == "OK"
    link_result = await accountlinking_asyncio.link_accounts(
        authenticated_result.recipe_user_id, cast(Any, primary).user.id, {}
    )
    assert getattr(link_result, "status", "OK") == "OK"

    claims = await build_rownd_session_claims(
        RowndPluginConfig(rownd_app_key="test-key", rownd_app_secret="test-secret"),
        cast(Any, link_result).user.id,
        pre_link_payload,
        None,
    )
    assert claims["auth_level"] == "verified"
    assert claims["anonymous_id"] == anonymous_id
    assert "is_anonymous" not in claims
    assert ROWND_JWT_CLAIMS["is_anonymous"] not in claims
    assert "aud" not in claims

    await rownd_plugin.refresh_rownd_session_claims(
        RowndPluginConfig(rownd_app_key="test-key", rownd_app_secret="test-secret"),
        st_session,
        cast(Any, link_result).user.id,
        None,
        {},
    )
    refreshed_payload = st_session.get_access_token_payload()
    assert refreshed_payload["auth_level"] == "verified"
    assert refreshed_payload["anonymous_id"] == anonymous_id
    assert refreshed_payload["is_anonymous"]["v"] is False
    assert ROWND_JWT_CLAIMS["is_anonymous"] not in refreshed_payload
    assert "aud" not in refreshed_payload


async def test_instant_session_provenance_survives_linking_until_passwordless_success(
    core_url: str, rownd_client: MockRowndClient,
):
    client = make_client(core_url, rownd_client, plugin_config={
        "app_config": {"signInMethods": [{"method": "anonymous", "type": "instant"}]},
    })
    guest = client.post("/auth/plugin/rownd/guest", headers=session_headers(), json={"auth_level": "instant"})
    st_session = await session_asyncio.get_session_without_request_response(guest.headers["st-access-token"])
    assert st_session is not None
    instant_recipe = st_session.get_recipe_user_id()
    initial = st_session.get_access_token_payload()
    assert initial["rownd_session_authentication"] == "instant"
    assert initial["is_verified_user"] is False
    email = "instant-provenance@example.com"
    signed_in = await passwordless_asyncio.signinup("public", email, None, None, {})
    primary = await accountlinking_asyncio.create_primary_user(instant_recipe, {})
    linked = await accountlinking_asyncio.link_accounts(signed_in.recipe_user_id, cast(Any, primary).user.id, {})
    assert getattr(linked, "status", "OK") == "OK"
    settings = RowndPluginConfig()
    await rownd_plugin.refresh_rownd_session_claims(settings, st_session, st_session.get_user_id(), None, {
        "provenAuthentication": True,
    })
    assert st_session.get_access_token_payload()["auth_level"] == "instant"
    await st_session.fetch_and_set_claim(rownd_plugin._rownd_is_anonymous_claim)
    assert st_session.get_access_token_payload()["is_anonymous"]["v"] is True

    forged = await session_asyncio.create_new_session_without_request_response(
        "public", instant_recipe, {"rownd_session_authentication": "authenticated", "auth_level": "verified"}, {}, True,
    )
    assert forged.get_access_token_payload()["auth_level"] == "instant"
    code = await passwordless_asyncio.create_code("public", email=email)
    wrong_code = ("a" if code.link_code[0] != "a" else "b") + code.link_code[1:]
    failed = client.post("/auth/signinup/code/consume", headers={
        **auth_headers(st_session.get_access_token()), "rid": "passwordless",
    }, json={"preAuthSessionId": code.pre_auth_session_id, "linkCode": wrong_code})
    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] != "OK"
    assert st_session.get_access_token_payload()["auth_level"] == "instant"
    consumed = client.post("/auth/signinup/code/consume", headers={
        **auth_headers(st_session.get_access_token()), "rid": "passwordless",
    }, json={"preAuthSessionId": code.pre_auth_session_id, "linkCode": code.link_code})
    assert consumed.status_code == 200, consumed.text
    assert consumed.json()["status"] == "OK"
    upgraded = await session_asyncio.get_session_without_request_response(consumed.headers["st-access-token"])
    assert upgraded is not None
    assert upgraded.get_user_id() == st_session.get_user_id()
    assert upgraded.get_recipe_user_id().get_as_string() == instant_recipe.get_as_string()
    assert upgraded.get_access_token_payload()["rownd_session_authentication"] == "authenticated"
    assert upgraded.get_access_token_payload()["is_verified_user"] is True
    assert upgraded.get_access_token_payload()["is_anonymous"]["v"] is False


async def test_guard_authenticates_linked_alias_until_explicitly_retired(
    core_url: str, rownd_client: MockRowndClient,
):
    client = make_client(core_url, rownd_client, plugin_config={
        "email_change": {"retirement_mode": "guard"},
    })
    relay = await passwordless_asyncio.signinup(
        "public", "auth-parity@privaterelay.appleid.com", None, None, {},
    )
    other = await passwordless_asyncio.signinup(
        "public", "auth-parity-alias@example.com", None, None, {},
    )
    primary = await accountlinking_asyncio.create_primary_user(relay.recipe_user_id, {})
    owner = cast(Any, primary).user.id
    linked = await accountlinking_asyncio.link_accounts(other.recipe_user_id, owner, {})
    assert getattr(linked, "status", "OK") == "OK"
    metadata = {"original_rownd_user": {"data": {"email": relay.user.emails[0]}}}
    await usermetadata_asyncio.update_user_metadata(owner, metadata)

    async def consume():
        code = await passwordless_asyncio.create_code("public", email="auth-parity-alias@example.com")
        return client.post("/auth/signinup/code/consume", headers={
            **session_headers(), "rid": "passwordless",
        }, json={"preAuthSessionId": code.pre_auth_session_id, "linkCode": code.link_code})

    result = await consume()
    assert result.json()["status"] == "OK"
    authenticated = await session_asyncio.get_session_without_request_response(result.headers["st-access-token"])
    assert authenticated is not None
    assert authenticated.get_user_id() == owner
    assert authenticated.get_recipe_user_id().get_as_string() == other.recipe_user_id.get_as_string()
    assert (await usermetadata_asyncio.get_user_metadata(owner)).metadata == metadata
    await usermetadata_asyncio.update_user_metadata(owner, {
        "rownd_email_recipe_user_id": relay.recipe_user_id.get_as_string(),
    })
    retired = await consume()
    assert retired.json()["status"] == "RESTART_FLOW_ERROR"
    assert "st-access-token" not in retired.headers


@pytest.mark.parametrize("retirement_mode", ["observe", "enforce"])
async def test_email_verification_roundtrip_obeys_retirement_mode(
    core_url: str, rownd_client: MockRowndClient, retirement_mode: str,
):
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"email_change": {"retirement_mode": retirement_mode}})
    old_email = f"{retirement_mode}-old-passwordless@example.com"
    new_email = f"{retirement_mode}-new-passwordless@example.com"
    sign_in = await passwordless_asyncio.signinup(
        "public", old_email, None, None, {}
    )
    await usermetadata_asyncio.update_user_metadata(
        sign_in.user.id,
        {
            "original_rownd_user": {
                "data": {"user_id": sign_in.user.id, "email": old_email},
                "verified_data": {"email": old_email},
            },
            "rownd_email_recipe_user_ids": {"tenant-b": "tenant-b-canonical"},
        },
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": new_email}},
    )
    assert update_res.status_code == 200

    await complete_pending_email_verification(
        sign_in.recipe_user_id,
        new_email,
        {},
        "public",
        st_session.get_handle(),
    )

    user = await get_user(sign_in.user.id)
    assert user is not None
    passwordless_methods = [
        method for method in user.login_methods if method.recipe_id == "passwordless"
    ]
    assert {method.email for method in passwordless_methods} == (
        {old_email, new_email}
        if retirement_mode == "observe" else {new_email}
    )
    canonical_method = next(
        method for method in passwordless_methods if method.email == new_email
    )
    metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert metadata.metadata["rownd_pending_verification"] == []
    assert metadata.metadata["original_rownd_user"]["data"]["email"] == new_email
    assert metadata.metadata["rownd_email_recipe_user_ids"] == {
        "tenant-b": "tenant-b-canonical",
        "public": canonical_method.recipe_user_id.get_as_string(),
    }

    replacement_session = await session_asyncio.create_new_session_without_request_response(
        "public", canonical_method.recipe_user_id, {}, {}, True
    )
    restore_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(replacement_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": old_email}},
    )
    assert restore_res.status_code == 200
    restore_completion = await complete_pending_email_verification(
        canonical_method.recipe_user_id,
        old_email,
        {},
        "public",
        replacement_session.get_handle(),
    )
    restored_user = await get_user(sign_in.user.id)
    assert restored_user is not None
    restored_methods = [
        method for method in restored_user.login_methods if method.recipe_id == "passwordless"
    ]
    assert len(restored_methods) == (2 if retirement_mode == "observe" else 1)
    restored_metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    if retirement_mode == "enforce":
        assert restored_methods[0].email == old_email
        assert restored_methods[0].recipe_user_id.get_as_string() != sign_in.recipe_user_id.get_as_string()
        assert restored_metadata.metadata["rownd_email_recipe_user_ids"]["public"] == restored_methods[0].recipe_user_id.get_as_string()
        assert restore_completion is not None
        assert "rollback_on_session_replacement_failure" not in restore_completion
        return
    assert restored_metadata.metadata["rownd_email_recipe_user_ids"]["public"] == (
        sign_in.recipe_user_id.get_as_string()
    )
    assert restore_completion is not None
    rollback = cast(Any, restore_completion["rollback_on_session_replacement_failure"])
    await rollback()
    rolled_back_user = await get_user(sign_in.user.id)
    assert rolled_back_user is not None
    assert {method.email for method in rolled_back_user.login_methods} == {
        old_email,
        new_email,
    }
    rolled_back_metadata = await usermetadata_asyncio.get_user_metadata(sign_in.user.id)
    assert rolled_back_metadata.metadata["original_rownd_user"]["data"]["email"] == (
        new_email
    )
    assert rolled_back_metadata.metadata["original_rownd_user"]["verified_data"][
        "email"
    ] == new_email
    assert rolled_back_metadata.metadata["rownd_email_recipe_user_id"] == (
        canonical_method.recipe_user_id.get_as_string()
    )
    assert rolled_back_metadata.metadata["rownd_email_recipe_user_ids"] == {
        "tenant-b": "tenant-b-canonical",
        "public": canonical_method.recipe_user_id.get_as_string(),
    }


async def test_email_verification_adds_canonical_passwordless_to_thirdparty_user(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    result = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id="google-real-user",
        email="thirdparty-original@example.com",
        is_verified=True,
        user_context={},
    )
    assert getattr(result, "status", "OK") == "OK"
    result = cast(Any, result)
    await usermetadata_asyncio.update_user_metadata(
        result.user.id,
        {
            "original_rownd_user": {
                "data": {"user_id": result.user.id, "email": "thirdparty-original@example.com"},
                "verified_data": {"email": "thirdparty-original@example.com"},
            },
        },
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", result.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": "thirdparty-updated@example.com"}},
    )
    assert update_res.status_code == 200

    metadata = await usermetadata_asyncio.get_user_metadata(result.user.id)
    pending_id = metadata.metadata["rownd_pending_verification"][0]["id"]
    token_result = await emailverification_asyncio.create_email_verification_token(
        "public", result.recipe_user_id, "thirdparty-updated@example.com", {}
    )
    token = getattr(token_result, "token", None)
    assert isinstance(token, str)
    verify_res = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=%s" % pending_id,
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
            "rid": "emailverification",
        },
        json={"method": "token", "token": token},
    )
    assert verify_res.json() == {"status": "OK"}
    assert verify_res.headers.get("st-access-token")

    user = await get_user(result.user.id)
    assert user is not None
    assert len(user.login_methods) == 2
    assert any(method.recipe_id == "thirdparty" for method in user.login_methods)
    passwordless_method = next(
        method for method in user.login_methods if method.recipe_id == "passwordless"
    )
    assert passwordless_method.email == "thirdparty-updated@example.com"
    metadata = await usermetadata_asyncio.get_user_metadata(result.user.id)
    assert metadata.metadata["original_rownd_user"]["data"]["email"] == "thirdparty-updated@example.com"
    assert metadata.metadata["rownd_email_recipe_user_id"] == (
        passwordless_method.recipe_user_id.get_as_string()
    )


async def test_email_verification_ignores_passwordless_methods_in_other_tenants(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True)
    tenant_id = "email-topology-other-tenant"
    await multitenancy_asyncio.create_or_update_tenant(tenant_id, None, {})
    thirdparty = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id="public",
        third_party_id="google",
        third_party_user_id="cross-tenant-topology-user",
        email="cross-tenant-thirdparty@example.com",
        is_verified=True,
        user_context={},
    )
    assert getattr(thirdparty, "status", "OK") == "OK"
    thirdparty = cast(Any, thirdparty)
    foreign_passwordless = await passwordless_asyncio.signinup(
        tenant_id, "cross-tenant-passwordless@example.com", None, None, {}
    )
    primary = await accountlinking_asyncio.create_primary_user(
        thirdparty.recipe_user_id, {}
    )
    assert getattr(primary, "status", "OK") == "OK"
    linked = await accountlinking_asyncio.link_accounts(
        foreign_passwordless.recipe_user_id, thirdparty.user.id, {}
    )
    assert getattr(linked, "status", "OK") == "OK"
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", thirdparty.recipe_user_id, {}, {}, True
    )
    target_email = "cross-tenant-target@example.com"

    response = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )

    assert response.status_code == 200
    completion = await complete_pending_email_verification(
        thirdparty.recipe_user_id,
        target_email,
        {},
        "public",
        st_session.get_handle(),
    )
    assert completion is not None
    user = await get_user(thirdparty.user.id)
    assert user is not None
    public_passwordless = [
        method
        for method in user.login_methods
        if method.recipe_id == "passwordless" and "public" in method.tenant_ids
    ]
    assert [method.email for method in public_passwordless] == [target_email]
    assert any(
        method.recipe_user_id.get_as_string()
        == foreign_passwordless.recipe_user_id.get_as_string()
        and method.tenant_ids == [tenant_id]
        for method in user.login_methods
    )


async def test_email_verification_links_email_without_mutating_phone_only_method(
    core_url: str, rownd_client: MockRowndClient
):
    delivery_links: list[str] = []
    client = make_client(
        core_url,
        rownd_client,
        enable_email_verification=True,
        email_verification_links=delivery_links,
    )
    phone_number = "+15555550199"
    target_email = "phone-only-target@example.com"
    sign_in = await passwordless_asyncio.signinup(
        "public", None, phone_number, None, {}
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", sign_in.recipe_user_id, {}, {}, True
    )

    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert update_res.status_code == 200
    assert len(delivery_links) == 1
    delivered_query = parse_qs(urlparse(delivery_links[0]).query)
    assert delivered_query["rowndPendingVerificationId"]
    assert delivered_query["token"]

    verify_res = client.post(
        "/auth/user/email/verify?rowndPendingVerificationId=%s"
        % delivered_query["rowndPendingVerificationId"][0],
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
            "rid": "emailverification",
        },
        json={"method": "token", "token": delivered_query["token"][0]},
    )
    assert verify_res.json() == {"status": "OK"}
    assert verify_res.headers.get("st-access-token")

    user = await get_user(sign_in.user.id)
    assert user is not None
    methods = [method for method in user.login_methods if method.recipe_id == "passwordless"]
    assert len(methods) == 2
    phone_method = next(
        method
        for method in methods
        if method.recipe_user_id.get_as_string() == sign_in.recipe_user_id.get_as_string()
    )
    email_method = next(method for method in methods if method.email == target_email)
    assert phone_method.email is None
    assert phone_method.phone_number == phone_number
    assert email_method.recipe_user_id.get_as_string() != phone_method.recipe_user_id.get_as_string()


async def test_observe_thirdparty_email_addition_rolls_back_if_replacement_session_fails(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client, enable_email_verification=True,
                         plugin_config={"email_change": {"retirement_mode": "observe"}})
    target_email = "thirdparty-rollback-target@example.com"
    third_party = cast(
        Any,
        await thirdparty_asyncio.manually_create_or_update_user(
            tenant_id="public",
            third_party_id="google",
            third_party_user_id="thirdparty-rollback-google",
            email="thirdparty-rollback-provider@example.com",
            is_verified=True,
            user_context={},
        ),
    )
    linked_third_party = cast(
        Any,
        await thirdparty_asyncio.manually_create_or_update_user(
            tenant_id="public",
            third_party_id="github",
            third_party_user_id="thirdparty-rollback-github",
            email="thirdparty-rollback-linked@example.com",
            is_verified=True,
            user_context={"rowndDisableAutomaticAccountLinking": True},
        ),
    )
    primary = await accountlinking_asyncio.create_primary_user(
        third_party.recipe_user_id, {}
    )
    assert getattr(primary, "status", "OK") == "OK"
    linked = await accountlinking_asyncio.link_accounts(
        linked_third_party.recipe_user_id, third_party.user.id, {}
    )
    assert getattr(linked, "status", "OK") == "OK"
    linked_snapshot = {
        "original_rownd_user": {
            "state": "enabled",
            "auth_level": "verified",
            "data": {
                "user_id": "thirdparty-rollback-rownd-user",
                "email": "thirdparty-rollback-provider@example.com",
            },
            "verified_data": {"email": "thirdparty-rollback-provider@example.com"},
        },
        "linked_only": "preserve",
    }
    linked_recipe_user_id = linked_third_party.recipe_user_id.get_as_string()
    await usermetadata_asyncio.update_user_metadata(
        linked_recipe_user_id, linked_snapshot
    )
    st_session = await session_asyncio.create_new_session_without_request_response(
        "public", third_party.recipe_user_id, {}, {}, True
    )
    update_res = client.put(
        "/auth/plugin/rownd/user",
        headers={
            **auth_headers(st_session.get_access_token()),
            "Content-Type": "application/json",
        },
        json={"data": {"email": target_email}},
    )
    assert update_res.status_code == 200
    completion = await complete_pending_email_verification(
        third_party.recipe_user_id,
        target_email,
        {},
        "public",
        st_session.get_handle(),
    )
    assert completion is not None

    rollback = cast(Any, completion["rollback_on_session_replacement_failure"])
    await rollback()

    user = await get_user(third_party.user.id)
    assert user is not None
    assert len(user.login_methods) == 2
    assert all(method.recipe_id == "thirdparty" for method in user.login_methods)
    assert all(method.email != target_email for method in user.login_methods)
    metadata = await usermetadata_asyncio.get_user_metadata(user.id)
    assert metadata.metadata.get("rownd_pending_verification") == []
    assert "rownd_email_recipe_user_id" not in metadata.metadata
    assert "rownd_email_recipe_user_ids" not in metadata.metadata
    assert "original_rownd_user" not in metadata.metadata
    linked_metadata = await usermetadata_asyncio.get_user_metadata(
        linked_recipe_user_id
    )
    assert linked_metadata.metadata == linked_snapshot


async def test_delete_user_removes_compatibility_user(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)
    migrate = migrate_rownd_user(
        client,
        rownd_client,
        "py-delete-user",
        {
            "data": {"user_id": "py-delete-user", "email": "delete@example.com"},
            "verified_data": {"email": True},
        },
    )
    access_token = migrate.headers["st-access-token"]

    res = client.delete("/auth/plugin/rownd/user", headers=auth_headers(access_token))

    assert res.status_code == 200
    assert res.json() == {"status": "OK"}
    assert await get_user("py-delete-user") is None


async def test_signout_revokes_all_sessions_for_user(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)
    user_info = {
        "data": {"user_id": "py-signout-user", "email": "signout@example.com"},
        "verified_data": {"email": True},
    }
    first = migrate_rownd_user(client, rownd_client, "py-signout-user", user_info)
    second = migrate_rownd_user(client, rownd_client, "py-signout-user", user_info)
    first_access_token = first.headers["st-access-token"]
    second_access_token = second.headers["st-access-token"]
    first_session = await session_asyncio.get_session_without_request_response(first_access_token)
    second_session = await session_asyncio.get_session_without_request_response(second_access_token)
    assert first_session is not None
    assert second_session is not None

    res = client.post("/auth/plugin/rownd/signout", headers=auth_headers(first_access_token))

    assert res.status_code == 200
    assert res.json() == {"status": "OK"}
    assert await session_asyncio.get_session_information(first_session.get_handle()) is None
    assert await session_asyncio.get_session_information(second_session.get_handle()) is None


async def test_signout_rejects_without_session(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)

    res = client.post("/auth/plugin/rownd/signout")

    assert res.json().get("status") != "OK"


async def test_user_meta_rejects_internal_field(core_url: str, rownd_client: MockRowndClient):
    rownd_client.user_id = "py-meta-user"
    rownd_client.user_info = {
        "data": {"user_id": "py-meta-user", "email": "py-meta-user@example.com"},
        "verified_data": {"email": True},
    }
    client = make_client(core_url, rownd_client)
    migrate = client.post(
        "/auth/plugin/rownd/migrate",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )
    access_token = migrate.headers["st-access-token"]

    res = client.put(
        "/auth/plugin/rownd/user/meta",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"meta": {"original_rownd_user": {"data": {"user_id": "attacker"}}}},
    )

    assert res.status_code == 403
    assert res.json() == {
        "status": "ERROR",
        "code": 403,
        "message": "field is not writable: original_rownd_user",
    }


async def test_user_meta_gets_and_updates_public_metadata(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    migrate = migrate_rownd_user(
        client,
        rownd_client,
        "py-meta-public-user",
        {
            "data": {"user_id": "py-meta-public-user", "email": "meta-public@example.com"},
            "verified_data": {"email": True},
            "meta": {"created": "2026-01-01T00:00:00.000Z"},
        },
    )
    access_token = migrate.headers["st-access-token"]

    update_res = client.put(
        "/auth/plugin/rownd/user/meta",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"meta": {"last_passkey_registration_prompt": "2026-04-23T00:00:00.000Z"}},
    )
    get_res = client.get("/auth/plugin/rownd/user/meta", headers=auth_headers(access_token))

    assert update_res.status_code == 200
    assert update_res.json()["meta"] == {
        "created": "2026-01-01T00:00:00.000Z",
        "last_passkey_registration_prompt": "2026-04-23T00:00:00.000Z",
    }
    assert get_res.status_code == 200
    assert get_res.json()["meta"] == {
        "created": "2026-01-01T00:00:00.000Z",
        "last_passkey_registration_prompt": "2026-04-23T00:00:00.000Z",
    }


async def test_user_meta_rejects_without_session(core_url: str, rownd_client: MockRowndClient):
    client = make_client(core_url, rownd_client)

    res = client.put(
        "/auth/plugin/rownd/user/meta",
        headers={"Content-Type": "application/json"},
        json={"meta": {}},
    )

    assert res.json().get("status") != "OK"


async def test_user_field_missing_returns_400(core_url: str, rownd_client: MockRowndClient):
    rownd_client.user_id = "py-field-user"
    rownd_client.user_info = {
        "data": {"user_id": "py-field-user", "email": "py-field-user@example.com"},
        "verified_data": {"email": True},
    }
    client = make_client(core_url, rownd_client)
    migrate = client.post(
        "/auth/plugin/rownd/migrate",
        headers={"Authorization": "Bearer rownd-token", **session_headers()},
    )
    access_token = migrate.headers["st-access-token"]

    res = client.get("/auth/plugin/rownd/user/field", headers=auth_headers(access_token))

    assert res.status_code == 400
    assert res.json() == {"status": "ERROR", "code": 400, "message": "field is required"}


async def test_user_field_gets_updates_and_rejects_app_owned_fields(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    migrate = migrate_rownd_user(
        client,
        rownd_client,
        "py-field-update-user",
        {
            "data": {"user_id": "py-field-update-user", "email": "field-update@example.com"},
            "verified_data": {"email": True},
        },
    )
    access_token = migrate.headers["st-access-token"]

    update_res = client.put(
        "/auth/plugin/rownd/user/field?field=last_name",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"value": "Lovelace"},
    )
    get_res = client.get(
        "/auth/plugin/rownd/user/field?field=last_name", headers=auth_headers(access_token)
    )
    reject_res = client.put(
        "/auth/plugin/rownd/user/field?field=google_id",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"value": "google-123"},
    )

    assert update_res.status_code == 200
    assert update_res.json()["data"]["last_name"] == "Lovelace"
    assert get_res.status_code == 200
    assert get_res.json() == {"status": "OK", "value": "Lovelace"}
    assert reject_res.status_code == 403
    assert reject_res.json()["message"] == "field is not writable: google_id"


async def test_user_field_returns_auth_identity_over_metadata(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    migrate = migrate_rownd_user(
        client,
        rownd_client,
        "py-auth-identity-user",
        {
            "data": {"user_id": "py-auth-identity-user", "email": "auth-email@example.com"},
            "verified_data": {"email": True},
        },
    )
    access_token = migrate.headers["st-access-token"]
    await usermetadata_asyncio.update_user_metadata(
        "py-auth-identity-user",
        {
            "email": "metadata-email@example.com",
            "original_rownd_user": {
                "data": {"user_id": "py-auth-identity-user", "email": "rownd-email@example.com"},
                "verified_data": {},
            },
        },
    )

    res = client.get(
        "/auth/plugin/rownd/user/field?field=email", headers=auth_headers(access_token)
    )

    assert res.status_code == 200
    assert res.json() == {"status": "OK", "value": "auth-email@example.com"}


async def test_metadata_structure_preserved_after_user_and_meta_updates(
    core_url: str, rownd_client: MockRowndClient
):
    client = make_client(core_url, rownd_client)
    migrate = migrate_rownd_user(
        client,
        rownd_client,
        "py-metadata-structure-user",
        {
            "data": {"user_id": "py-metadata-structure-user", "email": "structure@example.com"},
            "verified_data": {"email": True},
        },
    )
    access_token = migrate.headers["st-access-token"]

    client.put(
        "/auth/plugin/rownd/user",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"data": {"first_name": "John"}},
    )
    client.put(
        "/auth/plugin/rownd/user/meta",
        headers={**auth_headers(access_token), "Content-Type": "application/json"},
        json={"meta": {"custom_field": "custom_value"}},
    )

    mapping = await get_user_id_mapping("py-metadata-structure-user", "EXTERNAL")
    assert isinstance(mapping, GetUserIdMappingOkResult)
    primary_metadata = await usermetadata_asyncio.get_user_metadata(mapping.supertokens_user_id)
    secondary_metadata = await usermetadata_asyncio.get_user_metadata(
        "py-metadata-structure-user"
    )
    assert primary_metadata.metadata == {
        "first_name": "John",
        "custom_field": "custom_value",
        "rownd_profile_authoritative_fields": ["first_name", "custom_field"],
        "rownd_email_recipe_user_id": "py-metadata-structure-user",
        "rownd_email_recipe_user_ids": {"public": "py-metadata-structure-user"},
        "rownd_migration_complete": True,
    }
    assert secondary_metadata.metadata["original_rownd_user"]["data"]["user_id"] == (
        "py-metadata-structure-user"
    )
    assert "first_name" not in secondary_metadata.metadata
    assert "custom_field" not in secondary_metadata.metadata
    assert "data" not in secondary_metadata.metadata
    assert "meta" not in secondary_metadata.metadata
    assert "verified_data" not in secondary_metadata.metadata
    assert "attributes" not in secondary_metadata.metadata
