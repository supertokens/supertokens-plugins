from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterator, Optional, TypedDict, TypeVar, cast

from supertokens_python import asyncio as core
from supertokens_python.interfaces import GetUserIdMappingOkResult
from supertokens_python.recipe.usermetadata import asyncio as metadata_api
from supertokens_python.types import LoginMethod, RecipeUserId, User
from supertokens_python.types.base import UserContext
from supertokens_python.utils import get_timestamp_ms
from typing_extensions import NotRequired, TypeGuard

from .constants import GUEST_AUTH_METHOD_ID, INSTANT_AUTH_METHOD_ID
from .errors import DisconnectedSignInMethodError
from .sign_in_method_policy_log import log_policy_event, sha256_node_utf8
from .types import JsonDict
from .utils import create_uncached_user_context

POLICY_PREFIX = "rownd_disconnected_sign_in_identity_"
_COMPLETION_PREFIX = POLICY_PREFIX + "completion_"
_CONFLICT_PREFIX = POLICY_PREFIX + "owner_transition_conflict_"
_INDEX_FIELD = POLICY_PREFIX + "index"
_INDEX_PREFIX = "rownd_dsi:"
_RECONNECT_PREFIX = "rownd_sign_in_method_reconnect_"
_RETIRED_ANCHOR = "rownd_retired_primary_anchor"
_T = TypeVar("_T")
_read_only_policy: ContextVar[bool] = ContextVar("rownd_read_only_sign_in_method_policy", default=False)


@contextmanager
def read_only_sign_in_method_policy() -> Iterator[None]:
    token = _read_only_policy.set(True)
    try:
        yield
    finally:
        _read_only_policy.reset(token)


def hash_sign_in_identity_parts(*parts: str) -> str:
    wire = json.dumps(parts, separators=(",", ":"), ensure_ascii=False)
    # JSON.stringify escapes isolated UTF-16 surrogates, but emits valid pairs as Unicode.
    wire = wire.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
    return sha256_node_utf8(re.sub(r"[\ud800-\udfff]", lambda match: f"\\u{ord(match[0]):04x}", wire))


def sign_in_identity_hash(tenant_id: str, provider_id: str, provider_user_id: str) -> str:
    return hash_sign_in_identity_parts(tenant_id, provider_id, provider_user_id)


