from __future__ import annotations

import logging
import math
from copy import deepcopy
from dataclasses import replace
from typing import Literal, NoReturn, Optional, cast

from supertokens_python.types import User
from supertokens_python.types.base import UserContext
from typing_extensions import NotRequired, TypedDict

from . import rownd_compatibility as compatibility
from . import supertokens_repository as repository
from .admin_orphan import ORPHAN_KEY
from .admin_planning import OWNER_PLAN_KEY, AdministrativePolicyError, read_owner_plan
from .config import as_json_dict
from .constants import PRESENTATION_EMAIL_STATE_FIELDS, ROWND_APP_VARIANTS_KEY, ROWND_PROFILE_AUTHORITY_PREFIX
from .types import JsonDict, RowndPluginConfig
from .utils import clear_supertokens_core_call_cache

_logger = logging.getLogger(__name__)
_MAX_SAFE_INTEGER = 2 ** 53 - 1


class CanonicalRepublishResult(TypedDict):
    status: Literal["UNCHANGED", "PUBLISHED", "FAILED"]
    keys: NotRequired[list[str]]


class CanonicalRepublishSkipped(TypedDict):
    status: Literal["SKIPPED"]
    reason: str


class CanonicalRepublishRefusal(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(f"Canonical republish refused: {reason}")
        self.reason = reason


def _refuse(reason: str) -> NoReturn:
    raise CanonicalRepublishRefusal(reason)


def _assert_safe_json(value: object) -> None:
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int) and abs(value) <= _MAX_SAFE_INTEGER:
        return
    if isinstance(value, float) and math.isfinite(value):
        if (value != 0 or math.copysign(1, value) > 0) and (
            not value.is_integer() or abs(value) <= _MAX_SAFE_INTEGER
        ):
            return
    if isinstance(value, list):
        for item in value:
            _assert_safe_json(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _refuse("unsupported-json")
            if key in {"__proto__", "constructor", "prototype"}:
                _refuse("unsupported-json-key")
            _assert_safe_json(item)
        return
    _refuse("unsupported-json")


def _merge_app_variant_overlays(base: object, extra: object) -> Optional[JsonDict]:
    if not isinstance(base, dict) and not isinstance(extra, dict):
        return None
    base = base if isinstance(base, dict) else {}
    extra = extra if isinstance(extra, dict) else {}
    return {
        tenant: list(dict.fromkeys([
            *compatibility.get_string_list(base.get(tenant)),
            *compatibility.get_string_list(extra.get(tenant)),
        ]))
        for tenant in dict.fromkeys([*base, *extra])
    }


def _valid_authority_field(key: object, *, canonical: bool) -> bool:
    return (
        isinstance(key, str) and bool(key.strip())
        and not key.startswith(("rownd_migration_", "rownd_pending_"))
        and not compatibility.is_internal_metadata_field(key, canonical=canonical)
        and not compatibility.is_canonical_reserved_metadata_key(key)
        and not compatibility.is_identity_field(key)
    )


def _validate_record(metadata: JsonDict, primary_user_id: str, *, canonical: bool) -> None:
    try:
        _assert_safe_json(metadata)
    except RecursionError:
        _refuse("unsupported-json")
    for key, value in metadata.items():
        if not compatibility.is_canonical_reserved_metadata_key(key):
            continue
        if not canonical:
            _refuse("reserved-metadata-collision")
        if key == ROWND_APP_VARIANTS_KEY:
            if not isinstance(value, dict) or any(
                not isinstance(entry, list) or any(not isinstance(item, str) or not item.strip() for item in entry)
                for entry in value.values()
            ):
                _refuse("reserved-metadata-collision")
        elif value is not True or not _valid_authority_field(
            key[len(ROWND_PROFILE_AUTHORITY_PREFIX):], canonical=canonical,
        ):
            _refuse("invalid-authority")
    plan = metadata.get(OWNER_PLAN_KEY)
    if (
        isinstance(plan, dict) and "retiredAliases" in plan
        or "rownd_migration_superseded" in metadata
        or ORPHAN_KEY in metadata
    ):
        _refuse("retirement-dependent")
    if "rownd_profile_authoritative_fields" in metadata:
        fields = metadata["rownd_profile_authoritative_fields"]
        if not isinstance(fields, list) or any(
            not _valid_authority_field(key, canonical=canonical)
            for key in fields
        ) or len(set(fields)) != len(fields):
            _refuse("invalid-authority")
    if "original_rownd_user" in metadata:
        original = metadata["original_rownd_user"]
        if (
            not isinstance(original, dict)
            or not repository.get_original_rownd_user_id(metadata)
            or any(key in original and not isinstance(original[key], dict)
                   for key in ("meta", "verified_data", "attributes"))
            or any(key in original and not isinstance(original[key], str)
                   for key in ("auth_level", "state"))
        ):
            _refuse("invalid-original")
        if "groups" in original:
            groups = original["groups"]
            if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
                _refuse("invalid-original")
    if "rownd_pending_verification" in metadata and metadata["rownd_pending_verification"] != []:
        _refuse("pending-verification")
    if "rownd_email_metadata_version" in metadata and not repository.json_values_equal(
        metadata["rownd_email_metadata_version"], 1,
    ):
        _refuse("unsupported-email-version")
    for key in metadata:
        if not key.startswith("rownd_migration_") or key == "rownd_migration_complete":
            continue
        if key == OWNER_PLAN_KEY:
            try:
                checkpoint = read_owner_plan(metadata)
            except AdministrativePolicyError:
                _refuse("unsupported-checkpoint")
            if (
                not checkpoint or checkpoint["status"] != "COMPLETE"
                or checkpoint["cursor"] != len(checkpoint["operations"])
                or checkpoint["target"] != primary_user_id
            ):
                _refuse("unsupported-checkpoint")
        elif key in ("rownd_migration_target", "rownd_migration_canonical_target"):
            if metadata[key] != primary_user_id:
                _refuse("conflicting-target")
        else:
            _refuse("unsupported-checkpoint")
    if "rownd_migration_complete" in metadata and metadata["rownd_migration_complete"] is not True:
        _refuse("migration-incomplete")


def _validate_owner(
    inspection: repository.LinkedMetadataInspection, destination: JsonDict, *, canonical: bool,
) -> None:
    user = inspection["user"]
    if user is None:
        _refuse("owner-not-found")
    mapping = inspection["mapping"]
    primary = inspection["primary_user_id"]
    if mapping and (mapping.external_user_id != user.id or mapping.supertokens_user_id != primary):
        _refuse("invalid-primary-mapping")
    if not mapping and user.id != primary:
        _refuse("missing-primary-mapping")
    records = [(primary, inspection["primary_metadata"]), *inspection["linked_metadata"]]
    if not any(user_id == user.id for user_id, _ in records):
        records.append((user.id, destination))
    if len(dict(records)) != len(records):
        _refuse("invalid-source-set")
    source_id = inspection["rownd_metadata_source_user_id"]
    source_metadata = inspection["rownd_metadata_source_metadata"]
    if source_id is not None and not any(
        user_id == source_id
        and (metadata is source_metadata or repository.json_values_equal(metadata, source_metadata))
        for user_id, metadata in records
    ):
        _refuse("invalid-provenance")

    combined = inspection["combined_metadata"]
    for _, metadata in records:
        _validate_record(metadata, primary, canonical=canonical)
    _validate_record(combined, primary, canonical=canonical)

    def owns_email_method(pointer: object, tenant: Optional[str] = None) -> bool:
        return isinstance(pointer, str) and bool(pointer) and any(
            method.recipe_user_id.get_as_string() == pointer and method.email
            and (tenant is None or tenant in method.tenant_ids)
            for method in user.login_methods
        )

    for _, metadata in records:
        if "rownd_email_recipe_user_ids" in metadata:
            pointers = metadata["rownd_email_recipe_user_ids"]
            if not isinstance(pointers, dict) or any(
                not owns_email_method(pointer, tenant) for tenant, pointer in pointers.items()
            ):
                _refuse("invalid-email-pointers")
        if "rownd_email_recipe_user_id" in metadata and not owns_email_method(metadata["rownd_email_recipe_user_id"]):
            _refuse("invalid-email-pointers")

    selected_id = mapping.external_user_id if mapping else repository.get_original_rownd_user_id(combined)
    selected = [
        compatibility.get_canonical_presentation_metadata(metadata)["original_rownd_user"]
        for _, metadata in records
        if selected_id is not None and repository.get_original_rownd_user_id(metadata) == selected_id
    ]
    if any(not repository.json_values_equal(original, selected[0]) for original in selected[1:]):
        _refuse("ambiguous-original")

    combined_authority = set(compatibility.get_authoritative_profile_fields(combined, canonical=canonical))
    for _, metadata in records:
        for key in compatibility.get_authoritative_profile_fields(metadata, canonical=canonical):
            if (
                key not in combined_authority or (key in metadata) != (key in combined)
                or not repository.json_values_equal(metadata.get(key), combined.get(key))
            ):
                _refuse("conflicting-authority")
    for tenant in user.tenant_ids:
        resolution = compatibility.resolve_canonical_email_for_tenant(user, combined, tenant)
        if resolution["status"] in {"AMBIGUOUS", "INVALID_CANONICAL"}:
            _refuse("ambiguous-email")


def plan_canonical_republish(
    inspection: repository.LinkedMetadataInspection, destination: JsonDict,
    config: Optional[RowndPluginConfig] = None,
) -> JsonDict:
    from .disconnected_sign_in_identities import merge_sign_in_method_policy, sign_in_method_policy_fields
    from .errors import DisconnectedSignInMethodError

    canonical = config is not None and config.metadata_mode == "canonical"
    _validate_owner(inspection, destination, canonical=canonical)
    user = cast(User, inspection["user"])
    presentation = compatibility.get_canonical_presentation_metadata(inspection["combined_metadata"])
    if canonical:
        merged_variants = _merge_app_variant_overlays(
            inspection["primary_metadata"].get(ROWND_APP_VARIANTS_KEY), destination.get(ROWND_APP_VARIANTS_KEY),
        )
        if merged_variants is not None:
            presentation[ROWND_APP_VARIANTS_KEY] = merged_variants
    existing = compatibility.get_canonical_presentation_metadata(destination)
    patch: JsonDict = {}
    for id_, raw in inspection["linked_metadata"]:
        if id_ != user.id and any(
            isinstance(value, dict) and isinstance(value.get("userId"), str)
            and value["userId"] != inspection["primary_user_id"]
            for value in sign_in_method_policy_fields(raw).values()
        ):
            _refuse("linked-sign-in-method-policy")
    try:
        policy = merge_sign_in_method_policy(inspection["primary_user_id"], inspection["primary_metadata"], destination)
    except DisconnectedSignInMethodError:
        _refuse("conflicting-sign-in-method-policy")
    for key, value in policy.items():
        if value is None or isinstance(value, dict) and "providerUserId" in value:
            _refuse("unrepresentable-sign-in-method-policy")
        patch[key] = value
    for key, value in presentation.items():
        if value is None:
            # Core deletes a top-level key written as null; it cannot create a literal null.
            if key not in destination or destination[key] is not None:
                _refuse("unrepresentable-top-level-null")
        else:
            patch[key] = value
    for key in existing.keys() - presentation.keys():
        patch[key] = None

    original = destination.get("original_rownd_user")
    if isinstance(original, dict):
        projected = cast(JsonDict, existing["original_rownd_user"])
        desired = presentation.get("original_rownd_user")
        if desired is not None and repository.json_values_equal(projected, desired):
            patch.pop("original_rownd_user", None)
        elif original.keys() - projected.keys():
            source = inspection["rownd_metadata_source_metadata"].get("original_rownd_user")
            if (
                not isinstance(desired, dict)
                or inspection["rownd_metadata_source_user_id"] != user.id
                or not repository.json_values_equal(source, original)
                or repository.get_original_rownd_user_id(presentation) != repository.get_original_rownd_user_id(destination)
            ):
                _refuse("existing-original-operational-conflict")
            patch["original_rownd_user"] = {**original, **desired}

    for key, value in list(patch.items()):
        if not canonical and compatibility.is_canonical_reserved_metadata_key(key):
            _refuse("reserved-metadata-collision")
        unchanged = key not in destination if value is None else repository.json_values_equal(destination.get(key), value)
        if unchanged:
            del patch[key]
    return deepcopy(patch)


def project_presentation(
    user: User, metadata: JsonDict, config: RowndPluginConfig,
    mode: Literal["compatibility", "canonical"],
) -> dict:
    scoped = replace(config, metadata_mode=mode)
    return {
        "profiles": {
            tenant: compatibility.project_rownd_compat_user(user.id, user, metadata, scoped, tenant, None)
            for tenant in user.tenant_ids
        },
        "configured_claims": compatibility.build_configured_session_claims(scoped, metadata),
        "session_claims": compatibility.build_rownd_session_claim_payload(scoped, user.id, user, metadata, {}, None),
        "oauth_claims": {
            tenant: compatibility.build_standard_oauth_claims(
                user, ["email", "phone", "profile"], metadata, tenant, canonical=mode == "canonical",
            )
            for tenant in user.tenant_ids
        },
        "emails": {
            tenant: compatibility.resolve_canonical_email_for_tenant(user, metadata, tenant)
            for tenant in user.tenant_ids
        },
    }


async def republish_canonical_presentation(
    user_id: str, user_context: UserContext, config: RowndPluginConfig,
) -> CanonicalRepublishResult | CanonicalRepublishSkipped:
    clear_supertokens_core_call_cache(user_context)
    canonical = config.metadata_mode == "canonical"
    scoped = config if canonical else replace(config, metadata_mode="compatibility")
    try:
        user = await repository.get_user(user_id, user_context)
        if user is None:
            _refuse("owner-not-found")
        inspection = await repository.inspect_linked_user_metadata(user.id, user_context, user, config=scoped)
        destination = inspection["sdk_metadata"]
        if destination is None:
            destination = await repository.get_raw_user_metadata(user.id, user_context)
        patch = plan_canonical_republish(inspection, destination, config)
        expected = {key: value for key, value in destination.items() if key not in patch}
        expected.update({key: value for key, value in patch.items() if value is not None})

        # Replay the same compatibility graph with only the SDK-visible record replaced.
        primary_id = inspection["primary_user_id"]
        mapping = inspection["mapping"]
        replay = repository.assemble_linked_metadata(
            user, mapping, primary_id,
            expected if primary_id == user.id else inspection["primary_metadata"],
            [(key, expected if key == user.id else values) for key, values in inspection["linked_metadata"]],
            expected if mapping else None, config=scoped,
        )
        _validate_owner(replay, expected, canonical=canonical)
        combined = inspection["combined_metadata"]
        if canonical:
            variants = _merge_app_variant_overlays(
                inspection["primary_metadata"].get(ROWND_APP_VARIANTS_KEY), destination.get(ROWND_APP_VARIANTS_KEY),
            )
            if variants is not None:
                combined = {**combined, ROWND_APP_VARIANTS_KEY: variants}
            current = project_presentation(user, combined, config, "canonical")
        else:
            current = project_presentation(user, combined, config, "compatibility")
            if not repository.json_values_equal(
                project_presentation(user, replay["combined_metadata"], config, "compatibility"), current,
            ):
                _refuse("compatibility-drift")
        if not repository.json_values_equal(project_presentation(user, expected, config, "canonical"), current):
            _refuse("projection-mismatch")
        if not patch:
            return {"status": "UNCHANGED"}
        written = await repository.usermetadata_asyncio.update_user_metadata(user.id, patch, user_context)
        if config.metadata_mode == "dual-write" and primary_id != user.id:
            await _mirror_newer_primary(user.id, inspection, patch, written.metadata, user_context)
        return {"status": "PUBLISHED", "keys": sorted(patch)}
    except CanonicalRepublishRefusal as error:
        return {"status": "SKIPPED", "reason": error.reason}


async def _mirror_newer_primary(
    sdk_user_id: str, inspection: repository.LinkedMetadataInspection, patch: JsonDict,
    sdk_metadata: JsonDict, user_context: UserContext,
) -> None:
    """Repair a mirror the republish overwrote because the primary changed after it was read.

    Not a second republish: the overwritten mirror looks like conflicting authority,
    which republish refuses.
    """
    primary_id = inspection["primary_user_id"]
    primary = await repository.reread_user_metadata(primary_id, user_context)
    if repository.json_values_equal(primary, inspection["primary_metadata"]):
        return
    await repository.mirror_compatibility_presentation_write(
        sdk_user_id, primary_id, primary, primary_id, user_context,
        profile_fields=patch,
        # While the primary has no email state, the view takes selectors from the SDK record itself.
        updates_email_state=any(primary.get(key) is not None for key in PRESENTATION_EMAIL_STATE_FIELDS)
        and any(key in patch for key in PRESENTATION_EMAIL_STATE_FIELDS),
        original_rownd_user=primary.get("original_rownd_user") if "original_rownd_user" in patch else None,
        sdk_metadata=sdk_metadata,
    )


async def merge_donor_metadata_into_canonical_owner(
    primary_user_id: str, donor_metadata: JsonDict, user_context: UserContext,
) -> CanonicalRepublishResult:
    entries = {
        key: value for key, value in donor_metadata.items()
        if (
            isinstance(value, dict) if key in {ROWND_APP_VARIANTS_KEY, "original_rownd_user"} else
            value is True if compatibility.is_app_variant_key(key) else
            not compatibility.is_internal_metadata_field(key, canonical=True)
        )
    }
    if not entries:
        return {"status": "UNCHANGED"}
    primary = await repository.get_raw_user_metadata(primary_user_id, user_context)
    authority = set(compatibility.get_authoritative_profile_fields(primary, canonical=True))
    patch: JsonDict = {}
    # The donor's overlay goes first, so its scopes absorb the donor's recorded keys.
    for key, value in sorted(entries.items(), key=lambda entry: entry[0] != ROWND_APP_VARIANTS_KEY):
        current = primary.get(key)
        if key == ROWND_APP_VARIANTS_KEY:
            merged = _merge_app_variant_overlays(patch.get(key, current), value)
            if merged is not None and not repository.json_values_equal(merged, current):
                patch[key] = merged
            continue
        if key in authority:
            continue
        recorded = compatibility.parse_app_variant_key(key)
        overlay = as_json_dict(patch.get(ROWND_APP_VARIANTS_KEY, primary.get(ROWND_APP_VARIANTS_KEY)))
        if recorded is not None and recorded[0] in overlay:
            # The owner's overlay replaces recorded keys for its scope, so the donor's joins the overlay.
            variants = compatibility.get_string_list(overlay[recorded[0]])
            if recorded[1] not in variants:
                patch[ROWND_APP_VARIANTS_KEY] = {**overlay, recorded[0]: [*variants, recorded[1]]}
            # Tenants without a list of their own still read the account-wide keys.
            if primary.get(key) is not True:
                patch[key] = True
            continue
        if key == "original_rownd_user":
            value = compatibility.canonical_original_rownd_user(cast(JsonDict, value))
            if isinstance(current, dict) and repository.get_original_rownd_user_id(primary) == primary_user_id:
                if repository.get_original_rownd_user_id({key: value}) != primary_user_id:
                    continue
        if key not in primary and value is not None:
            patch[key] = value
        elif isinstance(current, dict) and isinstance(value, dict):
            merged = repository.merge_missing_values(current, value)
            if not repository.json_values_equal(merged, current):
                patch[key] = merged
    if not patch:
        return {"status": "UNCHANGED"}
    await repository.usermetadata_asyncio.update_user_metadata(primary_user_id, patch, user_context)
    return {"status": "PUBLISHED", "keys": sorted(patch)}


async def republish_after_migration(
    user_id: str, user_context: UserContext, config: RowndPluginConfig,
) -> CanonicalRepublishResult | CanonicalRepublishSkipped | None:
    if config.metadata_mode == "canonical":
        try:
            result = await republish_canonical_presentation(user_id, user_context, config)
        except Exception as error:
            _logger.warning("RowndMigrationPlugin: canonical_republish_failed (%s)", type(error).__name__)
            raise
        if result["status"] == "SKIPPED":
            _logger.warning("RowndMigrationPlugin: canonical_republish_skipped:%s", result["reason"])
            raise CanonicalRepublishRefusal(result["reason"])
        return result
    if config.metadata_mode != "dual-write":
        return None
    try:
        result = await republish_canonical_presentation(user_id, user_context, config)
    except Exception as error:
        # Error messages can contain Core identifiers.
        _logger.warning(
            "RowndMigrationPlugin: dual-write canonical republish failed (%s); "
            "owner is left for the final canonical check.", type(error).__name__,
        )
        return {"status": "FAILED"}
    if result["status"] == "SKIPPED":
        _logger.warning(
            "RowndMigrationPlugin: dual-write canonical republish skipped (%s); "
            "owner is left for the final canonical check.", result.get("reason"),
        )
    return result
