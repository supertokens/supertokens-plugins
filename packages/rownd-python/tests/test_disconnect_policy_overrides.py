from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from supertokens_python.recipe.accountlinking.types import AccountInfoWithRecipeIdAndUserId, ShouldNotAutomaticallyLink
from supertokens_python.recipe.thirdparty.interfaces import SignInUpNotAllowed, SignInUpPostOkResult
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.recipe.session.exceptions import UnauthorisedError
from supertokens_python.types import RecipeUserId

from supertokens_rownd import plugin
from supertokens_rownd.authentication_operation import THIRD_PARTY_AUTHENTICATION, ThirdPartyAuthentication
from supertokens_rownd.disconnected_sign_in_identities import Owner, Policy, PolicyGate, sign_in_identity_hash
from supertokens_rownd.errors import DisconnectedSignInMethodError
from supertokens_rownd.types import RowndPluginConfig

pytestmark = pytest.mark.asyncio


async def test_sdk_success_without_authentication_does_not_publish_or_keep_session():
    response = Mock()
    session = cast(Any, SimpleNamespace(
        get_handle=lambda _: "new-session", get_user_id=lambda _: "owner", get_tenant_id=lambda _: "public",
        revoke_session=AsyncMock(),
    ))
    request = SimpleNamespace(
        get_query_param=lambda _: None, get_session=lambda: session, set_session_as_none=Mock(),
        json=AsyncMock(return_value={}),
    )

    async def sign_in(_provider, _uri, _tokens, _session, _link, _tenant, options, context):
        context[THIRD_PARTY_AUTHENTICATION].sessions.append(session)
        options.response.set_header("st-access-token", "never-published")
        options.response.set_cookie("sRefreshToken", "never-published", 0)
        return SignInUpPostOkResult(cast(Any, SimpleNamespace(id="owner")), True, session, {}, cast(Any, {}))

    api = plugin._thirdparty_api_override(RowndPluginConfig())(cast(Any, SimpleNamespace(sign_in_up_post=sign_in)))
    result = await api.sign_in_up_post(
        cast(Any, SimpleNamespace(id="google")), None, None, None, None, "public",
        cast(Any, SimpleNamespace(request=request, response=response)), {},
    )
    assert isinstance(result, SignInUpNotAllowed)
    assert result.reason == "SIGN_IN_METHOD_AUTHENTICATION_UNPROVEN"
    request.set_session_as_none.assert_called_once()
    session.revoke_session.assert_awaited_once()
    response.set_header.assert_not_called()
    response.set_cookie.assert_not_called()


async def test_owner_policy_disallows_automatic_link_before_permissive_override(monkeypatch):
    owner = cast(Any, SimpleNamespace(id="owner"))
    identity = {"tenantId": "public", "identityHash": sign_in_identity_hash("public", "google", "subject")}
    gate = PolicyGate(Owner("owner", owner), Policy([], [cast(Any, identity)], False))
    monkeypatch.setattr(plugin, "read_policy_gate", AsyncMock(return_value=gate))
    fallback = AsyncMock(return_value=SimpleNamespace(should_automatically_link=True))
    config = cast(Any, SimpleNamespace(should_do_automatic_account_linking=fallback))
    overridden = plugin._accountlinking_config_override(RowndPluginConfig())(config)
    should_link = overridden.should_do_automatic_account_linking
    assert should_link is not None
    decision = await should_link(
        AccountInfoWithRecipeIdAndUserId(RecipeUserId("candidate"), "thirdparty", third_party=ThirdPartyInfo("subject", "google")),
        owner, None, "public", {},
    )
    assert isinstance(decision, ShouldNotAutomaticallyLink)
    fallback.assert_not_awaited()