def _hash(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _nonempty(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def real_provider(value: object) -> TypeGuard[str]:
    return _nonempty(value) and value not in (GUEST_AUTH_METHOD_ID, INSTANT_AUTH_METHOD_ID)


def is_disconnected_sign_in_method_metadata_key(key: str) -> bool:
    return key.startswith(POLICY_PREFIX)


def is_sign_in_method_operational_metadata_key(key: str) -> bool:
    return is_disconnected_sign_in_method_metadata_key(key) or key.startswith(_RECONNECT_PREFIX) or key == _RETIRED_ANCHOR


def sign_in_method_policy_fields(metadata: JsonDict) -> JsonDict:
    return {key: value for key, value in metadata.items() if is_disconnected_sign_in_method_metadata_key(key)}


def has_sign_in_method_policy(metadata: JsonDict) -> bool:
    return any(map(is_disconnected_sign_in_method_metadata_key, metadata))


def has_sign_in_method_restoration_block(metadata: JsonDict) -> bool:
    return _RETIRED_ANCHOR in metadata or has_sign_in_method_policy(metadata)


def _fresh(context: Optional[UserContext]) -> UserContext:
    return create_uncached_user_context(context or {})


async def _raw(user_id: str, context: Optional[UserContext]) -> JsonDict:
    return (await metadata_api.get_user_metadata(user_id, context)).metadata or {}


async def _mapping(user_id: str, context: Optional[UserContext]) -> Optional[GetUserIdMappingOkResult]:
    internal, external = await asyncio.gather(
        core.get_user_id_mapping(user_id, "SUPERTOKENS", context),
        core.get_user_id_mapping(user_id, "EXTERNAL", context),
    )
    if isinstance(internal, GetUserIdMappingOkResult):
        if isinstance(external, GetUserIdMappingOkResult) and (
            internal.supertokens_user_id != external.supertokens_user_id
            or internal.external_user_id != external.external_user_id
        ):
            raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
        return internal
    return external if isinstance(external, GetUserIdMappingOkResult) else None


async def _confirmed_absent(owner_id: str, context: Optional[UserContext]) -> bool:
    if await core.get_user(owner_id, context) or await _mapping(owner_id, context):
        return False
    raw = await _raw(owner_id, context)
    return all(key not in raw or raw[key] == owner_id for key in (
        "rownd_migration_canonical_target", "rownd_migration_target",
    ))


def _owner_index_key(owner_id: str) -> str:
    return f"{_INDEX_FIELD}:{sha256_node_utf8(owner_id)}"


class _IndexEntry(TypedDict):
    ownerId: str
    tenantId: str
    providerId: str


def _index_entries(raw: JsonDict) -> dict[str, Optional[_IndexEntry]]:
    entries: dict[str, Optional[_IndexEntry]] = {}
    for key, value in raw.items():
        if key != _INDEX_FIELD and not key.startswith(_INDEX_FIELD + ":"):
            continue
        entries[key] = None
        if not isinstance(value, dict) or type(value.get("version")) not in (int, float) or value["version"] != 1:
            continue
        owner, tenant, provider = value.get("ownerId"), value.get("tenantId"), value.get("providerId")
        if _nonempty(owner) and _nonempty(tenant) and real_provider(provider) and (
            key == _INDEX_FIELD or key == _owner_index_key(owner)
        ):
            entries[key] = {"ownerId": owner, "tenantId": tenant, "providerId": provider}
    return entries


async def assert_sign_in_identity_not_indexed(
    tenant_id: str, provider_id: str, provider_user_id: str, context: Optional[UserContext] = None,
) -> None:
    if not real_provider(provider_id):
        return
    index = await _raw(_INDEX_PREFIX + sign_in_identity_hash(tenant_id, provider_id, provider_user_id), context)
    for entry in _index_entries(index).values():
        if entry and entry["tenantId"] == tenant_id and entry["providerId"] == provider_id:
            try:
                if await _confirmed_absent(entry["ownerId"], context):
                    continue
            except Exception:
                pass
        owner_id = entry["ownerId"] if entry else None
        log_policy_event("rownd_disconnect_index_denied", "SIGN_IN_METHOD_DISCONNECTED", "signin", owner_id,
                         tenant_id=tenant_id, provider_id=provider_id)
        raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED", owner_id)


@dataclass(frozen=True)
class Owner:
    id: str
    user: Optional[User]
    mapping: Optional[GetUserIdMappingOkResult] = None

    @property
    def alias(self) -> str:
        return self.mapping.external_user_id if self.mapping else self.id


async def _owner_for(user_id: str, context: Optional[UserContext], visited: Optional[set[str]] = None) -> Owner:
    visited = set() if visited is None else visited
    if not _nonempty(user_id) or user_id in visited:
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
    visited.add(user_id)
    input_mapping, user = await asyncio.gather(_mapping(user_id, context), core.get_user(user_id, context))
    if user is None:
        if input_mapping:
            return Owner(input_mapping.supertokens_user_id, None, input_mapping)
        raw = await _raw(user_id, context)
        target = raw.get("rownd_migration_canonical_target")
        if target is None:
            target = raw.get("rownd_migration_target")
        if target is not None:
            if not isinstance(target, str):
                raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
            return await _owner_for(target, context, visited)
        return Owner(user_id, None)
    mapping = input_mapping if user.id == user_id else await _mapping(user.id, context)
    owner = Owner(mapping.supertokens_user_id if mapping else user.id, user, mapping)
    if input_mapping and input_mapping.supertokens_user_id != owner.id and not any(
        method.recipe_user_id.get_as_string() in (input_mapping.supertokens_user_id, input_mapping.external_user_id)
        for method in user.login_methods
    ):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
    return owner


def _conflict_key(previous_owner: str) -> str:
    return _CONFLICT_PREFIX + sha256_node_utf8(previous_owner)


class _Identity(TypedDict):
    tenantId: str
    identityHash: str


class DisconnectedSignInMethod(_Identity):
    version: int
    userId: str
    providerId: str
    recipeUserId: str
    completed: NotRequired[bool]


class _Unknown(TypedDict, total=False):
    key: str
    identity: _Identity


class _Invalid(TypedDict):
    key: str
    reason: str
    removable: bool


class _Fence(TypedDict):
    key: str
    previousOwnerId: str


class _PolicyRow(TypedDict):
    intents: list[DisconnectedSignInMethod]
    completions: list[DisconnectedSignInMethod]
    fences: list[_Fence]
    invalid: list[_Invalid]
    unknown: list[_Unknown]


def _identity_fields(value: JsonDict, key: str, *, unknown: bool = False) -> Optional[_Identity]:
    tenant, provider, subject, stored_hash = (
        value.get("tenantId"), value.get("providerId"), value.get("providerUserId"), value.get("identityHash"),
    )
    if not _nonempty(tenant) or not real_provider(provider):
        return None
    if _nonempty(subject) and (unknown or "identityHash" not in value):
        identity_hash = sign_in_identity_hash(tenant, provider, subject)
    elif _hash(stored_hash) and (unknown or "providerUserId" not in value):
        identity_hash = stored_hash
        if unknown and key not in (POLICY_PREFIX + identity_hash, _COMPLETION_PREFIX + identity_hash):
            return None
    else:
        return None
    return {"tenantId": tenant, "identityHash": identity_hash}


def _inspect_policy_row(owner_id: str, metadata: JsonDict) -> _PolicyRow:
    methods: dict[str, DisconnectedSignInMethod] = {}
    completions: dict[str, DisconnectedSignInMethod] = {}
    fences: list[_Fence] = []
    invalid: list[_Invalid] = []
    unknown: list[_Unknown] = []

    def malformed(key: str, reason: str, removable: bool = True) -> None:
        invalid.append({"key": key, "reason": reason, "removable": removable})

    for key, value in sign_in_method_policy_fields(metadata).items():
        if not isinstance(value, dict):
            malformed(key, "Invalid owner-transition fence" if key.startswith(_CONFLICT_PREFIX)
                      else "Invalid version 1 record fields")
            continue
        is_v1 = type(value.get("version")) in (int, float) and value["version"] == 1
        if "version" in value and not is_v1:
            identity = _identity_fields(value, key, unknown=True) if value.get("userId", owner_id) == owner_id else None
            unknown.append({"key": key, "identity": identity} if identity else {"key": key})
        elif key.startswith(_CONFLICT_PREFIX):
            previous = value.get("previousOwnerId")
            if (
                not is_v1 or value.get("userId") != owner_id or not _nonempty(previous)
                or key != _conflict_key(previous)
            ):
                malformed(key, "Invalid owner-transition fence")
            else:
                fences.append({"key": key, "previousOwnerId": previous})
        elif (
            not is_v1 or value.get("userId") != owner_id or not _nonempty(value.get("tenantId"))
            or not _nonempty(recipe := value.get("recipeUserId")) or not real_provider(provider := value.get("providerId"))
        ):
            malformed(key, "Invalid version 1 record fields")
        elif (fields := _identity_fields(value, key)) is None:
            malformed(key, "Invalid sign-in identity hash")
        else:
            entry: DisconnectedSignInMethod = {
                "version": 1, "userId": owner_id, "recipeUserId": recipe, "providerId": provider, **fields,
            }
            if key.startswith(_COMPLETION_PREFIX):
                if key != _COMPLETION_PREFIX + fields["identityHash"] or value.get("completed") is not True:
                    malformed(key, "Invalid completion key or marker")
                else:
                    completions[key] = {**entry, "completed": True}
            elif key != POLICY_PREFIX + fields["identityHash"] or "completed" in value:
                malformed(key, "Invalid intent key or marker")
            else:
                methods[key] = entry
    for key, completion in completions.items():
        intent_key = POLICY_PREFIX + completion["identityHash"]
        if methods.get(intent_key) != {k: v for k, v in completion.items() if k != "completed"}:
            if not any(record.get("key") == intent_key for record in unknown):
                malformed(key, "Completion has no matching version 1 intent", False)
        else:
            methods[intent_key] = completion
    return {"intents": list(methods.values()), "completions": list(completions.values()),
            "fences": fences, "invalid": invalid, "unknown": unknown}


@dataclass(frozen=True)
class Policy:
    methods: list[DisconnectedSignInMethod]
    identities: list[_Identity]
    unknown: bool


def _parse_policy(owner_id: str, metadata: JsonDict, *, authentication: bool = False) -> Policy:
    row = _inspect_policy_row(owner_id, metadata)
    if row["unknown"]:
        log_policy_event(
            "rownd_disconnect_unknown_version", "DISCONNECT_POLICY_INVALID",
            "auth" if authentication else "management", owner_id, count=len(row["unknown"]), level=logging.WARNING,
        )
    if row["invalid"] or (row["unknown"] and not authentication):
        raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner_id)
    if row["fences"]:
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", owner_id)
    return Policy(row["intents"], [
        *row["intents"], *row["completions"],
        *(identity for entry in row["unknown"] if (identity := entry.get("identity")) is not None),
    ], bool(row["unknown"]))


def merge_sign_in_method_policy(owner_id: str, primary: JsonDict, published: JsonDict) -> JsonDict:
    from .supertokens_repository import json_values_equal

    policy = sign_in_method_policy_fields(primary)
    for key, value in sign_in_method_policy_fields(published).items():
        if key in policy and not json_values_equal(policy[key], value):
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner_id)
        policy[key] = value
    return policy


