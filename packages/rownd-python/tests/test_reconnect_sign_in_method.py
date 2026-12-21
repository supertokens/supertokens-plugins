from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from supertokens_python.recipe.accountlinking.types import (
    AccountInfoWithRecipeIdAndUserId,
    ShouldAutomaticallyLink,
    ShouldNotAutomaticallyLink,
)
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.types import RecipeUserId

from supertokens_rownd import plugin
from supertokens_rownd import reconnect_sign_in_method as reconnect
from supertokens_rownd.connected_sign_in_methods import _RetainedEmail, _State
from supertokens_rownd.disconnected_sign_in_identities import (
    DisconnectedSignInMethod,
    ReconnectState,
    sign_in_identity_hash,
)
from supertokens_rownd.errors import DisconnectedSignInMethodError, RowndSignInMethodError
from supertokens_rownd.types import RowndPluginConfig

IDENTITY = ("public", "google", "provider-subject")
WIRE = json.loads((Path(__file__).parent / "fixtures" / "reconnect-wire.json").read_text())


def test_closed_set_of_policy_reasons():
    assert reconnect._REASONS == set(WIRE["marked_policy_reasons"])


@pytest.mark.parametrize("value", [
    None, False, [], "", {}, {"method_id": "id"}, {"method_id": "id", "expected_user_id": True},
    {"method_id": "  ", "expected_user_id": "owner"}, {"method_id": "\ufeff", "expected_user_id": "owner"},
    {"method_id": "id", "expected_user_id": "owner", "expected_tenant_id": "public"},
])
def test_strict_marker(value):
    assert reconnect.read_reconnect_marker({"reconnect": value}) == "invalid"
    assert reconnect.read_reconnect_marker({"shouldTryLinkingWithSessionUser": True}) is None
    assert reconnect.read_reconnect_marker({"reconnect": {"method_id": " id", "expected_user_id": "owner"}}) == (
        reconnect.ReconnectMarker(" id", "owner")
    )


@pytest.fixture
def authorization(monkeypatch):
    user = cast(Any, SimpleNamespace(id="alias", is_primary_user=True))
    session = cast(Any, SimpleNamespace(
        get_user_id=lambda _: "alias", get_tenant_id=lambda _: "public", get_handle=lambda _: "input-session",
    ))
    record: DisconnectedSignInMethod = {
        "version": 1, "userId": "owner", "tenantId": "public", "recipeUserId": "old-recipe",
        "providerId": "google", "identityHash": sign_in_identity_hash(*IDENTITY), "completed": True,
    }
    state = _State(user, "owner", ("owner", "alias", None), "public",
                   _RetainedEmail("retained@example.com", "passwordless"), False, [record])
    reads = AsyncMock(return_value=state)
    write = AsyncMock()
    proof = AsyncMock()
    monkeypatch.setattr(reconnect, "_read_state", reads)
    monkeypatch.setattr(reconnect, "connected_sign_in_methods_are_available", lambda _: True)
    monkeypatch.setattr(reconnect, "read_reconnect_state", AsyncMock(
        side_effect=lambda _, records, __: ReconnectState(records, [], {entry["identityHash"] for entry in records}),
    ))
    monkeypatch.setattr(reconnect, "assert_retained_passwordless_authentication", proof)
    monkeypatch.setattr(reconnect, "assert_retained_passwordless_authentication_fresh", lambda _: None)
    foreign = AsyncMock(return_value=True)
    monkeypatch.setattr(reconnect, "assert_reconnect_index_allowed", foreign)
    monkeypatch.setattr(reconnect, "_candidate", AsyncMock(return_value=("candidate", None)))
    monkeypatch.setattr(reconnect, "write_reconnect_record", write)
    marker = reconnect.ReconnectMarker(state.sso_id(record["identityHash"]), "alias")
    config = RowndPluginConfig()

    async def authorize(context, identity=IDENTITY, mark=marker, link=True):
        return await reconnect.authorize_reconnect(
            session, link, identity, mark, config, None, context, reconnect.ReconnectAttempt("attempt", *identity[:2]),
        )

    return SimpleNamespace(
        authorize=authorize, reads=reads, proof=proof, write=write, foreign=foreign, state=state,
        marker=marker, record=record, config=config, user=user, session=session,
    )


