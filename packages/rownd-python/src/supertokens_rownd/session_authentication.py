from __future__ import annotations

import json
import math
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Awaitable, Callable, Iterator, Optional, cast
from uuid import uuid4

from supertokens_python import asyncio as core
from supertokens_python.interfaces import GetUserIdMappingOkResult
from supertokens_python.recipe.emailverification import EmailVerificationClaim
from supertokens_python.recipe.session import SessionContainer
from supertokens_python.recipe.session import asyncio as session_asyncio
from supertokens_python.recipe.session.interfaces import ClaimsValidationResult
from supertokens_python.types import LoginMethod, User
from supertokens_python.types.base import UserContext
from supertokens_python.utils import get_timestamp_ms

from .constants import PASSWORDLESS_RECEIPT_BINDING
from .errors import RowndEmailChangeError, RowndPluginError, RowndSignInMethodError
from .types import JsonDict

SESSION_AUTHENTICATION_KEY = "rownd_session_authentication"
PASSWORDLESS_AUTHENTICATION_RECEIPT = "rownd_passwordless_authentication_receipt"
SIGN_IN_METHOD_AUTHENTICATION_MAX_AGE_MS = 600_000
_proven_authentication: ContextVar[bool] = ContextVar("rownd_proven_authentication", default=False)
_owner_plan_validator: Optional[Callable[[JsonDict, UserContext], Awaitable[None]]] = None
_owner_plan_reader: Optional[Callable[[JsonDict], Optional[JsonDict]]] = None
_verified_email_destination: ContextVar[Optional[tuple[str, str]]] = ContextVar(
    "rownd_verified_email_destination", default=None
)


@dataclass(frozen=True)
class PasswordlessAuthentication:
    recipe_user_id: str
    email: str
    authenticated_at: int


@dataclass(frozen=True)
class ValidatedPasswordlessAuthentication:
    user_id: str
    tenant_id: str
    recipe_user_id: str
    session_handle: str
    email: str
    authenticated_at: int | float
    session_expires_at: int


def _retained_authentication_required(email: str) -> RowndSignInMethodError:
    return RowndSignInMethodError(
        "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED", 403,
        "Sign out and sign in with the retained email before disconnecting this method.",
        {"method": "email", "identifier": email},
    )


def assert_retained_passwordless_authentication_fresh(proof: ValidatedPasswordlessAuthentication) -> None:
    now = get_timestamp_ms()
    if (
        not math.isfinite(proof.authenticated_at) or proof.authenticated_at > now
        or now - proof.authenticated_at >= SIGN_IN_METHOD_AUTHENTICATION_MAX_AGE_MS
        or not math.isfinite(proof.session_expires_at) or proof.session_expires_at <= now
    ):
        raise _retained_authentication_required(proof.email)


async def immutable_recipe_user_id(id_: str, context: UserContext) -> str:
    mapping = await core.get_user_id_mapping(id_, "EXTERNAL", context)
    return mapping.supertokens_user_id if isinstance(mapping, GetUserIdMappingOkResult) else id_


def passwordless_session_receipt(
    user: Optional[User], metadata: JsonDict, session_recipe_id: str,
    tenant_id: str, consumed: PasswordlessAuthentication,
) -> Optional[tuple[JsonDict, JsonDict]]:
    from .rownd_compatibility import resolve_canonical_email_for_tenant

    recipe_id = consumed.recipe_user_id
    if not user or recipe_id != session_recipe_id:
        return None
    email = consumed.email.strip().lower()
    method = next((method for method in user.login_methods if
                   method.recipe_id == "passwordless" and method.recipe_user_id.get_as_string() == recipe_id
                   and tenant_id in method.tenant_ids), None)
    if not method or not method.verified or not method.email or method.email.strip().lower() != email:
        return None
    canonical = resolve_canonical_email_for_tenant(user, metadata, tenant_id, passwordless_only=True)
    if canonical["status"] != "SELECTED" or canonical["recipe_user_ids"] != [recipe_id]:
        return None
    # Core assigns the handle on creation. Bind the receipt to the signed token instead.
    binding = str(uuid4())
    return {PASSWORDLESS_RECEIPT_BINDING: binding}, {PASSWORDLESS_AUTHENTICATION_RECEIPT: {
        "version": 2, "userId": user.id, "tenantId": tenant_id, "recipeUserId": recipe_id,
        "email": email, "authenticatedAt": consumed.authenticated_at, "binding": binding,
    }}