def _pinned_owners(owner_id: str, metadata: JsonDict) -> list[str]:
    from .admin_planning import AdministrativePolicyError, read_owner_plan

    raw = metadata.get("rownd_migration_owner_consolidation")
    if not isinstance(raw, dict) or raw.get("version") != 2:
        return []
    try:
        plan = read_owner_plan(metadata)
    except AdministrativePolicyError:
        return []
    if plan and plan["target"] == owner_id and not plan.get("reservation"):
        return list(dict.fromkeys(member["owner"] for member in plan["initial"]["graph"]))
    return []


async def _protected_rows(owner: Owner, context: Optional[UserContext], *, both: bool = False) -> dict[str, str | bool]:
    ids = list(dict.fromkeys(
        method.recipe_user_id.get_as_string() for method in owner.user.login_methods
        if method.recipe_user_id.get_as_string() not in (owner.id, owner.alias)
    )) if owner.user else []
    mappings = await asyncio.gather(*(
        _mapping(id_, context) if both else core.get_user_id_mapping(id_, "EXTERNAL", context)
        for id_ in ids
    ))
    rows: dict[str, str | bool] = {}
    for id_, mapping in zip(ids, mappings):
        internal = mapping.supertokens_user_id if isinstance(mapping, GetUserIdMappingOkResult) else id_
        rows[internal] = internal
        rows[id_] = internal
    return rows


def _is_reassociated(id_: str, binding: str | bool, metadata: JsonDict) -> bool:
    return any(binding is True or (isinstance(value, dict) and value.get("userId") in (id_, binding))
               for value in sign_in_method_policy_fields(metadata).values())


async def _assert_graph(
    owner: Owner, metadata: JsonDict, linked: dict[str, str | bool], context: Optional[UserContext],
) -> None:
    rows = {**linked, **dict.fromkeys(_pinned_owners(owner.id, metadata), True)}
    rows.pop(owner.id, None)
    raw = await asyncio.gather(*(_raw(id_, context) for id_ in rows))
    if any(_is_reassociated(id_, binding, literal) for (id_, binding), literal in zip(rows.items(), raw)):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", owner.id)


async def _read_owner_rows(owner: Owner, context: UserContext) -> JsonDict:
    primary = await _raw(owner.id, context)
    if owner.alias == owner.id:
        return primary
    return {**primary, **merge_sign_in_method_policy(owner.id, primary, await _raw(owner.alias, context))}


async def _read_policy(owner: Owner, context: UserContext) -> Policy:
    raw = await _read_owner_rows(owner, context)
    if owner.mapping:
        await _mapping(owner.alias, context)
    await _assert_graph(owner, raw, await _protected_rows(owner, context, both=True), context)
    return _parse_policy(owner.id, raw)


async def get_disconnected_sign_in_methods(
    user_id: str, context: Optional[UserContext] = None,
) -> list[DisconnectedSignInMethod]:
    context = _fresh(context)
    return (await _read_policy(await _owner_for(user_id, context), context)).methods


def _assert_same_owner(expected: Owner, current: Owner) -> None:
    if current.user is None or current.id != expected.id or current.alias != expected.alias:
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")


async def _persist_owner_policy(owner: Owner, key: str, record: JsonDict, context: Optional[UserContext]) -> None:
    # Canonical reads see the SDK row first.
    for id_ in dict.fromkeys((owner.alias, owner.id)):
        await metadata_api.update_user_metadata(id_, {key: record}, context)


class ReconnectRecord(_Identity):
    version: int
    attemptId: str
    userId: str
    providerId: str
    disconnectedRecipeUserId: str
    startedAt: int | float


def _read_reconnect_records(owner_id: str, metadata: JsonDict) -> list[ReconnectRecord]:
    records: list[ReconnectRecord] = []
    for key, value in metadata.items():
        if not key.startswith(_RECONNECT_PREFIX) or not isinstance(value, dict) or (
            type(value.get("version")) not in (int, float) or value["version"] != 1
        ):
            continue
        hash_, at = value.get("identityHash"), value.get("startedAt")
        attempt, tenant = value.get("attemptId"), value.get("tenantId")
        provider, recipe = value.get("providerId"), value.get("disconnectedRecipeUserId")
        if (
            value.get("userId") == owner_id and _hash(hash_) and key == _RECONNECT_PREFIX + hash_
            and _nonempty(attempt) and _nonempty(tenant) and real_provider(provider) and _nonempty(recipe)
            and (type(at) is int or (type(at) is float and math.isfinite(at)))
        ):
            records.append({
                "version": 1, "attemptId": attempt, "userId": owner_id, "tenantId": tenant,
                "providerId": provider, "identityHash": hash_, "disconnectedRecipeUserId": recipe, "startedAt": at,
            })
    return records


@dataclass(frozen=True)
class ReconnectState:
    records: list[DisconnectedSignInMethod]
    attempts: list[ReconnectRecord]
    indexed: set[str]


async def read_reconnect_state(
    owner_id: str, policy: list[DisconnectedSignInMethod], context: UserContext,
) -> ReconnectState:
    owner = await _owner_for(owner_id, _fresh(context))
    if owner_id not in (owner.id, owner.alias):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", owner_id)
    rows = await asyncio.gather(*(_raw(id_, _fresh(context)) for id_ in dict.fromkeys((owner.alias, owner.id))))
    attempts = [attempt for row in rows for attempt in _read_reconnect_records(owner.id, row)]
    hashes = list(dict.fromkeys(entry["identityHash"] for entry in (*policy, *attempts)))
    keys = await asyncio.gather(*(_owned_index_keys(_INDEX_PREFIX + hash_, owner.id, context) for hash_ in hashes))
    indexed = {hash_ for hash_, owned in zip(hashes, keys) if owned}
    records = {record["identityHash"]: record for record in policy}
    for attempt in attempts:
        hash_ = attempt["identityHash"]
        if hash_ in indexed:
            records.setdefault(hash_, {
                "version": 1, "userId": attempt["userId"], "tenantId": attempt["tenantId"],
                "providerId": attempt["providerId"], "identityHash": hash_,
                "recipeUserId": attempt["disconnectedRecipeUserId"], "completed": True,
            })
    return ReconnectState(list(records.values()), attempts, indexed)


async def assert_reconnect_index_allowed(record: DisconnectedSignInMethod, context: UserContext) -> bool:
    fresh = _fresh(context)
    for entry in _index_entries(await _raw(_INDEX_PREFIX + record["identityHash"], fresh)).values():
        if not entry or entry["tenantId"] != record["tenantId"] or entry["providerId"] != record["providerId"]:
            return False
        if entry["ownerId"] != record["userId"]:
            try:
                if await _confirmed_absent(entry["ownerId"], fresh):
                    continue
            except Exception:
                pass
            return False
    return True


async def _reconnect_owner(owner_id: str, context: UserContext) -> Owner:
    owner = await _owner_for(owner_id, _fresh(context))
    if not owner.user or owner.id != owner_id:
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", owner_id)
    return owner