@pytest.mark.parametrize("case, reason", [
    ("disabled", "SIGN_IN_METHOD_RECONNECT_UNAVAILABLE"),
    ("link", "SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST"),
    ("fence", "DISCONNECT_OWNER_CHANGED"),
    ("invalid policy", "DISCONNECT_POLICY_INVALID"),
    ("account", "SIGN_IN_METHOD_ACCOUNT_CHANGED"),
    ("missing", "SIGN_IN_METHOD_RECONNECT_NOT_FOUND"),
    ("pending disconnect", "SIGN_IN_METHOD_DISCONNECT_PENDING"),
    ("pending email", "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING"),
    ("no retained email", "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"),
    ("stale", "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"),
    ("provider", "SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST"),
    ("subject", "SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH"),
    ("foreign index", "SIGN_IN_METHOD_RECONNECT_CONFLICT"),
    ("owner changed", "SIGN_IN_METHOD_ACCOUNT_CHANGED"),
])
async def test_checks_fail_in_order_before_recording_attempt(authorization, monkeypatch, caplog, case, reason):
    fixture = authorization
    context: dict[str, Any] = {}
    marker, identity, link = fixture.marker, IDENTITY, True
    if case == "disabled":
        monkeypatch.setattr(reconnect, "connected_sign_in_methods_are_available", lambda _: False)
        link = False
    elif case == "link":
        link = False
    elif case in ("fence", "invalid policy"):
        fixture.reads.side_effect = DisconnectedSignInMethodError(reason)
    elif case == "account":
        marker = reconnect.ReconnectMarker("missing", "different alias")
    elif case == "missing":
        fixture.reads.return_value = replace(fixture.state, records=[], pending_email=True)
    elif case == "pending disconnect":
        fixture.record.pop("completed")
        fixture.reads.return_value = replace(fixture.state, pending_email=True)
    elif case == "pending email":
        fixture.reads.return_value = replace(fixture.state, pending_email=True, retained=None)
    elif case == "no retained email":
        fixture.reads.return_value = replace(fixture.state, retained=None)
    elif case == "stale":
        fixture.proof.side_effect = RowndSignInMethodError(reason, 403, "Stale")
        identity = ("public", "apple", "wrong")
    elif case == "provider":
        identity = ("public", "apple", "wrong")
    elif case == "subject":
        identity = ("public", "google", "wrong")
        fixture.foreign.return_value = False
    elif case == "foreign index":
        fixture.foreign.return_value = False
    elif case == "owner changed":
        fixture.reads.side_effect = [fixture.state, replace(fixture.state, mapping=None)]
    with pytest.raises((RowndSignInMethodError, DisconnectedSignInMethodError)) as error:
        await fixture.authorize(context, identity=identity, mark=marker, link=link)
    assert reconnect.reconnect_failure_reason(error.value) == reason
    assert reconnect.reconnect_authorization(context) is None
    fixture.write.assert_not_awaited()
    assert any("rownd_reconnect_denied" in entry.message and reason in entry.message for entry in caplog.records)
    assert all(IDENTITY[2] not in entry.message and "retained@example.com" not in entry.message for entry in caplog.records)


async def test_grant_is_private_frozen_and_binds_every_dimension(authorization):
    context = {"rownd.reconnectAuthorization": "not a grant"}
    assert not reconnect.reconnect_covers(context, primary_id="alias")
    auth = await authorization.authorize(context)
    with pytest.raises(FrozenInstanceError):
        setattr(auth, "sdk_user_id", "other")
    with pytest.raises(TypeError):
        cast(dict, auth.record)["userId"] = "other"
    authorization.write.assert_awaited_once()
    query = {"owner_id": "owner", "primary_id": "alias", "recipe_user_id": "candidate", "identity": IDENTITY}
    assert reconnect.reconnect_covers(context, **cast(Any, query))
    for changed in (
        {"owner_id": "other"}, {"primary_id": "other"}, {"recipe_user_id": "other"}, {"recipe_user_id": None},
        {"identity": ("other", *IDENTITY[1:])}, {"identity": ("public", "apple", IDENTITY[2])},
        {"identity": ("public", "google", "other")}, {"identity": None},
    ):
        assert not reconnect.reconnect_covers(context, **cast(Any, {**query, **changed}))
    assert not reconnect.reconnect_covers(context)


async def test_link_hooks_grant_only_the_authorized_primary_and_recipe(authorization):
    context = {}
    await authorization.authorize(context)
    third_party = ThirdPartyInfo(third_party_id="google", third_party_user_id=IDENTITY[2])
    info = AccountInfoWithRecipeIdAndUserId(recipe_id="thirdparty", recipe_user_id=None, third_party=third_party)
    hooks = plugin._accountlinking_config_override(authorization.config)(
        cast(Any, SimpleNamespace(should_do_automatic_account_linking=AsyncMock())),
    )
    link = hooks.should_do_automatic_account_linking
    assert link is not None
    assert isinstance(await link(info, authorization.user, authorization.session, "public", context), ShouldAutomaticallyLink)
    other = cast(Any, SimpleNamespace(id="other"))
    assert isinstance(await link(info, other, authorization.session, "public", context), ShouldNotAutomaticallyLink)
    context["rowndDisableAutomaticAccountLinking"] = True
    assert isinstance(await link(info, authorization.user, authorization.session, "public", context), ShouldNotAutomaticallyLink)
    original = AsyncMock()
    functions = plugin._accountlinking_function_override(authorization.config)(
        cast(Any, SimpleNamespace(
            link_accounts=original, delete_user=AsyncMock(), get_user=AsyncMock(), list_users_by_account_info=AsyncMock(),
        )),
    )
    for user_id, recipe_id in (("other", "candidate"), ("alias", "other")):
        with pytest.raises(DisconnectedSignInMethodError):
            await functions.link_accounts(RecipeUserId(recipe_id), user_id, context)
    original.assert_not_awaited()


