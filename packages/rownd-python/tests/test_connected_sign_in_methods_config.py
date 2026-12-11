from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from supertokens_python.recipe.session import SessionContainer

from conftest import make_client
from supertokens_rownd import connected_sign_in_methods as management
from supertokens_rownd.config import get_request_config, resolve_plugin_config_snapshot
from supertokens_rownd import plugin_implementation
from supertokens_rownd.plugin import init
from supertokens_rownd.plugin_implementation import handle_connected_sign_in_methods
from supertokens_rownd.types import RowndPluginConfig

APP_CONFIG = "/auth/plugin/rownd/app-config"
RECIPES = ("session", "usermetadata", "passwordless", "accountlinking", "multitenancy")


@pytest.mark.parametrize("value", [None, True, [], {}, {"enabled": "true"}, {"enabled": None}, {"enabled": 1}])
@pytest.mark.asyncio
async def test_rejects_malformed_static_and_dynamic_settings(value):
    with pytest.raises(ValueError, match="connected_sign_in_methods"):
        init(disable_rownd_user_migration=True, connected_sign_in_methods=value)
    config = RowndPluginConfig(resolve_config=AsyncMock(return_value={"connected_sign_in_methods": value}))
    with pytest.raises(ValueError, match="connected_sign_in_methods"):
        await resolve_plugin_config_snapshot(config, "public", None, {})


@pytest.mark.parametrize(("static", "dynamic", "available"), [
    (None, None, False),
    (True, None, True),
    (True, False, False),
    (False, True, True),
])
def test_app_config_resolves_capability_per_tenant(rownd_client, static, dynamic, available):
    contexts = []

    async def resolve(context):
        contexts.append(context["tenant_id"])
        if dynamic is not None and context["tenant_id"] == "override":
            return {"connected_sign_in_methods": {"enabled": dynamic}}
        return {}

    config = {"resolve_config": resolve, "app_config": {"name": "Base app"}}
    if static is not None:
        config["connected_sign_in_methods"] = {"enabled": static}
    client = make_client("http://127.0.0.1:1", rownd_client, plugin_config=config)
    response = client.get(APP_CONFIG, params={"tenantId": "override"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    if available:
        assert response.json()["plugin_capabilities"] == {
            "connected_sign_in_methods": {"version": 1, "reconnect": {"version": 1}},
        }
    else:
        assert "plugin_capabilities" not in response.json()
    default_response = client.get(APP_CONFIG)
    assert ("plugin_capabilities" in default_response.json()) == (static is True)
    assert default_response.headers["cache-control"] == "no-store"
    assert contexts == ["override", "public"]


@pytest.mark.parametrize("missing", RECIPES)
@pytest.mark.asyncio
async def test_missing_recipe_hides_capability_and_disables_both_routes(monkeypatch, rownd_client, missing):
    monkeypatch.setattr(management, "is_recipe_initialized", lambda recipe: missing != recipe)
    config = RowndPluginConfig(connected_sign_in_methods={"enabled": True})
    client = make_client("http://127.0.0.1:1", rownd_client, plugin_config={"connected_sign_in_methods": {"enabled": True}})
    app_config = client.get(APP_CONFIG)
    assert app_config.headers["cache-control"] == "no-store"
    assert "plugin_capabilities" not in app_config.json()

    request = Mock(get_query_param=Mock(return_value=None), json=AsyncMock())
    session = Mock(spec=SessionContainer, get_tenant_id=Mock(return_value="public"), get_user_id=Mock(return_value="owner"))
    for disconnect in (False, True):
        response = Mock()
        await handle_connected_sign_in_methods(config, request, response, session, {}, disconnect=disconnect)
        response.set_header.assert_called_once_with("Cache-Control", "no-store")
        response.set_status_code.assert_called_once_with(404)
        response.set_json_content.assert_called_once_with({
            "status": "ERROR", "code": 404, "error_code": "SIGN_IN_METHODS_UNAVAILABLE",
            "message": "Connected sign-in methods are not available.",
        })
    request.json.assert_not_awaited()


@pytest.mark.asyncio
async def test_tenant_hint_cannot_select_another_tenant():
    resolve = AsyncMock()
    config = RowndPluginConfig(resolve_config=resolve)
    request = Mock(get_query_param=Mock(return_value="other"))
    session = Mock(spec=SessionContainer, get_tenant_id=Mock(return_value="public"), get_user_id=Mock(return_value="owner"))
    response = Mock()
    await handle_connected_sign_in_methods(config, request, response, session, {})
    response.set_status_code.assert_called_once_with(409)
    response.set_json_content.assert_called_once_with({
        "status": "ERROR", "code": 409, "error_code": "SIGN_IN_METHOD_ACCOUNT_CHANGED",
        "message": "The requested tenant does not match your session.",
    })
    resolve.assert_not_awaited()


@pytest.mark.parametrize("disconnect", [False, True])
@pytest.mark.asyncio
async def test_management_handler_binds_and_restores_resolved_configuration(monkeypatch, disconnect):
    resolve = AsyncMock(return_value={"connected_sign_in_methods": {"enabled": True}})
    config = RowndPluginConfig(resolve_config=resolve)

    async def manage(session, resolved, app_variant, context, *args, **kwargs):
        assert get_request_config(config) is resolved
        assert resolved.connected_sign_in_methods == {"enabled": True}
        return {"status": "OK"}

    monkeypatch.setattr(management, "is_recipe_initialized", lambda _: True)
    monkeypatch.setattr(
        plugin_implementation,
        "disconnect_connected_sign_in_method" if disconnect else "list_connected_sign_in_methods",
        manage,
    )
    request = Mock(get_query_param=Mock(return_value=None), json=AsyncMock(return_value={}))
    response = Mock()
    session = Mock(spec=SessionContainer, get_tenant_id=Mock(return_value="public"))
    await handle_connected_sign_in_methods(config, request, response, session, {}, disconnect=disconnect)
    response.set_json_content.assert_called_once_with({"status": "OK"})
    assert get_request_config(config) is config