async def write_reconnect_record(record: DisconnectedSignInMethod, attempt_id: str, context: UserContext) -> None:
    from .supertokens_repository import json_values_equal

    owner = await _reconnect_owner(record["userId"], context)
    key = _RECONNECT_PREFIX + record["identityHash"]
    at = get_timestamp_ms()
    value = {
        "version": 1, "attemptId": attempt_id, "userId": owner.id, "tenantId": record["tenantId"],
        "providerId": record["providerId"], "identityHash": record["identityHash"],
        "disconnectedRecipeUserId": record["recipeUserId"], "startedAt": at,
    }
    patch: JsonDict = {key: value}
    if record["recipeUserId"] == owner.id:
        patch[_RETIRED_ANCHOR] = {"version": 1, "userId": owner.id, "at": at}
    for id_ in dict.fromkeys((owner.alias, owner.id)):
        await metadata_api.update_user_metadata(id_, patch, _fresh(context))
        saved = await _raw(id_, _fresh(context))
        if any(not json_values_equal(saved.get(key), value) for key, value in patch.items()):
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner.id)


async def lift_reconnect_policy(
    record: DisconnectedSignInMethod, attempt_id: str, context: UserContext,
    verify: Callable[[], Awaitable[None]], set_step: Callable[[str], None],
) -> None:
    owner = await _reconnect_owner(record["userId"], context)
    assert owner.user
    sdk_id = owner.user.id
    hash_ = record["identityHash"]
    index = _INDEX_PREFIX + hash_
    intent, completion = POLICY_PREFIX + hash_, _COMPLETION_PREFIX + hash_
    attempt_key = _RECONNECT_PREFIX + hash_

    def policy_for(raw: JsonDict) -> Optional[DisconnectedSignInMethod]:
        current = next((entry for entry in _parse_policy(owner.id, raw).methods if entry["identityHash"] == hash_), None)
        if current and {**current, "completed": True} != record:
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner.id)
        return current

    def same_attempt(raw: JsonDict) -> bool:
        value = raw.get(attempt_key)
        return isinstance(value, dict) and value.get("attemptId") == attempt_id

    await verify()
    sdk_policy = policy_for(await _raw(sdk_id, _fresh(context)))
    if not (sdk_policy and sdk_policy.get("completed")) and (
        record in (await _read_policy(owner, _fresh(context))).methods or await _owned_index_keys(index, owner.id, context)
    ):
        # Older canonical readers need SDK-visible policy before the index is removed.
        set_step("lift_policy")
        await verify()
        await metadata_api.update_user_metadata(sdk_id, {
            intent: {key: value for key, value in dict(record).items() if key != "completed"},
            completion: dict(record),
        }, _fresh(context))
        restored = policy_for(await _raw(sdk_id, _fresh(context)))
        if not restored or not restored.get("completed"):
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner.id)

    async def verify_index_removed() -> None:
        if await _owned_index_keys(index, owner.id, context) or not await assert_reconnect_index_allowed(record, context):
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner.id)

    set_step("lift_index")
    await verify()
    await _remove_keys(index, await _owned_index_keys(index, owner.id, context), _fresh(context))
    await verify_index_removed()
    # The SDK-visible write commits the lift, including for older instances.
    for id_ in dict.fromkeys((owner.id, sdk_id)):
        await verify()
        raw = await _raw(id_, _fresh(context))
        current, remove_attempt = policy_for(raw), same_attempt(raw)
        removals = [*([intent, completion] if current else []), *([attempt_key] if remove_attempt else [])]
        if not removals:
            continue
        set_step("lift_policy" if current else "lift_record")
        await _remove_keys(id_, removals, _fresh(context))
        saved = await _raw(id_, _fresh(context))
        if intent in saved or completion in saved or (remove_attempt and same_attempt(saved)):
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner.id)
    await verify()
    await verify_index_removed()


async def _write_identity_index(method: DisconnectedSignInMethod, context: UserContext) -> None:
    owner, tenant, provider = method["userId"], method["tenantId"], method["providerId"]
    id_ = _INDEX_PREFIX + method["identityHash"]
    if any(entry == {"ownerId": owner, "tenantId": tenant, "providerId": provider}
           for entry in _index_entries(await _raw(id_, context)).values()):
        return
    # Owner-bound keys ensure deleted-owner cleanup cannot remove another owner's entry.
    await metadata_api.update_user_metadata(id_, {_owner_index_key(owner): {
        "version": 1, "ownerId": owner, "tenantId": tenant, "providerId": provider, "at": get_timestamp_ms(),
    }}, context)


def _validated_disconnect_hash(
    user_id: str, recipe_user_id: str, tenant_id: str, provider_id: str,
    provider_user_id: Optional[str], identity_hash: Optional[str],
) -> str:
    if not all(map(_nonempty, (user_id, recipe_user_id, tenant_id))) or not real_provider(provider_id):
        raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID")
    if identity_hash is None and _nonempty(provider_user_id):
        identity_hash = sign_in_identity_hash(tenant_id, provider_id, provider_user_id)
    if not _hash(identity_hash):
        raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID")
    return identity_hash


async def record_disconnected_sign_in_method(
    *, user_id: str, recipe_user_id: str, tenant_id: str, provider_id: str,
    provider_user_id: Optional[str] = None, identity_hash: Optional[str] = None,
    context: Optional[UserContext] = None, before_commit: Optional[Callable[[], Awaitable[None]]] = None,
) -> None:
    identity_hash = _validated_disconnect_hash(user_id, recipe_user_id, tenant_id, provider_id, provider_user_id, identity_hash)
    context = _fresh(context)
    owner = await _owner_for(user_id, context)
    if user_id not in (owner.id, owner.alias):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
    policy = await _read_policy(owner, context)
    mapping = await _mapping(recipe_user_id, context)
    recipe_id = mapping.supertokens_user_id if mapping else recipe_user_id
    existing = next((entry for entry in policy.methods if entry["identityHash"] == identity_hash
                     and entry["tenantId"] == tenant_id and entry["providerId"] == provider_id), None)
    if existing:
        if existing["recipeUserId"] != recipe_id:
            raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED")
        context = _fresh(context)
        current = await _owner_for(user_id, context)
        _assert_same_owner(owner, current)
        if not any(entry["identityHash"] == identity_hash and entry["recipeUserId"] == recipe_id
                   for entry in (await _read_policy(current, context)).methods):
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID")
        if before_commit is not None:
            await before_commit()
        if current.mapping:
            fields = sign_in_method_policy_fields(await _read_owner_rows(current, context))
            for id_ in (current.alias, current.id):
                literal = await _raw(id_, context)
                missing = {key: value for key, value in fields.items() if key not in literal}
                if missing:
                    await metadata_api.update_user_metadata(id_, missing, context)
        await _write_identity_index(existing, context)
        return
    candidate = await _owner_for(recipe_user_id, context)
    method = await _recipe_method(owner, recipe_user_id, context, strict=True)
    if (
        not owner.user or candidate.id != owner.id or not method or method.recipe_id != "thirdparty"
        or tenant_id not in method.tenant_ids or not method.third_party or method.third_party.id != provider_id
        or sign_in_identity_hash(tenant_id, provider_id, method.third_party.user_id) != identity_hash
    ):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
    record: DisconnectedSignInMethod = {
        "version": 1, "userId": owner.id, "recipeUserId": recipe_id, "tenantId": tenant_id,
        "providerId": provider_id, "identityHash": identity_hash,
    }
    if before_commit is not None:
        await before_commit()
    await _persist_owner_policy(owner, POLICY_PREFIX + identity_hash, cast(JsonDict, dict(record)), context)
    await _write_identity_index(record, context)
    context = _fresh(context)
    current = await _owner_for(user_id, context)
    _assert_same_owner(owner, current)
    if not any(entry["identityHash"] == identity_hash and entry["recipeUserId"] == recipe_id
               for entry in (await _read_policy(current, context)).methods):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")