async def test_unauthorized_tenant_association_is_rechecked_after_success(monkeypatch):
    from supertokens_python.recipe.multitenancy.interfaces import AssociateUserToTenantOkResult

    gate = AsyncMock(side_effect=[None, DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED")])
    monkeypatch.setattr(plugin, "assert_sign_in_method_tenant_association_allowed", gate)
    associate = AsyncMock(return_value=AssociateUserToTenantOkResult(False))
    implementation = plugin._multitenancy_function_override()(cast(Any, SimpleNamespace(associate_user_to_tenant=associate)))
    with pytest.raises(DisconnectedSignInMethodError):
        await implementation.associate_user_to_tenant("public", RecipeUserId("recipe"), {})
    assert gate.await_count == 2
    associate.assert_awaited_once()


@pytest.mark.parametrize("requested,case,expected", [
    (True, "retired", "SIGN_IN_METHOD_DISCONNECTED"),
    (None, "retired", "drop"),
    (None, "changed", "DISCONNECT_OWNER_CHANGED"),
    (None, "malformed", "DISCONNECT_POLICY_INVALID"),
    (True, "revoked", "unauthorised"),
    (None, "revoked", "drop"),
    (None, "no-policy", "reuse"),
    (None, "not-in-snapshot", "reuse"),
    (False, "retired", "drop"),
])
async def test_passwordless_keeps_or_rejects_existing_session_like_node(monkeypatch, requested, case, expected):
    session = SimpleNamespace(
        get_user_id=lambda _: "owner", get_handle=lambda _: "session", get_recipe_user_id=lambda _: RecipeUserId("recipe"),
    )
    request = SimpleNamespace(get_query_param=lambda _: None, get_session=lambda: None, set_session_as_none=Mock())
    presence = {"primary_user_id": "owner"}
    resolve = AsyncMock(return_value="retained@example.com")
    monkeypatch.setattr(plugin.supertokens_repository, "resolve_passwordless_device_email", resolve)

    candidates = AsyncMock(return_value={} if case == "not-in-snapshot" else {"owner": presence})
    monkeypatch.setattr(plugin.supertokens_repository, "inspect_passwordless_authentication_candidates", candidates)
    failures = {"retired": "SIGN_IN_METHOD_DISCONNECTED", "changed": "DISCONNECT_OWNER_CHANGED",
                "malformed": "DISCONNECT_POLICY_INVALID"}
    gate = AsyncMock(
        return_value=(PolicyGate(Owner("owner", None), Policy([], [], False) if case == "revoked" else None), None),
        side_effect=DisconnectedSignInMethodError(cast(Any, failures[case])) if case in failures else None,
    )
    monkeypatch.setattr(plugin, "check_sign_in_method_authentication", gate)
    info = AsyncMock(return_value=None)
    monkeypatch.setattr(plugin.session_asyncio, "get_session_information", info)
    original = AsyncMock(return_value=SimpleNamespace(status="RESTART_FLOW_ERROR"))
    api = plugin._passwordless_api_override(RowndPluginConfig())(cast(Any, SimpleNamespace(
        create_code_post=None, consume_code_post=original,
    )))
    call = api.consume_code_post("preauth", None, None, "link", cast(Any, session), requested,
                                 "public", cast(Any, SimpleNamespace(request=request, response=Mock())), {})
    if expected == "unauthorised":
        with pytest.raises(UnauthorisedError, match="Session was revoked"):
            await call
    else:
        result = await call
        if expected in ("drop", "reuse"):
            assert original.await_args is not None
            assert original.await_args.args[4] is (session if expected == "reuse" else None)
        else:
            assert getattr(result, "reason", None) == expected
    if requested is False or case == "not-in-snapshot":
        gate.assert_not_awaited()
    else:
        assert gate.await_count == 1 and gate.await_args is not None and gate.await_args.kwargs["presence"] is presence
    assert info.await_count == int(case == "revoked")


async def test_allowed_sso_publishes_using_one_final_policy_snapshot(monkeypatch):
    user = cast(Any, SimpleNamespace(id="owner"))
    recipe = RecipeUserId("sso")
    session = cast(Any, SimpleNamespace(
        get_handle=lambda _: "new", get_user_id=lambda _: "owner", get_tenant_id=lambda _: "public",
        get_recipe_user_id=lambda _: recipe, get_access_token_payload=lambda _: {}, merge_into_access_token_payload=AsyncMock(),
    ))
    presence = {"user": user, "primary_user_id": "owner", "primary_metadata": {"policy": True}}
    gate = AsyncMock(return_value=(PolicyGate(Owner("owner", user), Policy([], [], False)), None))
    monkeypatch.setattr(plugin, "check_sign_in_method_authentication", gate)
    monkeypatch.setattr(plugin, "record_rownd_app_variant_for_user", AsyncMock())
    snapshots = []

    async def build_claims(*_, inspect_policy, **__):
        snapshots.append(presence)
        await inspect_policy(presence)
        return {}, {}

    monkeypatch.setattr(plugin, "build_rownd_session_and_anonymous_claims", build_claims)
    response = Mock()
    request = SimpleNamespace(get_query_param=lambda _: None, get_session=lambda: session, set_session_as_none=Mock(),
                              json=AsyncMock(return_value={}))

    async def sign_in(_provider, _uri, _tokens, _session, _link, _tenant, options, context):
        context[THIRD_PARTY_AUTHENTICATION].actual = ThirdPartyAuthentication(user, recipe, "public", "google", "subject")
        options.response.set_header("st-access-token", "allowed-token")
        response.set_header.assert_not_called()
        return SignInUpPostOkResult(user, False, session, {}, cast(Any, {}))

    api = plugin._thirdparty_api_override(RowndPluginConfig())(cast(Any, SimpleNamespace(sign_in_up_post=sign_in)))
    result = await api.sign_in_up_post(
        cast(Any, SimpleNamespace(id="google")), None, None, None, None, "public",
        cast(Any, SimpleNamespace(request=request, response=response)), {},
    )
    assert isinstance(result, SignInUpPostOkResult)
    assert snapshots == [presence]
    assert gate.await_count == 1 and gate.await_args is not None and gate.await_args.kwargs["presence"] is presence
    response.set_header.assert_called_once_with("st-access-token", "allowed-token")
    session.merge_into_access_token_payload.assert_awaited_once()


async def test_cancelled_sso_detaches_response_without_waiting_for_revocation():
    issued, revoking, allow_revocation = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def revoke(_context):
        revoking.set()
        await allow_revocation.wait()

    session = cast(Any, SimpleNamespace(get_handle=lambda _: "new", revoke_session=revoke))
    request = SimpleNamespace(get_query_param=lambda _: None, get_session=lambda: session, set_session_as_none=Mock(),
                              json=AsyncMock(return_value={}))
    response = Mock()

    async def sign_in(_provider, _uri, _tokens, _session, _link, _tenant, options, context):
        context[THIRD_PARTY_AUTHENTICATION].sessions.append(session)
        options.response.set_header("st-access-token", "never-published")
        issued.set()
        await asyncio.Future()

    api = plugin._thirdparty_api_override(RowndPluginConfig())(cast(Any, SimpleNamespace(sign_in_up_post=sign_in)))
    task = asyncio.create_task(api.sign_in_up_post(
        cast(Any, SimpleNamespace(id="google")), None, None, None, None, "public",
        cast(Any, SimpleNamespace(request=request, response=response)), {},
    ))
    await asyncio.wait_for(issued.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    request.set_session_as_none.assert_called_once()
    response.set_header.assert_not_called()
    await asyncio.wait_for(revoking.wait(), 1)
    allow_revocation.set()
    await asyncio.gather(*plugin._cancelled_authentication_cleanup)
