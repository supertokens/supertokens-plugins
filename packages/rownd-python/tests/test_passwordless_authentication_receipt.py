from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from supertokens_python.recipe.session.interfaces import SessionInformationResult
from supertokens_python.types import RecipeUserId

from supertokens_rownd import session_authentication as proof
from supertokens_rownd.constants import PASSWORDLESS_RECEIPT_BINDING
from supertokens_rownd.errors import RowndSignInMethodError

HANDLE = "core-session-handle"
RECIPE = "retained-email-recipe"
BINDING = "689d3cf9-5e48-48f6-bd5a-5528cc7fd60b"
EMAIL = "retained@example.com"
OWNER = "rownd-fixture-owner"
NOW = 1795998241000
NODE_RECEIPT = {
    "rownd_passwordless_authentication_receipt": {
        "version": 2, "userId": OWNER, "tenantId": "public", "recipeUserId": RECIPE,
        "email": EMAIL, "authenticatedAt": NOW, "binding": BINDING,
    }
}

pytestmark = pytest.mark.asyncio


@pytest.fixture
def receipt_fixture(monkeypatch):
    user = SimpleNamespace(id=OWNER, login_methods=[SimpleNamespace(
        recipe_id="passwordless", recipe_user_id=RecipeUserId(RECIPE), email=EMAIL,
        tenant_ids=["public"], verified=True, third_party=None,
    )])
    session = SimpleNamespace(
        get_user_id=lambda _: OWNER, get_tenant_id=lambda _: "public", get_handle=lambda _: HANDLE,
        get_recipe_user_id=lambda _: RecipeUserId(RECIPE),
        get_access_token_payload=lambda _: {"rownd_passwordless_binding": BINDING},
    )
    info = SessionInformationResult(HANDLE, OWNER, RecipeUserId(RECIPE), NODE_RECEIPT, NOW + 1000, {}, NOW, "public")
    monkeypatch.setattr(proof, "get_timestamp_ms", lambda: NOW)
    monkeypatch.setattr(proof, "uuid4", lambda: BINDING)
    monkeypatch.setattr(proof, "immutable_recipe_user_id", AsyncMock(return_value=RECIPE))
    monkeypatch.setattr(proof.core, "get_user", AsyncMock(return_value=user))
    monkeypatch.setattr(proof.session_asyncio, "get_session_information", AsyncMock(return_value=info))
    return user, session, info


async def test_matches_node_receipt_on_write_and_read(receipt_fixture):
    user, session, _ = receipt_fixture
    consumed = proof.PasswordlessAuthentication(RECIPE, " " + EMAIL.upper() + " ", NOW)
    written = proof.passwordless_session_receipt(user, {}, RECIPE, "public", consumed)
    assert written is not None
    payload, data = written
    assert payload == {"rownd_passwordless_binding": BINDING}
    assert data == NODE_RECEIPT
    validated = await proof.assert_retained_passwordless_authentication(session, OWNER, "public", RECIPE, EMAIL, {})
    assert validated.authenticated_at == NOW
    assert validated.session_handle == HANDLE
    assert proof.passwordless_session_receipt(user, {}, "different", "public", consumed) is None


@pytest.mark.parametrize("change", [
    "binding", "expired", "missing", "future", "too-old", "wrong-owner", "wrong-recipe", "wrong-tenant",
    "wrong-email", "session-recipe", "session-tenant",
])
async def test_rejects_receipt_not_bound_to_live_fresh_passwordless_session(receipt_fixture, monkeypatch, change):
    _, session, info = receipt_fixture
    receipt = dict(info.session_data_in_database[proof.PASSWORDLESS_AUTHENTICATION_RECEIPT])
    info.session_data_in_database = {proof.PASSWORDLESS_AUTHENTICATION_RECEIPT: receipt}
    if change == "binding":
        session.get_access_token_payload = lambda _: {PASSWORDLESS_RECEIPT_BINDING: "replayed-binding"}
    elif change == "expired":
        info.expiry = NOW
    elif change == "missing":
        monkeypatch.setattr(proof.session_asyncio, "get_session_information", AsyncMock(return_value=None))
    elif change == "future":
        receipt["authenticatedAt"] = NOW + 1
    elif change == "too-old":
        receipt["authenticatedAt"] = NOW - 600_000
    elif change == "wrong-owner":
        receipt["userId"] = "other-owner"
    elif change == "wrong-recipe":
        receipt["recipeUserId"] = "other-recipe"
    elif change == "wrong-email":
        receipt["email"] = "other@example.com"
    elif change == "session-recipe":
        session.get_recipe_user_id = lambda _: RecipeUserId("sso")
    elif change == "session-tenant":
        session.get_tenant_id = lambda _: "other-tenant"
    else:
        receipt["tenantId"] = "other-tenant"
    with pytest.raises(RowndSignInMethodError) as error:
        await proof.assert_retained_passwordless_authentication(session, OWNER, "public", RECIPE, EMAIL, {})
    assert error.value.error_code == "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"
    assert error.value.reauthentication == {"method": "email", "identifier": EMAIL}