async def complete_disconnected_sign_in_method(
    *, user_id: str, recipe_user_id: str, tenant_id: str, provider_id: str,
    provider_user_id: Optional[str] = None, identity_hash: Optional[str] = None,
    context: Optional[UserContext] = None,
) -> None:
    identity_hash = _validated_disconnect_hash(user_id, recipe_user_id, tenant_id, provider_id, provider_user_id, identity_hash)
    context = _fresh(context)
    owner = await _owner_for(user_id, context)
    if not owner.user or user_id not in (owner.id, owner.alias):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
    mapping = await _mapping(recipe_user_id, context)
    recipe_id = mapping.supertokens_user_id if mapping else recipe_user_id
    existing = next((entry for entry in (await _read_policy(owner, context)).methods
                     if entry["identityHash"] == identity_hash and entry["tenantId"] == tenant_id
                     and entry["providerId"] == provider_id), None)
    if not existing or existing["recipeUserId"] != recipe_id:
        raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID")
    if "completed" not in existing:
        completion: DisconnectedSignInMethod = {**existing, "completed": True}
        await _persist_owner_policy(owner, _COMPLETION_PREFIX + identity_hash, cast(JsonDict, dict(completion)), context)
    context = _fresh(context)
    current = await _owner_for(user_id, context)
    _assert_same_owner(owner, current)
    if not any(entry["identityHash"] == identity_hash and entry["recipeUserId"] == recipe_id and "completed" in entry
               for entry in (await _read_policy(current, context)).methods):
        raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID")


@dataclass(frozen=True)
class PolicyGate:
    owner: Owner
    policy: Optional[Policy] = None
    linked_rows: Optional[dict[str, str | bool]] = None
    retired_anchor: bool = False


class PolicyPresence(TypedDict):
    user: Optional[User]
    primary_user_id: str
    primary_metadata: JsonDict
    combined_metadata: JsonDict
    linked_metadata: list[tuple[str, JsonDict]]
    sdk_metadata: Optional[JsonDict]


async def read_policy_gate(
    reference: str, context: Optional[UserContext] = None, *, user: Optional[User] = None,
    presence: Optional[PolicyPresence] = None, previous: Optional[PolicyGate] = None,
) -> PolicyGate:
    from .supertokens_repository import inspect_user_presentation_metadata

    if presence is None:
        presence = await inspect_user_presentation_metadata(reference, context, user)
    user = presence["user"]
    primary = presence["primary_user_id"]
    metadata = presence["primary_metadata"]
    linked = presence.get("linked_metadata", [])
    sdk_id = user.id if user else reference
    published = presence.get("sdk_metadata") or dict(linked).get(sdk_id, {})
    internal_policy: JsonDict = {}
    if primary == sdk_id and any(key.startswith(_RECONNECT_PREFIX) for key in metadata):
        mapping = await core.get_user_id_mapping(sdk_id, "EXTERNAL", context)
        if isinstance(mapping, GetUserIdMappingOkResult) and mapping.supertokens_user_id != sdk_id and (
            _read_reconnect_records(mapping.supertokens_user_id, metadata)
        ):
            internal_policy = await _raw(mapping.supertokens_user_id, context)
    for id_, raw in linked:
        if id_ != sdk_id and any(
            isinstance(value, dict) and isinstance(value.get("userId"), str) and value["userId"] != primary
            for value in sign_in_method_policy_fields(raw).values()
        ):
            raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", primary)
    retired_anchor = _RETIRED_ANCHOR in metadata or _RETIRED_ANCHOR in published
    if not retired_anchor and not any(map(has_sign_in_method_policy, (metadata, published, internal_policy))):
        return PolicyGate(Owner(primary, user))
    owner = None
    rows = None
    if previous and previous.policy and previous.owner.user and previous.owner.user.id == sdk_id and (
        not linked or primary == previous.owner.id
    ):
        def ids(snapshot: User) -> list[str]:
            return sorted(method.recipe_user_id.get_as_string() for method in snapshot.login_methods)

        live = await core.get_user(reference, context)
        if live and live.id == sdk_id and ids(live) == ids(previous.owner.user):
            owner = Owner(previous.owner.id, live, previous.owner.mapping)
            rows = previous.linked_rows
    if owner is None:
        owner = await _owner_for(reference, context)
    if owner.user is None or owner.user.id != sdk_id:
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", owner.id)
    merged = {**metadata, **merge_sign_in_method_policy(
        owner.id, metadata, merge_sign_in_method_policy(owner.id, internal_policy, published),
    )}
    policy = _parse_policy(owner.id, merged, authentication=True)
    if policy.unknown and not policy.methods:
        return PolicyGate(owner, policy, retired_anchor=retired_anchor)
    if rows is None:
        rows = await _protected_rows(owner, context)
    await _assert_graph(owner, merged, rows, context)
    return PolicyGate(owner, policy, rows, retired_anchor)


def assert_identity_allowed_by_owner(
    tenant_id: str, provider_id: str, provider_user_id: str, policy: Policy, owner_id: str,
) -> None:
    identity_hash = sign_in_identity_hash(tenant_id, provider_id, provider_user_id)
    if any(entry["tenantId"] == tenant_id and entry["identityHash"] == identity_hash for entry in policy.identities):
        raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED", owner_id)


def _assert_method_allowed(method: LoginMethod, tenant_id: str, gate: PolicyGate) -> None:
    if gate.policy and method.recipe_id == "thirdparty" and method.third_party:
        assert_identity_allowed_by_owner(tenant_id, method.third_party.id, method.third_party.user_id,
                                         gate.policy, gate.owner.id)


async def _assert_method_not_indexed(method: LoginMethod, tenant_id: str, context: Optional[UserContext]) -> None:
    if method.recipe_id == "thirdparty" and method.third_party:
        await assert_sign_in_identity_not_indexed(tenant_id, method.third_party.id, method.third_party.user_id, context)


def _retired_primary(gate: PolicyGate, recipe_id: str) -> bool:
    return recipe_id in (gate.owner.id, gate.owner.alias) and (
        gate.retired_anchor or bool(gate.policy and any(
            entry["recipeUserId"] == gate.owner.id for entry in gate.policy.methods
        ))
    )