async def assert_retained_passwordless_authentication(
    session: SessionContainer, user_id: str, tenant_id: str, recipe_user_id: str, email: str, context: UserContext,
) -> ValidatedPasswordlessAuthentication:
    from .utils import clear_supertokens_core_call_cache

    clear_supertokens_core_call_cache(context)
    sdk_recipe = session.get_recipe_user_id(context).get_as_string()
    live_recipe = await immutable_recipe_user_id(sdk_recipe, context)
    session_owner = session.get_user_id(context)
    immutable_owner = await immutable_recipe_user_id(session_owner, context)
    owner = await core.get_user(session_owner, context)
    expected_owner = owner if user_id == session_owner else await core.get_user(user_id, context)
    handle = session.get_handle(context)
    # The database is read after the graph to verify the initiating session still exists.
    information = await session_asyncio.get_session_information(handle, context)
    receipt = information.session_data_in_database.get(PASSWORDLESS_AUTHENTICATION_RECEIPT) if information else None
    if (
        not information or information.user_id not in (session_owner, immutable_owner)
        or information.tenant_id != tenant_id or information.session_handle != handle
        or information.recipe_user_id.get_as_string() != sdk_recipe
        or not owner or not expected_owner or owner.id != expected_owner.id
        or not isinstance(receipt, dict) or receipt.get("tenantId") != tenant_id
        or receipt.get("email") != email.strip().lower()
        or type(receipt.get("authenticatedAt")) not in (int, float)
        or session.get_tenant_id(context) != tenant_id or live_recipe != recipe_user_id
    ):
        raise _retained_authentication_required(email)
    version = receipt.get("version")
    if type(version) is not int or not (
        version == 1 and receipt.get("userId") == user_id and receipt.get("recipeUserId") == recipe_user_id
        and receipt.get("sessionHandle") == handle
        or version == 2 and receipt.get("userId") == owner.id and receipt.get("recipeUserId") == sdk_recipe
        and isinstance(receipt.get("binding"), str)
        and receipt["binding"] == session.get_access_token_payload(context).get(PASSWORDLESS_RECEIPT_BINDING)
    ):
        raise _retained_authentication_required(email)
    proof = ValidatedPasswordlessAuthentication(
        user_id, tenant_id, recipe_user_id, handle, email, receipt["authenticatedAt"], information.expiry,
    )
    assert_retained_passwordless_authentication_fresh(proof)
    return proof


@contextmanager
def verified_email_change_destination(tenant_id: str, email: str) -> Iterator[None]:
    # Only the verified completion path may bypass sign-in retirement to prepare its target.
    token = _verified_email_destination.set((tenant_id, email.strip().lower()))
    try:
        yield
    finally:
        _verified_email_destination.reset(token)


def is_verified_email_change_destination(tenant_id: str, email: str) -> bool:
    return _verified_email_destination.get() == (tenant_id, email.strip().lower())


async def assert_email_change_session_claims(handle: str, context: UserContext) -> None:
    result = await session_asyncio.validate_claims_for_session_handle(
        handle,
        lambda validators, _session, _context: [
            validator
            for validator in validators
            if getattr(getattr(validator, "claim", None), "key", None) != EmailVerificationClaim.key
        ],
        context,
    )
    if not isinstance(result, ClaimsValidationResult) or result.invalid_claims:
        raise RowndEmailChangeError("CONFLICT", 409, "email change session claims are invalid")


def register_owner_plan_reader(
    reader: Callable[[JsonDict], Optional[JsonDict]],
) -> None:
    """Bind the authoritative structural reader; input is raw owner metadata."""
    global _owner_plan_reader
    _owner_plan_reader = reader


def _read_owner_plan(metadata: JsonDict) -> Optional[JsonDict]:
    key = "rownd_migration_owner_consolidation"
    if key not in metadata:
        return None
    raw = metadata[key]
    if not isinstance(raw, dict) or type(raw.get("version")) is not int:
        raise RowndPluginError("Invalid owner consolidation checkpoint")
    if raw["version"] not in {1, 2}:
        raise RowndPluginError("Invalid owner consolidation checkpoint")
    if _owner_plan_reader is None:
        raise RowndPluginError("Owner consolidation checkpoint reader is unavailable")
    plan = _owner_plan_reader(metadata)
    if raw["version"] == 2 and plan is None:
        raise RowndPluginError("Invalid owner consolidation checkpoint")
    return plan


def register_owner_plan_validator(
    validator: Callable[[JsonDict, UserContext], Awaitable[None]],
) -> None:
    """Bind the reconciliation engine's fresh ownership, mapping, and checkpoint validator."""
    global _owner_plan_validator
    _owner_plan_validator = validator


@contextmanager
def proven_session_authentication() -> Iterator[None]:
    # Only credential-success paths may establish this private binding.
    token = _proven_authentication.set(True)
    try:
        yield
    finally:
        _proven_authentication.reset(token)


