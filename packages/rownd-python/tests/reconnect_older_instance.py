from __future__ import annotations

import asyncio
import json
import sys

from conftest import MockRowndClient, make_client
from supertokens_python.recipe.session import asyncio as sessions
from supertokens_python.recipe.session.exceptions import UnauthorisedError
from supertokens_python.recipe.thirdparty.types import UserInfo, UserInfoEmail
from supertokens_python.types import RecipeUserId


async def check(data):
    alias, blocked = data["alias"], data["blocked"]

    def override(provider):
        async def get_user_info(oauth_tokens, user_context):
            return UserInfo("subject-" + alias.removeprefix("rownd-"), UserInfoEmail(
                "sso-" + alias.removeprefix("rownd-") + "@example.com", True,
            ))

        provider.get_user_info = get_user_info
        return provider

    client = make_client(data["core"], MockRowndClient(), provider_override=override, enable_email_verification=True,
                         plugin_config={"metadata_mode": "canonical", "disable_rownd_user_migration": True})
    for marked in (False, True) if blocked else (False,):
        response = client.post(
            "/auth/signinup", headers={
                **(data["headers"] if marked else {}), "rid": "thirdparty", "st-auth-mode": "header", "fdi-version": "3.1",
            },
            json={
                "thirdPartyId": "google", "oAuthTokens": {}, "shouldTryLinkingWithSessionUser": marked,
                **({"reconnect": data["marker"]} if marked else {}),
            },
        )
        if blocked:
            assert response.json() == {"status": "SIGN_IN_UP_NOT_ALLOWED", "reason": "SIGN_IN_METHOD_DISCONNECTED"}
            assert "st-access-token" not in response.headers
        else:
            assert response.json()["status"] == "OK" and response.json()["user"]["id"] == alias

    try:
        native = await sessions.create_new_session_without_request_response("public", RecipeUserId(data["recipe"]))
    except UnauthorisedError as error:
        assert blocked and str(error) == "SIGN_IN_METHOD_DISCONNECTED"
    else:
        assert not blocked and native.get_user_id() == alias


if __name__ == "__main__":
    asyncio.run(check(json.load(sys.stdin)))