def _retired_recipe(gate: PolicyGate, recipe_id: str, tenant_id: str) -> bool:
    return _retired_primary(gate, recipe_id) or bool(gate.policy and any(
        entry["tenantId"] == tenant_id and entry["recipeUserId"] == recipe_id for entry in gate.policy.methods
    ))


def is_login_method_allowed_by_policy_gate(method: LoginMethod, tenant_id: str, gate: PolicyGate) -> bool:
    if _retired_primary(gate, method.recipe_user_id.get_as_string()):
        return False
    if not gate.policy or (gate.policy.unknown and not gate.policy.methods):
        return True
    if _retired_recipe(gate, method.recipe_user_id.get_as_string(), tenant_id):
        return False
    try:
        _assert_method_allowed(method, tenant_id, gate)
    except DisconnectedSignInMethodError:
        return False
    return True


async def _recipe_method(
    owner: Owner, recipe_id: str, context: Optional[UserContext], *, strict: bool,
) -> Optional[LoginMethod]:
    if owner.user is None:
        return None
    methods = owner.user.login_methods
    exact = next((method for method in methods if method.recipe_user_id.get_as_string() == recipe_id), None)
    if exact:
        return exact
    mapping = await (_mapping(recipe_id, context) if strict else core.get_user_id_mapping(recipe_id, "EXTERNAL", context))
    ids = {recipe_id}
    if isinstance(mapping, GetUserIdMappingOkResult):
        ids.add(mapping.supertokens_user_id)
        if strict:
            ids.add(mapping.external_user_id)
    return next((method for method in methods if method.recipe_user_id.get_as_string() in ids), None)


async def check_sign_in_method_authentication(
    user_id: str, recipe_user_id: RecipeUserId, tenant_id: str, context: Optional[UserContext] = None,
    *, user: Optional[User] = None, presence: Optional[PolicyPresence] = None, previous: Optional[PolicyGate] = None,
    check_index: bool = False,
) -> tuple[PolicyGate, Optional[LoginMethod]]:
    gate = await read_policy_gate(user_id, context, user=user, presence=presence, previous=previous)
    recipe_id = recipe_user_id.get_as_string()
    if _retired_primary(gate, recipe_id):
        raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED", gate.owner.id)
    method = None
    if gate.policy:
        strict = not gate.policy.unknown or bool(gate.policy.methods)
        if strict and _retired_recipe(gate, recipe_id, tenant_id):
            raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED", gate.owner.id)
        method = await _recipe_method(gate.owner, recipe_id, context, strict=strict)
        if strict and (method is None or tenant_id not in method.tenant_ids):
            raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
        if method:
            _assert_method_allowed(method, tenant_id, gate)
    if check_index:
        method = method or await _recipe_method(gate.owner, recipe_id, context, strict=False)
        if method:
            await _assert_method_not_indexed(method, tenant_id, context)
    return gate, method


async def check_sign_in_method_refresh(
    user_id: str, recipe_user_id: RecipeUserId, tenant_id: str, context: UserContext,
) -> None:
    user = await core.get_user(user_id, context)
    if user is None:
        return
    method = next((entry for entry in user.login_methods if
                   entry.recipe_user_id.get_as_string() == recipe_user_id.get_as_string()), None)
    if method and (method.recipe_id != "thirdparty" or not real_provider(method.third_party and method.third_party.id)):
        return
    await check_sign_in_method_authentication(user_id, recipe_user_id, tenant_id, context, user=user, check_index=True)


async def assert_not_retired_primary_recipe(recipe_id: str, user: User, context: UserContext) -> None:
    gate = await read_policy_gate(user.id, context, user=user)
    if _retired_primary(gate, recipe_id):
        raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED", gate.owner.id)


async def assert_standalone_link_candidate_has_no_policy(recipe_id: str, context: Optional[UserContext]) -> JsonDict:
    raw, mapping = await asyncio.gather(_raw(recipe_id, context), core.get_user_id_mapping(recipe_id, "EXTERNAL", context))
    if has_sign_in_method_policy(raw) or (
        isinstance(mapping, GetUserIdMappingOkResult) and mapping.supertokens_user_id != recipe_id
        and has_sign_in_method_policy(await _raw(mapping.supertokens_user_id, context))
    ):
        raise DisconnectedSignInMethodError("DISCONNECT_RESTORATION_BLOCKED")
    return raw


@dataclass(frozen=True)
class LinkPolicyCheck:
    donor_metadata: Optional[JsonDict] = None
    confirm: Optional[Callable[[User], Awaitable[None]]] = None


async def assert_sign_in_method_link_allowed(
    primary_user_id: str, recipe_user_id: RecipeUserId, context: Optional[UserContext] = None,
) -> Optional[LinkPolicyCheck]:
    from .supertokens_repository import inspect_user_presentation_metadata

    recipe_id = recipe_user_id.get_as_string()
    candidate = await core.get_user(recipe_id, context)
    if candidate is None:
        return None
    donor_metadata = (
        None if candidate.is_primary_user else await assert_standalone_link_candidate_has_no_policy(candidate.id, context)
    )
    methods = [
        method for method in candidate.login_methods
        if method.recipe_id == "thirdparty" and method.third_party and real_provider(method.third_party.id)
    ]
    if not methods and not candidate.is_primary_user:
        return LinkPolicyCheck(donor_metadata)
    presence = await inspect_user_presentation_metadata(primary_user_id, context)
    gate = await read_policy_gate(primary_user_id, context, presence=presence)
    sdk_id = presence["user"].id if presence["user"] else None
    same_owner = candidate.id == sdk_id
    if same_owner and _retired_primary(gate, recipe_id):
        raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED", gate.owner.id)
    if not same_owner and candidate.is_primary_user and (await read_policy_gate(recipe_id, context, user=candidate)).policy:
        raise DisconnectedSignInMethodError("DISCONNECT_RESTORATION_BLOCKED")
    checked_methods = [method for method in methods if not same_owner or method.recipe_user_id.get_as_string() == recipe_id]
    for method in checked_methods:
        for tenant_id in method.tenant_ids:
            _assert_method_allowed(method, tenant_id, gate)
            if not same_owner:
                await _assert_method_not_indexed(method, tenant_id, context)
    if not gate.policy and not methods:
        return LinkPolicyCheck(donor_metadata) if donor_metadata is not None else None

    async def confirm(user: User) -> None:
        if user.id != sdk_id:
            raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
        fresh = _fresh(context)
        rows = await asyncio.gather(*(_raw(id_, fresh) for id_ in dict.fromkeys((presence["primary_user_id"], user.id))))
        fields = merge_sign_in_method_policy(gate.owner.id, rows[0], rows[1] if len(rows) == 2 else {})
        if fields:
            owner = gate.owner if gate.policy else await _owner_for(user.id, fresh)
            updated = PolicyGate(owner, _parse_policy(owner.id, fields, authentication=True))
            for method in checked_methods:
                for tenant in method.tenant_ids:
                    _assert_method_allowed(method, tenant, updated)

    return LinkPolicyCheck(donor_metadata, confirm)