@pytest.mark.parametrize("untyped_error", [False, True], ids=["sdk-client-type", "untyped-provider-error"])
async def test_marked_api_uses_the_session_tenant_provider_and_client(authorization, monkeypatch, caplog, untyped_error):
    from supertokens_python.recipe.thirdparty.exceptions import ClientTypeNotFoundError
    from supertokens_python.recipe.thirdparty.interfaces import SignInUpNotAllowed
    from supertokens_rownd.reconnect_sign_in_method import ReconnectMarker

    marker = ReconnectMarker("disconnected-id", "alias")
    request = SimpleNamespace(
        json=AsyncMock(return_value={
            "reconnect": {"method_id": marker.method_id, "expected_user_id": marker.expected_user_id},
            "clientType": "native",
        }),
        get_query_param=lambda _: None, get_session=lambda: None, set_session_as_none=lambda: None,
    )
    wrong_tenant = cast(Any, SimpleNamespace(id="google", provider_type="oauth2", get_user_info=AsyncMock()))
    correct_tenant = cast(Any, SimpleNamespace(
        id="google", provider_type="oauth2",
        get_user_info=AsyncMock(return_value=SimpleNamespace(third_party_user_id=IDENTITY[2])),
    ))
    get_provider = AsyncMock(return_value=correct_tenant)
    options = cast(Any, SimpleNamespace(
        request=request, response=SimpleNamespace(), recipe_implementation=SimpleNamespace(get_provider=get_provider),
    ))

    async def sdk_signin(provider, redirect, tokens, session, should_link, tenant, api, context):
        await provider.get_user_info(tokens, context)
        return SignInUpNotAllowed("An SDK linking refusal")

    authorize = AsyncMock()
    monkeypatch.setattr(plugin, "authorize_reconnect", authorize)
    monkeypatch.setattr(plugin, "connected_sign_in_methods_are_available", lambda _: True)
    api = plugin._thirdparty_api_override(authorization.config)(
        cast(Any, SimpleNamespace(sign_in_up_post=sdk_signin)),
    )
    result = await api.sign_in_up_post(wrong_tenant, None, {}, authorization.session, True, "public", options, {})
    assert isinstance(result, SignInUpNotAllowed) and result.reason == reconnect.CONFLICT
    wrong_tenant.get_user_info.assert_not_called()
    correct_tenant.get_user_info.assert_awaited_once()
    assert get_provider.await_args is not None and authorize.await_args is not None
    assert get_provider.await_args.args[:3] == ("google", "native", "public")
    assert authorize.await_args.args[2:4] == (IDENTITY, marker)

    caplog.clear()
    get_provider.side_effect = (
        RuntimeError("session tenant provider lookup failed") if untyped_error
        else ClientTypeNotFoundError("test client isn't configured for the session tenant")
    )
    result = await api.sign_in_up_post(wrong_tenant, None, {}, authorization.session, True, "public", options, {})
    assert isinstance(result, SignInUpNotAllowed) and result.to_json() == {
        "status": "SIGN_IN_UP_NOT_ALLOWED", "reason": reconnect.INVALID_REQUEST,
    }
    [denial] = [json.loads(entry.message) for entry in caplog.records if "rownd_reconnect_denied" in entry.message]
    assert denial["code"] == reconnect.INVALID_REQUEST and denial["tenantId"] == "public"
    correct_tenant.get_user_info.assert_awaited_once()


async def test_grant_cannot_issue_a_session_even_if_the_normal_read_succeeds(authorization, monkeypatch):
    from supertokens_rownd import provider_session

    context = {}
    await authorization.authorize(context)
    monkeypatch.setattr(plugin, "_assert_native_session_publication", AsyncMock())
    monkeypatch.setattr(provider_session, "assert_provider_session_membership", AsyncMock())
    monkeypatch.setattr(plugin, "build_rownd_session_and_anonymous_claims", AsyncMock(return_value=({}, {})))
    create = AsyncMock()
    sdk = plugin._session_function_override(authorization.config)(
        cast(Any, SimpleNamespace(create_new_session=create, refresh_session=AsyncMock())),
    )
    with pytest.raises(RowndSignInMethodError) as error:
        await sdk.create_new_session("alias", RecipeUserId("candidate"), {}, {}, True, "public", context)
    assert error.value.error_code == reconnect.INCOMPLETE
    create.assert_not_awaited()


async def test_refresh_lookup_error_does_not_revoke_an_unproven_session(monkeypatch):
    session = SimpleNamespace(
        get_user_id=lambda _: "owner", get_recipe_user_id=lambda _: RecipeUserId("recipe"),
        get_tenant_id=lambda _: "public", revoke_session=AsyncMock(),
    )
    error = RuntimeError("Core lookup failed")
    monkeypatch.setattr(plugin, "check_sign_in_method_refresh", AsyncMock(side_effect=error))
    sdk = plugin._session_function_override(RowndPluginConfig())(
        cast(Any, SimpleNamespace(create_new_session=AsyncMock(), refresh_session=AsyncMock(return_value=session))),
    )
    with pytest.raises(RuntimeError) as failure:
        await sdk.refresh_session("refresh-token", None, True, {})
    assert failure.value is error
    session.revoke_session.assert_not_awaited()