async def session_authentication_origin(
    user: Optional[User],
    recipe_user_id: Optional[str],
    payload: JsonDict,
    context: UserContext,
    creating: bool = False,
) -> Optional[str]:
    if creating and _proven_authentication.get():
        return "authenticated"
    if not creating:
        if payload.get(SESSION_AUTHENTICATION_KEY) == "authenticated":
            return "authenticated"
        if (
            payload.get(SESSION_AUTHENTICATION_KEY) == "instant"
            or payload.get("auth_level") == "instant"
        ):
            return "instant"
    if user is None or recipe_user_id is None:
        return "instant" if payload.get("auth_level") == "instant" else None

    from .supertokens_repository import freshly_resolve_sdk_user_id_to_internal

    if not creating:
        from .supertokens_repository import get_raw_user_metadata

        target = await freshly_resolve_sdk_user_id_to_internal(user.id, context)
        metadata = await get_raw_user_metadata(target, context)
        plan = _read_owner_plan(metadata)
        if plan is not None:
            if plan.get("status") != "COMPLETE" or plan.get("reservation"):
                raise RowndPluginError("Owner consolidation is incomplete")
            if _owner_plan_validator is None:
                raise RowndPluginError("Completed owner plan validation is unavailable")
            await _owner_plan_validator(plan, context)
            if recipe_user_id in ambiguous_owner_session_aliases(plan):
                # Unmarked sessions on moved aliases cannot prove their original credential.
                return "instant"

    def origin(method: LoginMethod) -> Optional[str]:
        provider = method.third_party.id if method.third_party else None
        if provider == "instant":
            return "instant"
        if provider != "guest":
            return "authenticated"
        return None

    candidates = [
        (method.recipe_user_id.get_as_string(), candidate)
        for method in user.login_methods
        if (candidate := origin(method)) is not None
    ]
    exact_index = next(
        (i for i, (method_id, _) in enumerate(candidates) if method_id == recipe_user_id),
        len(candidates),
    )
    exact_origin = candidates[exact_index][1] if exact_index < len(candidates) else None
    end = exact_index
    # Earlier aliases can override an exact match; only inspect through the last
    # candidate that could disagree, retaining the original login method order.
    while exact_origin is not None and end and candidates[end - 1][1] == exact_origin:
        end -= 1
    if end:
        recipe = await freshly_resolve_sdk_user_id_to_internal(recipe_user_id, context)
        for method_id, candidate in candidates[:end]:
            if await freshly_resolve_sdk_user_id_to_internal(method_id, context) == recipe:
                return candidate
    return exact_origin


def ambiguous_owner_session_aliases(plan: JsonDict) -> set[str]:
    """Extract aliases only after the authoritative checkpoint reader has accepted the plan."""
    if type(plan.get("version")) is not int:
        raise RowndPluginError("Invalid owner consolidation checkpoint")
    if plan.get("version") == 1:
        return set()
    if plan.get("version") != 2:
        raise RowndPluginError("Invalid owner consolidation checkpoint")

    def records(key: str) -> list[JsonDict]:
        values = plan.get(key, [])
        if not isinstance(values, list) or any(not isinstance(value, dict) for value in values):
            raise RowndPluginError("Invalid owner consolidation checkpoint")
        return cast(list[JsonDict], values)

    recipes = records("recipes")
    anchor = next((recipe for recipe in recipes if recipe.get("id") == plan.get("target")), None)
    if anchor is None:
        return set()
    try:
        serialized_identity = anchor["identity"]
        if not isinstance(serialized_identity, str):
            raise RowndPluginError("Invalid owner consolidation checkpoint")
        identity = json.loads(serialized_identity)
    except (KeyError, TypeError, ValueError):
        return set()
    if not (
        isinstance(identity, list)
        and len(identity) >= 5
        and identity[0] == "thirdparty"
        and isinstance(identity[3], dict)
        and identity[3].get("id") == "instant"
        and isinstance(identity[3].get("userId"), str)
        and identity[3]["userId"]
        and identity[4] == ["public"]
    ):
        return set()
    aliases = records("aliases")
    retired = records("retiredAliases")
    history = plan.get("legacySessionAliasHistory", {})
    if not isinstance(history, dict):
        raise RowndPluginError("Invalid owner consolidation checkpoint")
    history_aliases = history.get("aliases", [])
    if not isinstance(history_aliases, list) or any(
        not isinstance(alias, str) for alias in history_aliases
    ):
        raise RowndPluginError("Invalid owner consolidation checkpoint")
    if any(not isinstance(alias.get("id"), str) for alias in aliases + retired):
        raise RowndPluginError("Invalid owner consolidation checkpoint")
    return (
        set(cast(list[str], history_aliases))
        | {
            cast(str, alias["id"])
            for alias in aliases
            if (alias.get("from") is not None and alias["from"] != alias.get("to"))
            or (alias["id"] == identity[3]["userId"] and alias.get("to") != plan.get("target"))
        }
        | {cast(str, alias["id"]) for alias in retired}
    )