async def assert_sign_in_method_tenant_association_allowed(
    recipe_user_id: RecipeUserId, tenant_id: str, context: Optional[UserContext] = None,
) -> None:
    id_ = recipe_user_id.get_as_string()
    user = await core.get_user(id_, context)
    if user is None:
        return
    exact = next((method for method in user.login_methods if method.recipe_user_id.get_as_string() == id_), None)
    if exact and (not exact.third_party or not real_provider(exact.third_party.id)):
        return
    gate = await read_policy_gate(id_, context, user=user)
    if _retired_primary(gate, id_):
        raise DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED", gate.owner.id)
    strict = bool(gate.policy and not gate.policy.unknown)
    method = await _recipe_method(gate.owner, id_, context, strict=strict)
    if strict and method is None:
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
    if method:
        _assert_method_allowed(method, tenant_id, gate)
        await _assert_method_not_indexed(method, tenant_id, context)


def assert_no_policy_in_metadata(owner_id: str, metadata: JsonDict) -> None:
    if has_sign_in_method_restoration_block(metadata):
        _parse_policy(owner_id, metadata)
        raise DisconnectedSignInMethodError("DISCONNECT_RESTORATION_BLOCKED")


async def assert_no_disconnected_sign_in_methods(
    user_id: str, context: Optional[UserContext] = None, visited: Optional[set[str]] = None,
) -> None:
    visited = set() if visited is None else visited
    if user_id in visited:
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
    visited.add(user_id)
    mapping = await core.get_user_id_mapping(user_id, "EXTERNAL", context)
    owner_id = mapping.supertokens_user_id if isinstance(mapping, GetUserIdMappingOkResult) else user_id
    metadata = await _raw(owner_id, context)
    assert_no_policy_in_metadata(owner_id, metadata)
    if owner_id != user_id:
        assert_no_policy_in_metadata(owner_id, await _raw(user_id, context))
    for pinned_id in _pinned_owners(owner_id, metadata):
        if pinned_id != owner_id:
            await assert_no_disconnected_sign_in_methods_at_internal_owner(pinned_id, context)
    target = metadata.get("rownd_migration_canonical_target")
    if target is None:
        target = metadata.get("rownd_migration_target")
    if isinstance(target, str) and target and target not in (user_id, owner_id):
        await assert_no_disconnected_sign_in_methods(target, context, visited)


async def _fence_owner_transition(user_id: str, previous_owner: str, context: Optional[UserContext]) -> None:
    from .supertokens_repository import json_values_equal

    if user_id == previous_owner or _read_only_policy.get():
        return
    owner = await _owner_for(user_id, context)
    if not owner.user or owner.id != user_id:
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", user_id)
    key = _conflict_key(previous_owner)
    fence = {"version": 1, "userId": user_id, "previousOwnerId": previous_owner}
    await _persist_owner_policy(owner, key, fence, context)
    log_policy_event("rownd_disconnect_fence_written", "DISCONNECT_OWNER_CHANGED", "fence", user_id, level=logging.WARNING)
    for id_ in dict.fromkeys((owner.alias, owner.id)):
        if not json_values_equal((await _raw(id_, _fresh(context))).get(key), fence):
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", user_id)


async def assert_no_disconnected_sign_in_methods_at_internal_owner(
    owner_id: str, context: Optional[UserContext] = None, transition_target_user_id: Optional[str] = None,
    *, fresh: bool = False,
) -> None:
    context = _fresh(context) if fresh else context
    try:
        assert_no_policy_in_metadata(owner_id, await _raw(owner_id, context))
    except DisconnectedSignInMethodError:
        if transition_target_user_id:
            try:
                current = await _owner_for(owner_id, context)
            except DisconnectedSignInMethodError:
                current = None
            if current and current.user:
                await _fence_owner_transition(current.id, owner_id, context)
            if not current or not current.user or current.id != owner_id:
                target = await _owner_for(transition_target_user_id, context)
                if target.user and (not current or target.id != current.id):
                    await _fence_owner_transition(target.id, owner_id, context)
        raise


def _owner_index_ids(metadata: JsonDict) -> list[str]:
    return list(dict.fromkeys(
        _INDEX_PREFIX + hash_ for key in metadata
        if is_sign_in_method_operational_metadata_key(key) and _hash(
            hash_ := key.removeprefix(_COMPLETION_PREFIX).removeprefix(POLICY_PREFIX).removeprefix(_RECONNECT_PREFIX)
        )
    ))


async def _owned_index_keys(index: str, owner: str, context: Optional[UserContext]) -> list[str]:
    return [key for key, entry in _index_entries(await _raw(index, _fresh(context))).items()
            if entry and entry["ownerId"] == owner]


async def _remove_keys(id_: str, keys: list[str], context: Optional[UserContext]) -> None:
    if keys:
        await metadata_api.update_user_metadata(id_, dict.fromkeys(keys), context)


async def delete_user_and_sign_in_method_policy(
    user_id: str, remove_all_linked_accounts: bool, context: UserContext,
    delete_user: Callable[[str, bool, UserContext], Awaitable[_T]],
) -> _T:
    from supertokens_python import Supertokens

    if not remove_all_linked_accounts or not Supertokens.get_instance().is_recipe_initialized("usermetadata"):
        return await delete_user(user_id, remove_all_linked_accounts, context)
    check_context = _fresh(context)
    user = await core.get_user(user_id, check_context)
    sdk_id = user.id if user else user_id
    mapping = await _mapping(sdk_id, check_context)
    owner_id = mapping.supertokens_user_id if mapping else sdk_id
    ids = list(dict.fromkeys((owner_id, mapping.external_user_id if mapping else sdk_id)))
    before = await asyncio.gather(*(_raw(id_, check_context) for id_ in ids))
    result = await delete_user(user_id, remove_all_linked_accounts, context)
    try:
        verify = _fresh(context)
        remaining = await asyncio.gather(*(_raw(id_, verify) for id_ in ids))
        if any(is_sign_in_method_operational_metadata_key(key) for raw in (*before, *remaining) for key in raw):
            if not await _confirmed_absent(owner_id, verify):
                raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", owner_id)
            indexes = dict.fromkeys(index for raw in (*before, *remaining) for index in _owner_index_ids(raw))
            for index in indexes:
                await _remove_keys(index, await _owned_index_keys(index, owner_id, verify), verify)
            for id_, raw in zip(ids, remaining):
                if raw and (id_ == owner_id or await _confirmed_absent(id_, verify)):
                    await metadata_api.clear_user_metadata(id_, verify)
            log_policy_event("rownd_disconnect_policy_erased", "OK", "delete_user", owner_id)
    except Exception:
        log_policy_event("rownd_disconnect_policy_erasure_failed", "DISCONNECT_POLICY_INVALID", "delete_user", owner_id)
        raise
    return result