async def test_freshness_rechecked_before_sensitive_mutation(receipt_fixture):
    _, session, _ = receipt_fixture
    validated = await proof.assert_retained_passwordless_authentication(session, OWNER, "public", RECIPE, EMAIL, {})
    with pytest.raises(RowndSignInMethodError):
        proof.assert_retained_passwordless_authentication_fresh(replace(validated, authenticated_at=NOW - 600_000))


async def test_legacy_node_receipt_requires_same_session_handle(receipt_fixture):
    _, session, info = receipt_fixture
    info.session_data_in_database = {proof.PASSWORDLESS_AUTHENTICATION_RECEIPT: {
        "version": 1, "userId": OWNER, "tenantId": "public", "recipeUserId": RECIPE, "email": EMAIL,
        "sessionHandle": HANDLE, "authenticatedAt": NOW,
    }}
    validated = await proof.assert_retained_passwordless_authentication(session, OWNER, "public", RECIPE, EMAIL, {})
    assert validated.session_handle == HANDLE
    cast(dict[str, Any], info.session_data_in_database[proof.PASSWORDLESS_AUTHENTICATION_RECEIPT])["sessionHandle"] = "other"
    with pytest.raises(RowndSignInMethodError):
        await proof.assert_retained_passwordless_authentication(session, OWNER, "public", RECIPE, EMAIL, {})


@pytest.mark.parametrize("db_owner", ["other-owner", "sso", "unmapped-alias", "immutable-primary"])
async def test_database_owner_must_match_container_or_its_explicit_mapping(receipt_fixture, monkeypatch, db_owner):
    _, session, info = receipt_fixture
    info.user_id = db_owner

    async def immutable(id_, _context):
        return "immutable-primary" if id_ == OWNER else id_

    monkeypatch.setattr(proof, "immutable_recipe_user_id", immutable)
    if db_owner == "immutable-primary":
        await proof.assert_retained_passwordless_authentication(session, OWNER, "public", RECIPE, EMAIL, {})
    else:
        with pytest.raises(RowndSignInMethodError):
            await proof.assert_retained_passwordless_authentication(session, OWNER, "public", RECIPE, EMAIL, {})


@pytest.mark.parametrize("change", ["revoked", "expired"])
async def test_reads_session_liveness_after_awaiting_owner_graph(receipt_fixture, monkeypatch, change):
    user, session, info = receipt_fixture
    reading_owner, resume = asyncio.Event(), asyncio.Event()
    live = True

    async def read_user(*_):
        reading_owner.set()
        await resume.wait()
        return user

    async def read_session(*_):
        return info if live else None

    monkeypatch.setattr(proof.core, "get_user", read_user)
    monkeypatch.setattr(proof.session_asyncio, "get_session_information", read_session)
    validation = asyncio.create_task(proof.assert_retained_passwordless_authentication(session, OWNER, "public", RECIPE, EMAIL, {}))
    await reading_owner.wait()
    if change == "revoked":
        live = False
    else:
        info.expiry = NOW
    resume.set()
    with pytest.raises(RowndSignInMethodError):
        await validation


@pytest.mark.parametrize("change", ["unverified", "noncanonical", "new-email"])
async def test_no_receipt_for_changed_or_ineligible_consumed_email(receipt_fixture, change):
    user, _, _ = receipt_fixture
    canonical = RECIPE
    if change == "unverified":
        user.login_methods[0].verified = False
    elif change == "noncanonical":
        canonical = "different-recipe"
        user.login_methods.append(SimpleNamespace(**{
            **vars(user.login_methods[0]), "recipe_user_id": RecipeUserId(canonical),
        }))
    else:
        user.login_methods[0].email = "changed@example.com"
    consumed = proof.PasswordlessAuthentication(RECIPE, EMAIL, NOW)
    assert proof.passwordless_session_receipt(
        user, {"rownd_email_recipe_user_ids": {"public": canonical}}, RECIPE, "public", consumed,
    ) is None