async def inspect_sign_in_method_policy(
    user_id: str, *, tenant_id: Optional[str] = None, index_id: Optional[str] = None,
) -> dict[str, Any]:
    if not _nonempty(user_id):
        raise TypeError("A user ID is required")
    if user_id.startswith(_INDEX_PREFIX) or (index_id is not None and (
        not index_id.startswith(_INDEX_PREFIX) or not _hash(index_id.removeprefix(_INDEX_PREFIX))
    )):
        raise TypeError("Use an owner ID and, optionally, a valid index ID")
    context: UserContext = {}
    internal, external, user = await asyncio.gather(
        core.get_user_id_mapping(user_id, "SUPERTOKENS", context),
        core.get_user_id_mapping(user_id, "EXTERNAL", context), core.get_user(user_id, context),
    )
    dual_mapping = isinstance(internal, GetUserIdMappingOkResult) and isinstance(external, GetUserIdMappingOkResult) and (
        internal.supertokens_user_id != external.supertokens_user_id or internal.external_user_id != external.external_user_id
    )
    sdk_id = user.id if user else user_id
    mapping = await core.get_user_id_mapping(sdk_id, "EXTERNAL", context)
    owner = Owner(mapping.supertokens_user_id, user, mapping) if isinstance(mapping, GetUserIdMappingOkResult) else Owner(sdk_id, user)
    primary = await _raw(owner.id, context)
    linked = await _protected_rows(owner, context)
    linked.update(dict.fromkeys((id_ for id_ in _pinned_owners(owner.id, primary) if id_ != owner.id), True))
    ids = dict.fromkeys((owner.id, user_id, sdk_id, *linked, *(
        result.supertokens_user_id for result in (internal, external) if isinstance(result, GetUserIdMappingOkResult)
    )))
    rows: list[dict[str, Any]] = []
    for id_ in ids:
        raw = primary if id_ == owner.id else await _raw(id_, context)
        parsed = _inspect_policy_row(owner.id if user and id_ == sdk_id else id_, raw)
        if tenant_id is not None:
            parsed["intents"] = [entry for entry in parsed["intents"] if entry["tenantId"] == tenant_id]
            parsed["completions"] = [entry for entry in parsed["completions"] if entry["tenantId"] == tenant_id]
        reconnects = _read_reconnect_records(owner.id if user and id_ == sdk_id else id_, raw)
        rows.append({"ownerId": id_, **parsed, "indexIds": _owner_index_ids(raw),
                     "reconnects": [entry for entry in reconnects if tenant_id is None or entry["tenantId"] == tenant_id],
                     **({"retiredAnchor": raw[_RETIRED_ANCHOR]} if _RETIRED_ANCHOR in raw else {}),
                     "reassociated": id_ in linked and _is_reassociated(id_, linked[id_], raw)})
    indexes = dict.fromkeys(index for row in rows if row["ownerId"] in (owner.id, sdk_id) for index in row["indexIds"])
    if index_id:
        indexes[index_id] = None
    return {
        "userId": user_id, "ownerId": owner.id, **({"sdkUserId": user.id} if user else {}),
        "ownerAbsent": not dual_mapping and not user and await _confirmed_absent(owner.id, context),
        "dualMapping": dual_mapping,
        "indexes": [{"indexId": index, "ownerEntryKeys": await _owned_index_keys(index, owner.id, context)} for index in indexes],
        "pinnedOwnerIds": [id_ for id_, pinned in linked.items() if pinned is True], "rows": rows,
    }


async def repair_sign_in_method_policy(
    user_id: str, *, remove: list[str], dry_run: bool, index_id: Optional[str] = None,
) -> dict[str, Any]:
    if type(dry_run) is not bool or not isinstance(remove, list) or any(
        item not in ("fences", "invalid", "deleted-owner") for item in remove
    ):
        raise TypeError("Specify dry_run and the policy record types to remove")
    state = await inspect_sign_in_method_policy(user_id, index_id=index_id)
    erase = "deleted-owner" in remove
    owner_id = state["ownerId"]
    if state["dualMapping"] or any(row["ownerId"] == user_id and row["reassociated"] for row in state["rows"]) or (
        erase and (not state["ownerAbsent"] or owner_id != user_id)
    ):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
    context: UserContext = {}
    removals: dict[str, list[str]] = {}
    for id_ in dict.fromkeys((owner_id, state.get("sdkUserId", owner_id))):
        raw = await _raw(id_, context)
        row = _inspect_policy_row(owner_id, raw)
        removals[id_] = list(raw) if erase else [
            *(entry["key"] for entry in row["fences"] if "fences" in remove),
            *(entry["key"] for entry in row["invalid"] if "invalid" in remove and entry["removable"]),
        ]
    keys = list(dict.fromkeys(key for removal in removals.values() for key in removal))
    index_ids = [entry["indexId"] for entry in state["indexes"] if entry["ownerEntryKeys"]] if erase else []
    if not dry_run:
        # Core has no compare-and-swap; repairs require writers to be paused.
        if erase:
            if not await _confirmed_absent(owner_id, _fresh(context)):
                raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
            for index in index_ids:
                await _remove_keys(index, await _owned_index_keys(index, owner_id, context), context)
            if keys:
                await metadata_api.clear_user_metadata(owner_id, context)
        else:
            for id_, removal in removals.items():
                await _remove_keys(id_, removal, context)
    log_policy_event("rownd_disconnect_policy_repair", "OK", "preview" if dry_run else "repair", owner_id,
                     count=len(keys) + len(index_ids))
    return {"ownerId": owner_id, "dryRun": dry_run, "keys": keys, **({"indexIds": index_ids} if erase else {})}


async def publish_sign_in_method_policy(user_id: str, *, dry_run: bool) -> dict[str, Any]:
    from .supertokens_repository import json_values_equal

    if type(dry_run) is not bool:
        raise TypeError("Specify dry_run")
    context: UserContext = {}
    owner = await _owner_for(user_id, context)
    if not owner.user or user_id not in (owner.id, owner.alias):
        raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED", owner.id)
    sdk_id = owner.user.id
    if sdk_id == owner.id:
        return {"userId": sdk_id, "keys": []}
    legacy, canonical = await asyncio.gather(_raw(owner.id, context), _raw(sdk_id, context))
    merged = merge_sign_in_method_policy(owner.id, legacy, canonical)
    patch = {key: value for key, value in merged.items() if key not in canonical}
    if patch:
        if any(value is None or isinstance(value, dict) and "providerUserId" in value for value in patch.values()):
            raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner.id)
        await _assert_graph(owner, legacy, await _protected_rows(owner, context, both=True), context)
        if not dry_run:
            await metadata_api.update_user_metadata(sdk_id, patch, context)
            verification = _fresh(context)
            current = await _owner_for(user_id, verification)
            if not current.user or current.id != owner.id or current.alias != owner.alias:
                raise DisconnectedSignInMethodError("DISCONNECT_OWNER_CHANGED")
            raw = await _raw(sdk_id, verification)
            if any(not json_values_equal(raw.get(key), value) for key, value in patch.items()):
                raise DisconnectedSignInMethodError("DISCONNECT_POLICY_INVALID", owner.id)
    return {"userId": sdk_id, "keys": list(patch)}
