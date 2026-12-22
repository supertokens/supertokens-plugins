from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from contextlib import nullcontext, suppress
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Literal,
    NamedTuple,
    NoReturn,
    Optional,
    Tuple,
    TypedDict,
    Union,
    cast,
)

import httpx
from supertokens_python import SupertokensConfig
from supertokens_python.asyncio import (
    create_user_id_mapping,
    delete_user,
    get_user,
    get_user_id_mapping,
    list_users_by_account_info,
)
from supertokens_python.framework.request import BaseRequest
from supertokens_python.framework.response import BaseResponse
from supertokens_python.recipe.accountlinking import asyncio as accountlinking_asyncio
from supertokens_python.recipe.accountlinking.interfaces import (
    CreatePrimaryUserOkResult,
    CreatePrimaryUserRecipeUserIdAlreadyLinkedError,
    LinkAccountsOkResult,
    LinkAccountsRecipeUserIdAlreadyLinkedError,
)
from supertokens_python.recipe.emailverification import (
    asyncio as emailverification_asyncio,
)
from supertokens_python.recipe.multitenancy import asyncio as multitenancy_asyncio
from supertokens_python.recipe.passwordless import asyncio as passwordless_asyncio
from supertokens_python.recipe.passwordless.interfaces import RevokeAllCodesOkResult
from supertokens_python.recipe.session import SessionContainer
from supertokens_python.recipe.session import asyncio as session_asyncio
from supertokens_python.recipe.session.interfaces import SessionInformationResult
from supertokens_python.recipe.thirdparty import asyncio as thirdparty_asyncio
from supertokens_python.recipe.thirdparty.interfaces import (
    ManuallyCreateOrUpdateUserOkResult,
)
from supertokens_python.recipe.thirdparty.types import ThirdPartyInfo
from supertokens_python.recipe.usermetadata import asyncio as usermetadata_asyncio
from supertokens_python.types import LoginMethod, RecipeUserId, User
from supertokens_python.types.base import AccountInfoInput, UserContext
from supertokens_python.interfaces import (
    CreateUserIdMappingOkResult,
    GetUserIdMappingOkResult,
    UserIdMappingAlreadyExistsError,
)

from .constants import (
    GUEST_AUTH_METHOD_ID,
    INSTANT_AUTH_METHOD_ID,
    INTERNAL_METADATA_FIELDS,
    PRESENTATION_EMAIL_STATE_FIELDS,
    PUBLIC_TENANT_ID,
    RESERVED_OAUTH_CLAIMS,
    ROWND_APP_VARIANTS_KEY,
    ROWND_PROFILE_AUTHORITY_PREFIX,
)
from .config import (
    as_json_dict,
    as_json_list,
    assert_app_variant_is_configured,
    get_active_rownd_config,
    get_metadata_mode,
)
from .errors import (
    DisconnectedSignInMethodError,
    EMAIL_CHANGE_CLEANUP_INCOMPLETE_MESSAGE,
    EMAIL_CHANGE_COMPLETION_FAILED_MESSAGE,
    MigrationError,
    MigrationErrorReason,
    RowndEmailChangeError,
    RowndEmailChangeSessionsRevokedError,
    RowndPluginError,
)
from .disconnected_sign_in_identities import (
    PolicyPresence, assert_no_disconnected_sign_in_methods, assert_no_disconnected_sign_in_methods_at_internal_owner,
    assert_no_policy_in_metadata, assert_sign_in_identity_not_indexed, is_sign_in_method_operational_metadata_key,
)
from .logger import log_debug, log_warning
from .profile_read import ProfileReadOperation
from .identity import core_phone_number
from .provider_migration import checkpoint_introduction, confirm_introduction, repair_provider_lifecycle
from .migration_authority import (
    assert_source_authority,
    assert_source_not_superseded,
    has_authenticated_source,
)
from .session_authentication import (
    assert_email_change_session_claims,
    proven_session_authentication,
    verified_email_change_destination,
)
from . import rownd_compatibility
from .migration import (
    CanonicalEmailPointerState,
    CanonicalEmailPointerStatus,
    ExpectedIdentity,
    IdentityOwner,
    IdentityReservationOwner,
    MappingLookup,
    MappingState,
    MigrationDisposition,
    MigrationDispositionStatus,
    MigrationMutation,
    MigrationMetadataState,
    MigrationMutationType,
    MigrationSnapshot,
    MigrationUserState,
    PinnedMigrationTarget,
    RawIdInspection,
    RawIdStatus,
    RowndIdentitySnapshot,
    ValidatedMigrationMetadata,
    classify_migration_snapshot,
    has_rownd_provenance,
    immutable_mapping,
    validate_migration_metadata,
)
from .types import (
    EmailCredentialAuthorization,
    EmailCredentialReason,
    EmailCredentialState,
    JsonDict,
    ParsedCommittingEmailVerification,
    ParsedPendingEmailVerification,
    RowndPluginConfig,
    RowndTelemetryClient,
)
from .utils import (
    clear_supertokens_core_call_cache,
    create_derived_user_context,
    create_pending_email_verification_user_context,
    create_uncached_user_context,
    optional_string,
)


_LINKED_OPERATIONAL_METADATA_FIELDS = INTERNAL_METADATA_FIELDS - {"original_rownd_user"}


class _BulkImportError(RuntimeError):
    status: int
    duplicate_identity: bool

    def __init__(self, status: int, response_text: str):
        self.status = status
        # Retain only the verified recovery predicate, never Core's identity-bearing body.
        self.duplicate_identity = False
        if status == 400:
            try:
                body = json.loads(response_text)
            except (TypeError, ValueError, RecursionError):
                body = None
            errors = body.get("errors") if isinstance(body, dict) else None
            self.duplicate_identity = (
                isinstance(errors, list)
                and bool(errors)
                and all(isinstance(entry, str) and entry.startswith("E006:") for entry in errors)
            )
        super().__init__("Bulk import failed with status %s" % status)


@dataclass(frozen=True, eq=False)
class FreshMigrationSource:
    rownd_user: JsonDict
    snapshot: RowndIdentitySnapshot


class _MigrationSourceChanged(RuntimeError):
    source: FreshMigrationSource

    def __init__(self, source: FreshMigrationSource):
        self.source = source
        super().__init__("Rownd migration source changed before account linking")


def _is_non_auth_mapping_rejection(error: Exception) -> bool:
    # SDK 0.31.3 wraps Core 12.0.10's plain-text HTTP 400 in a generic Exception.
    # Keep this compatibility contract closed until additional formats/recipes are verified.
    return (
        type(error) is Exception
        and len(error.args) == 1
        and isinstance(error.args[0], str)
        and re.fullmatch(
            r"SuperTokens core threw an error for a POST request to path: "
            r"'/recipe/userid/map' with status code: 400 and message: "
            r"UserId is already in use in (?:Session|UserMetadata) recipe\n?",
            error.args[0],
        ) is not None
    )


_SESSION_RESPONSE_HEADERS = (
    "set-cookie",
    "front-token",
    "anti-csrf",
    "st-access-token",
    "st-refresh-token",
)
_SESSION_RESPONSE_COOKIES = (
    ("sAccessToken", "/"),
    ("sRefreshToken", "/auth/session/refresh"),
)


def scrub_migration_session_response(
    response: BaseResponse, request: Optional[BaseRequest] = None
) -> None:
    if request is not None:
        with suppress(Exception):
            request.set_session_as_none()
    for header in _SESSION_RESPONSE_HEADERS:
        with suppress(Exception):
            response.remove_header(header)
    for name, path in _SESSION_RESPONSE_COOKIES:
        with suppress(Exception):
            response.set_cookie(name, "", 0, path=path, httponly=True, samesite="lax")


def _mapping_lookup(result: object) -> Optional[MappingLookup]:
    if not isinstance(result, GetUserIdMappingOkResult):
        return None
    return MappingLookup(result.external_user_id, result.supertokens_user_id)


def _migration_method_matches_identity(method: LoginMethod, identity: ExpectedIdentity) -> bool:
    if method.recipe_id != identity.recipe_id:
        return False
    if identity.recipe_id == "thirdparty":
        provider_id, provider_user_id = rownd_compatibility.get_third_party_info(method)
        return provider_id == identity.provider_id and provider_user_id == identity.provider_user_id
    if identity.identifier_type == "email":
        return method.has_same_email_as(identity.identifier)
    return bool(method.phone_number and identity.identifier and
                core_phone_number(method.phone_number) == core_phone_number(identity.identifier))


def _migration_method_reserves_identity(method: LoginMethod, identity: ExpectedIdentity) -> bool:
    if identity.recipe_id != "passwordless" or method.recipe_id not in {
        "thirdparty",
        "emailpassword",
    }:
        return False
    if identity.identifier_type == "email":
        return method.has_same_email_as(identity.identifier)
    return bool(method.phone_number and identity.identifier and
                core_phone_number(method.phone_number) == core_phone_number(identity.identifier))


async def _get_migration_identity_users(
    identity: ExpectedIdentity, tenant_id: str, user_context: UserContext
) -> List[User]:
    if identity.recipe_id == "thirdparty":
        account_info = AccountInfoInput(
            third_party=ThirdPartyInfo(
                cast(str, identity.provider_user_id), cast(str, identity.provider_id)
            )
        )
    elif identity.identifier_type == "email":
        account_info = AccountInfoInput(email=identity.identifier)
    else:
        phones = {cast(str, identity.identifier), core_phone_number(cast(str, identity.identifier))}
        users = await asyncio.gather(*(
            list_users_by_account_info(tenant_id, AccountInfoInput(phone_number=phone), False, user_context)
            for phone in sorted(phones)
        ))
        return list({user.id: user for result in users for user in result}.values())
    return await list_users_by_account_info(tenant_id, account_info, False, user_context)


async def read_fresh_migration_snapshot(
    source: RowndIdentitySnapshot,
    user_context: UserContext,
    pinned_target: Optional[PinnedMigrationTarget] = None,
) -> MigrationSnapshot:
    inspection_context = create_derived_user_context(user_context, {})
    clear_supertokens_core_call_cache(inspection_context)
    external_result, source_internal_result = await asyncio.gather(
        get_user_id_mapping(source.rownd_user_id, "EXTERNAL", inspection_context),
        get_user_id_mapping(source.rownd_user_id, "SUPERTOKENS", inspection_context),
    )
    external_lookup = _mapping_lookup(external_result)
    source_internal_lookup = _mapping_lookup(source_internal_result)
    raw_user = (
        None
        if external_lookup is not None or source_internal_lookup is not None
        else await get_user(source.rownd_user_id, inspection_context)
    )
    from .migration_discovery import completed_identity_user

    completed_user = None
    if (external_lookup is not None and source_internal_lookup is None
        and external_lookup.external_user_id == source.rownd_user_id
        and (pinned_target is None or pinned_target.user_id == external_lookup.supertokens_user_id)):
        completed_user = await completed_identity_user(source, external_lookup.supertokens_user_id, inspection_context)
    identity_users = ([[completed_user] for _ in source.expected_identities] if completed_user else await asyncio.gather(
        *(
            _get_migration_identity_users(identity, source.tenant_id, inspection_context)
            for identity in source.expected_identities
        )
    ))
    owner_entries = [
        (identity, user, method)
        for identity, users in zip(source.expected_identities, identity_users)
        for user in users
        for method in user.login_methods
        if _migration_method_matches_identity(method, identity)
    ]
    reservation_entries = [
        (identity, user, method)
        for identity, users in zip(source.expected_identities, identity_users)
        for user in users
        for method in user.login_methods
        if source.tenant_id in method.tenant_ids
        and _migration_method_reserves_identity(method, identity)
    ]

    async def resolved_owner(
        entry: Tuple[ExpectedIdentity, User, LoginMethod],
    ) -> IdentityOwner:
        identity, user, method = entry
        internal_user_id = await resolve_supertokens_user_id(user.id, inspection_context)
        resolved_user = (
            user
            if internal_user_id == user.id
            else await get_user(internal_user_id, inspection_context)
        )
        recipe_user_id = method.recipe_user_id.get_as_string()
        resolved_method = next(
            (
                candidate
                for candidate in (resolved_user.login_methods if resolved_user else [])
                if candidate.recipe_user_id.get_as_string() == recipe_user_id
                and _migration_method_matches_identity(candidate, identity)
            ),
            None,
        )
        if resolved_user is None or resolved_method is None:
            raise MigrationError(MigrationErrorReason.MIGRATION_STATE_INVALID, "state_inspect")
        identifier = (
            "%s:%s" % (identity.provider_id, identity.provider_user_id)
            if identity.recipe_id == "thirdparty"
            else cast(str, identity.identifier)
        )
        return IdentityOwner(
            identity.key,
            recipe_user_id,
            internal_user_id,
            identity.recipe_id,
            identifier,
            resolved_method.verified,
            tuple(sorted(resolved_method.tenant_ids)),
            resolved_user.is_primary_user,
            await resolve_supertokens_user_id(recipe_user_id, inspection_context),
            resolved_method.time_joined,
        )

    async def resolved_reservation(
        entry: Tuple[ExpectedIdentity, User, LoginMethod],
    ) -> IdentityReservationOwner:
        identity, user, method = entry
        internal_user_id = await resolve_supertokens_user_id(user.id, inspection_context)
        resolved_user = (
            user
            if internal_user_id == user.id
            else await get_user(internal_user_id, inspection_context)
        )
        recipe_user_id = method.recipe_user_id.get_as_string()
        resolved_method = next(
            (
                candidate
                for candidate in (resolved_user.login_methods if resolved_user else [])
                if candidate.recipe_user_id.get_as_string() == recipe_user_id
                and _migration_method_reserves_identity(candidate, identity)
            ),
            None,
        )
        if resolved_user is None or resolved_method is None:
            raise MigrationError(MigrationErrorReason.MIGRATION_STATE_INVALID, "state_inspect")
        return IdentityReservationOwner(
            identity.key,
            recipe_user_id,
            internal_user_id,
            resolved_method.recipe_id,
            resolved_user.is_primary_user,
        )

    scoped_owners = await asyncio.gather(*(resolved_owner(entry) for entry in owner_entries))
    scoped_reservations = await asyncio.gather(
        *(resolved_reservation(entry) for entry in reservation_entries)
    )
    candidate_ids = {
        *([external_lookup.supertokens_user_id] if external_lookup else []),
        *([raw_user.id] if raw_user else []),
        *([pinned_target.user_id] if pinned_target else []),
        *(owner.primary_user_id for owner in scoped_owners),
        *(owner.primary_user_id for owner in scoped_reservations),
    }

    async def inspect_candidate(user_id: str):
        user = (
            raw_user
            if raw_user and raw_user.id == user_id
            else await get_user(user_id, inspection_context)
        )
        mapping_result = (
            source_internal_result
            if user_id == source.rownd_user_id
            else await get_user_id_mapping(user_id, "SUPERTOKENS", inspection_context)
        )
        metadata_inspection = (
            await inspect_linked_user_metadata(user_id, inspection_context, user) if user else None
        )
        literal_metadata = await get_raw_user_metadata(user_id, inspection_context) if user else {}
        assert_no_policy_in_metadata(user_id, literal_metadata)
        if metadata_inspection is not None and user is not None:
            for id_, row in metadata_inspection["linked_metadata"]:
                assert_no_policy_in_metadata(metadata_inspection["primary_user_id"] if id_ == user.id else id_, row)
            assert_no_policy_in_metadata(metadata_inspection["primary_user_id"], metadata_inspection["sdk_metadata"] or {})
        metadata_source_user_id = cast(
            str,
            metadata_inspection.get("rownd_metadata_source_user_id")
            if metadata_inspection
            else user_id,
        ) or user_id
        target_metadata = validate_migration_metadata(
            literal_metadata,
            source.tenant_id,
        )
        source_metadata = (
            target_metadata
            if metadata_source_user_id == user_id
            else validate_migration_metadata(
                await get_raw_user_metadata(metadata_source_user_id, inspection_context),
                source.tenant_id,
            )
        )
        metadata_state = MigrationMetadataState(
            target_metadata.valid and source_metadata.valid,
            (
                ValidatedMigrationMetadata(
                    legacy_complete=target_metadata.value.legacy_complete,
                    canonical_email_recipe_user_id=(
                        target_metadata.value.canonical_email_recipe_user_id
                    ),
                    original_rownd_user_id=source_metadata.value.original_rownd_user_id,
                    source_identities=source_metadata.value.source_identities,
                )
                if target_metadata.value is not None and source_metadata.value is not None
                else None
            ),
        )
        return (
            user_id,
            user,
            _mapping_lookup(mapping_result),
            metadata_state,
            metadata_source_user_id,
            "original_rownd_user" in (metadata_inspection["sdk_metadata"] or {}) if metadata_inspection else False,
        )

    candidates = await asyncio.gather(
        *(inspect_candidate(user_id) for user_id in sorted(candidate_ids))
    )
    candidate_owner_entries = [
        (identity, user, method)
        for _, user, _, _, _, _ in candidates
        if user is not None
        for identity in source.expected_identities
        for method in user.login_methods
        if _migration_method_matches_identity(method, identity)
    ]
    candidate_reservation_entries = [
        (identity, user, method)
        for _, user, _, _, _, _ in candidates
        if user is not None
        for identity in source.expected_identities
        for method in user.login_methods
        if _migration_method_reserves_identity(method, identity)
    ]
    candidate_owners = await asyncio.gather(
        *(resolved_owner(entry) for entry in candidate_owner_entries)
    )
    candidate_reservations = await asyncio.gather(
        *(resolved_reservation(entry) for entry in candidate_reservation_entries)
    )
    owners_by_method: Dict[Tuple[str, str], IdentityOwner] = {}
    for owner in (*scoped_owners, *candidate_owners):
        key = (owner.identity_key, owner.recipe_user_id)
        if key in owners_by_method and owners_by_method[key] != owner:
            raise MigrationError(MigrationErrorReason.MIGRATION_STATE_INVALID, "state_inspect")
        owners_by_method[key] = owner
    reservations_by_method: Dict[Tuple[str, str], IdentityReservationOwner] = {}
    for owner in (*scoped_reservations, *candidate_reservations):
        key = (owner.identity_key, owner.recipe_user_id)
        if key in reservations_by_method and reservations_by_method[key] != owner:
            raise MigrationError(MigrationErrorReason.MIGRATION_STATE_INVALID, "state_inspect")
        reservations_by_method[key] = owner
    owners = tuple(owners_by_method.values())
    reservations = tuple(reservations_by_method.values())
    internal_lookups = {user_id: mapping for user_id, _, mapping, _, _, _ in candidates}
    users = {
        user_id: MigrationUserState(user is not None, user.is_primary_user if user else False)
        for user_id, user, _, _, _, _ in candidates
    }
    metadata: Dict[str, MigrationMetadataState] = {
        user_id: state for user_id, _, _, state, _, _ in candidates
    }
    metadata_source_user_ids = {
        user_id: metadata_source_user_id
        for user_id, _, _, _, metadata_source_user_id, _ in candidates
    }
    raw_metadata = metadata.get(raw_user.id) if raw_user else None
    raw_same_graph = bool(
        raw_user
        and (
            any(
                owner.primary_user_id == raw_user.id
                and any(
                    identity.key == owner.identity_key
                    and (identity.verified or has_rownd_provenance(raw_metadata, source.rownd_user_id))
                    for identity in source.expected_identities
                )
                for owner in owners
            )
            or (
                has_rownd_provenance(raw_metadata, source.rownd_user_id)
                and raw_metadata is not None and raw_metadata.value is not None
                and raw_metadata.value.legacy_complete is True
            )
        )
    )

    async def inspect_pointer(
        candidate: Tuple[
            str,
            Optional[User],
            Optional[MappingLookup],
            MigrationMetadataState,
            str,
            bool,
        ],
    ) -> Tuple[str, CanonicalEmailPointerState]:
        user_id, user, _, metadata_state, _, _ = candidate
        recipe_user_id = (
            metadata_state.value.canonical_email_recipe_user_id
            if metadata_state.valid and metadata_state.value
            else None
        )
        if not recipe_user_id:
            return user_id, CanonicalEmailPointerState(CanonicalEmailPointerStatus.ABSENT)
        method = next(
            (
                item
                for item in (user.login_methods if user else [])
                if item.recipe_user_id.get_as_string() == recipe_user_id
            ),
            None,
        )
        belongs_to_candidate = method is not None
        method_owner = user
        if method is None:
            method_owner = await get_user(recipe_user_id, inspection_context)
            method = next(
                (
                    item
                    for item in (method_owner.login_methods if method_owner else [])
                    if item.recipe_user_id.get_as_string() == recipe_user_id
                ),
                None,
            )
        reason = None
        if method_owner is None or method is None:
            reason = "MISSING_METHOD"
        elif not belongs_to_candidate:
            reason = "FOREIGN_OWNER"
        elif method.recipe_id != "passwordless" or not method.email:
            reason = "NOT_PASSWORDLESS"
        elif source.tenant_id not in method.tenant_ids:
            reason = "WRONG_TENANT"
        return (
            user_id,
            CanonicalEmailPointerState(
                CanonicalEmailPointerStatus.INVALID
                if reason
                else CanonicalEmailPointerStatus.VALID,
                recipe_user_id,
                reason,
            ),
        )

    pointer_entries = await asyncio.gather(
        *(inspect_pointer(candidate) for candidate in candidates)
    )
    if source_internal_lookup and (
        external_lookup is None or external_lookup.supertokens_user_id != source.rownd_user_id
    ):
        raw_inspection = RawIdInspection(RawIdStatus.PRESENT, source.rownd_user_id, False)
    elif external_lookup:
        raw_inspection = RawIdInspection(RawIdStatus.UNINSPECTABLE)
    elif raw_user:
        raw_inspection = RawIdInspection(RawIdStatus.PRESENT, raw_user.id, raw_same_graph)
    else:
        raw_inspection = RawIdInspection(RawIdStatus.ABSENT)
    return MigrationSnapshot(
        source,
        tuple(sorted(owners, key=lambda owner: (owner.identity_key, owner.recipe_user_id))),
        tuple(
            sorted(
                reservations,
                key=lambda owner: (owner.identity_key, owner.recipe_user_id),
            )
        ),
        MappingState(
            external_lookup,
            source_internal_lookup,
            immutable_mapping(internal_lookups),
            raw_inspection,
        ),
        immutable_mapping(users),
        immutable_mapping(metadata),
        immutable_mapping(metadata_source_user_ids),
        immutable_mapping(dict(pointer_entries)),
        frozenset(user_id for user_id, _, _, _, _, published in candidates if published),
    )


def is_bulk_import_duplicate_identity_error(error: object) -> bool:
    return (
        isinstance(error, _BulkImportError) and error.status == 400 and error.duplicate_identity
    )


async def _import_user_with_e006_recovery(
    user_import: JsonDict,
    tenant_id: str,
    supertokens_config: SupertokensConfig,
    user_context: UserContext,
) -> None:
    try:
        await import_user(user_import, supertokens_config, user_context)
    except Exception as import_error:
        if not is_bulk_import_duplicate_identity_error(import_error):
            raise
        try:
            # Match Node by rerunning full reconciliation, including authoritative-passwordless checks.
            recovered = await reconcile_rownd_user_with_existing_login_methods(
                user_import,
                tenant_id,
                user_context,
            )
        except Exception as reconciliation_error:
            raise reconciliation_error from import_error
        if not recovered:
            raise


async def create_guest_session(
    config: RowndPluginConfig,
    request: BaseRequest,
    tenant_id: str,
    third_party_id: str,
    third_party_user_id: str,
    effective_auth_level: str,
    app_variant_id: Optional[str],
    user_context: UserContext,
) -> ManuallyCreateOrUpdateUserOkResult:
    result = await thirdparty_asyncio.manually_create_or_update_user(
        tenant_id=tenant_id,
        third_party_id=third_party_id,
        third_party_user_id=third_party_user_id,
        email="%s@anonymous.local" % third_party_user_id,
        is_verified=False,
        user_context=user_context,
    )
    if not isinstance(result, ManuallyCreateOrUpdateUserOkResult):
        raise RowndPluginError("Guest user creation failed")
    payload = {
        **rownd_compatibility.build_rownd_audience({}, config, app_variant_id),
        "auth_level": effective_auth_level,
        "is_anonymous": True,
        "app_user_id": result.user.id,
    }
    operation_context = create_derived_user_context(
        user_context, {"rowndAppVariantId": app_variant_id}
    )
    await record_rownd_app_variant_for_user(
        config, result.user.id, app_variant_id, operation_context,
        user_snapshot=result.user, tenant_id=tenant_id,
    )
    await session_asyncio.create_new_session(
        request,
        tenant_id,
        result.recipe_user_id,
        payload,
        {},
        operation_context,
    )
    return result


async def migrate_rownd_user_and_create_session(
    config: RowndPluginConfig,
    rownd_user_id: str,
    source: FreshMigrationSource,
    supertokens_config: SupertokensConfig,
    request: BaseRequest,
    response: BaseResponse,
    tenant_id: str,
    app_variant_id: Optional[str],
    user_context: UserContext,
    migration_state: JsonDict,
    read_fresh_source: Callable[[], Awaitable[Optional[FreshMigrationSource]]],
    *,
    before_session_create: Optional[Callable[[bool], Awaitable[None]]] = None,
) -> str:
    assert_source_authority(source)
    if source.snapshot.rownd_user_id != rownd_user_id:
        raise MigrationError(MigrationErrorReason.ROWND_USER_ID_MISMATCH, "source_normalize")
    await assert_source_not_superseded(rownd_user_id, user_context)
    pinned_target: Optional[PinnedMigrationTarget] = None
    completed_target: Optional[PinnedMigrationTarget] = None
    last_error: Optional[BaseException] = None
    capability_error: Optional[MigrationError] = None

    recovered_after_error = False
    # COMPLETE covers identity topology, not ledger settlement or tenant association.
    repairs_attempted = False

    async def repair_lifecycle(target: PinnedMigrationTarget) -> None:
        nonlocal repairs_attempted
        try:
            changed = await repair_provider_lifecycle(source, target, user_context, read_fresh_source)
        except MigrationError:
            # Repair may have committed a write before the failure.
            repairs_attempted = True
            raise
        if changed:
            repairs_attempted = True

    def transition_source_epoch(next_source: FreshMigrationSource) -> bool:
        nonlocal source, pinned_target, completed_target, last_error, capability_error
        nonlocal recovered_after_error
        if next_source.snapshot == source.snapshot:
            source = next_source
            return False
        source = next_source
        pinned_target = None
        completed_target = None
        last_error = None
        capability_error = None
        recovered_after_error = False
        attempt_count = migration_state.get("attempt_count")
        migration_state.clear()
        if attempt_count is not None:
            migration_state["attempt_count"] = attempt_count
        return True

    async def require_fresh_source() -> FreshMigrationSource:
        fresh_source = await read_fresh_source()
        if fresh_source is None:
            raise MigrationError(
                MigrationErrorReason.ROWND_USER_NOT_FOUND, "rownd_profile_fetch"
            )
        assert_source_authority(fresh_source)
        await assert_source_not_superseded(fresh_source.snapshot.rownd_user_id, user_context)
        return fresh_source

    def record_disposition(disposition: MigrationDisposition) -> None:
        migration_state.pop("blocked_identity_type", None)
        if disposition.target is not None:
            migration_state["target_source"] = disposition.target.source.value
        elif disposition.status is MigrationDispositionStatus.BLOCKED:
            migration_state.pop("target_source", None)
        if disposition.blocked_identity_type is not None:
            migration_state["blocked_identity_type"] = disposition.blocked_identity_type

    def record_unresolved_mutation(disposition: MigrationDisposition) -> None:
        migration_state.pop("unresolved_mutation", None)
        mutation_types = {mutation.value for mutation in MigrationMutationType}
        if disposition.mutations and disposition.mutations[0].type in mutation_types:
            migration_state["unresolved_mutation"] = disposition.mutations[0].type

    for attempt_count in range(1, 3):
        migration_state["attempt_count"] = attempt_count
        transition_source_epoch(await require_fresh_source())
        try:
            durable = await read_fresh_migration_snapshot(
                source.snapshot, user_context, pinned_target
            )
        except DisconnectedSignInMethodError:
            raise
        except Exception as error:
            if (
                isinstance(error, MigrationError)
                and error.reason is MigrationErrorReason.ROWND_USER_NOT_FOUND
            ):
                raise
            last_error = error
            recovered_after_error = True
            clear_supertokens_core_call_cache(user_context)
            continue
        disposition = classify_migration_snapshot(durable, pinned_target)
        record_disposition(disposition)
        if disposition.target is not None and disposition.status is not MigrationDispositionStatus.BLOCKED:
            if disposition.target.source.value in {"mapping", "raw_id"}:
                try:
                    await repair_lifecycle(disposition.target)
                except MigrationError as error:
                    if not error.retryable:
                        raise
                    last_error = error
                    recovered_after_error = True
                    continue
        if disposition.status is MigrationDispositionStatus.COMPLETE:
            if recovered_after_error:
                migration_state["path"] = "retry_recovery"
            elif "path" not in migration_state:
                migration_state["path"] = "already_complete"
            fresh_source = await require_fresh_source()
            if transition_source_epoch(fresh_source):
                continue
            completed_target = disposition.target
            break
        if disposition.status is MigrationDispositionStatus.BLOCKED:
            raise MigrationError(
                disposition.reason or MigrationErrorReason.MIGRATION_STATE_INVALID,
                "state_inspect",
            )
        repair_target = pinned_target
        if repair_target is None and disposition.target is not None:
            pinned_target = disposition.target
            repair_target = disposition.target
        if repair_target is not None:
            migration_state["target_source"] = repair_target.source.value
            if repair_target.source.value == "new_import":
                migration_state["path"] = "fresh_import"
            elif repair_target.source.value == "mapping":
                migration_state["path"] = "mapped_repair"
            else:
                migration_state["path"] = "identity_reconcile"
        try:
            repairs_attempted = True
            changed_source = await apply_migration_repairs(
                disposition,
                source,
                repair_target,
                supertokens_config,
                user_context,
                read_fresh_source,
                migration_state=migration_state,
            )
            if changed_source is not None:
                transition_source_epoch(changed_source)
        except DisconnectedSignInMethodError:
            raise
        except Exception as error:
            if (
                isinstance(error, MigrationError)
                and error.reason is MigrationErrorReason.ROWND_USER_NOT_FOUND
            ):
                raise
            last_error = error
            recovered_after_error = True
            if (
                isinstance(error, MigrationError)
                and error.reason is MigrationErrorReason.CORE_CAPABILITY_REQUIRED
            ):
                capability_error = error
            clear_supertokens_core_call_cache(user_context)

    if completed_target is None:
        transition_source_epoch(await require_fresh_source())
        try:
            final_snapshot = await read_fresh_migration_snapshot(
                source.snapshot, user_context, pinned_target
            )
            final_disposition = classify_migration_snapshot(final_snapshot, pinned_target)
            record_disposition(final_disposition)
        except DisconnectedSignInMethodError:
            raise
        except Exception as error:
            reason = (
                MigrationErrorReason.CORE_UNAVAILABLE
                if _is_recognizable_core_outage(error) or _is_recognizable_core_outage(last_error)
                else MigrationErrorReason.MIGRATION_INCOMPLETE
            )
            raise MigrationError(reason, "state_inspect", error) from error
        if final_disposition.status is MigrationDispositionStatus.COMPLETE:
            if final_disposition.target is not None:
                await repair_lifecycle(final_disposition.target)
            migration_state.pop("unresolved_mutation", None)
            migration_state["path"] = "postcondition_recovery"
            completed_target = final_disposition.target
        elif final_disposition.status is MigrationDispositionStatus.BLOCKED:
            migration_state.pop("unresolved_mutation", None)
            raise MigrationError(
                final_disposition.reason or MigrationErrorReason.MIGRATION_STATE_INVALID,
                "state_inspect",
                last_error,
            )
        else:
            record_unresolved_mutation(final_disposition)
            capability_required = (
                capability_error is not None
                and final_disposition.status is MigrationDispositionStatus.REPAIRABLE
                and any(
                    mutation.type == "CREATE_MAPPING"
                    for mutation in final_disposition.mutations
                )
            )
            if capability_required:
                raise cast(MigrationError, capability_error)
            reason = (
                MigrationErrorReason.CORE_UNAVAILABLE
                if _is_recognizable_core_outage(last_error)
                else MigrationErrorReason.MIGRATION_INCOMPLETE
            )
            raise MigrationError(reason, "state_inspect", last_error)
    if completed_target is None:
        raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")

    migration_state.pop("unresolved_mutation", None)
    for _ in range(3):
        session_source = await require_fresh_source()
        transition_source_epoch(session_source)
        final_snapshot = await read_fresh_migration_snapshot(
            source.snapshot, user_context, pinned_target
        )
        final_disposition = classify_migration_snapshot(final_snapshot, pinned_target)
        record_disposition(final_disposition)
        if final_disposition.status is MigrationDispositionStatus.BLOCKED:
            raise MigrationError(
                final_disposition.reason or MigrationErrorReason.MIGRATION_STATE_INVALID,
                "state_inspect",
            )
        if final_disposition.status is not MigrationDispositionStatus.COMPLETE:
            record_unresolved_mutation(final_disposition)
            raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")
        completed_target = final_disposition.target
        if completed_target is None:
            raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")
        await repair_lifecycle(completed_target)
        if "path" not in migration_state:
            migration_state["path"] = "already_complete"
        if tenant_id != PUBLIC_TENANT_ID:
            try:
                clear_supertokens_core_call_cache(user_context)
                target_user = await get_user(completed_target.user_id, user_context)
                if target_user is None:
                    raise MigrationError(
                        MigrationErrorReason.MIGRATION_INCOMPLETE, "tenant_associate"
                    )
                if (
                    await resolve_supertokens_user_id(target_user.id, user_context)
                    != completed_target.user_id
                ):
                    raise MigrationError(
                        MigrationErrorReason.MAPPING_CONFLICT, "tenant_associate"
                    )
                if await associate_user_login_methods_to_tenant(
                    target_user, tenant_id, user_context, source.snapshot
                ):
                    repairs_attempted = True
                await repair_lifecycle(completed_target)
            except (DisconnectedSignInMethodError, MigrationError):
                raise
            except Exception as error:
                reason = (
                    MigrationErrorReason.CORE_UNAVAILABLE
                    if _is_recognizable_core_outage(error)
                    else MigrationErrorReason.MIGRATION_INCOMPLETE
                )
                raise MigrationError(reason, "tenant_associate", error) from error
        recipe_user_id = await read_fresh_migration_session_method(
            source.snapshot, completed_target, user_context,
            anonymous_auth_level=(
                GUEST_AUTH_METHOD_ID if source.rownd_user.get("auth_level") == GUEST_AUTH_METHOD_ID
                else INSTANT_AUTH_METHOD_ID
            ) if not source.snapshot.expected_identities else None,
        )
        supertokens_user_id = completed_target.user_id
        if before_session_create is not None:
            await before_session_create(
                not repairs_attempted and supertokens_user_id in final_snapshot.canonical_presentation_published,
            )
        await record_rownd_app_variant_for_user(
            config, supertokens_user_id, app_variant_id, user_context, tenant_id=tenant_id,
        )
        session_claims = await build_rownd_session_claims(
            config, supertokens_user_id, {}, app_variant_id, user_context
        )
        immediately_fresh_source = await require_fresh_source()
        if transition_source_epoch(immediately_fresh_source):
            continue
        migration_state["supertokens_user_id"] = supertokens_user_id
        break
    else:
        raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")

    try:
        authenticated = (
            has_authenticated_source(immediately_fresh_source)
            and bool(immediately_fresh_source.snapshot.expected_identities)
        )
        with proven_session_authentication() if authenticated else nullcontext():
            session = await session_asyncio.create_new_session(
                request,
                tenant_id,
                recipe_user_id,
                session_claims,
                {},
                create_derived_user_context(user_context, {"rowndAppVariantId": app_variant_id}),
            )
    except (DisconnectedSignInMethodError, MigrationError):
        scrub_migration_session_response(response, request)
        raise
    except Exception as err:
        scrub_migration_session_response(response, request)
        raise MigrationError(
            MigrationErrorReason.SESSION_CREATION_FAILED, "session_create", err
        ) from err
    binding_error: Optional[BaseException] = None
    try:
        binding_matches = (
            session.get_user_id(user_context) == immediately_fresh_source.snapshot.rownd_user_id
            and session.get_recipe_user_id(user_context).get_as_string()
            == recipe_user_id.get_as_string()
            and session.get_tenant_id(user_context) == tenant_id
        )
    except Exception as error:
        binding_error = error
        binding_matches = False
    if not binding_matches:
        with suppress(Exception):
            await session.revoke_session(user_context)
        scrub_migration_session_response(response, request)
        raise MigrationError(
            MigrationErrorReason.SESSION_CREATION_FAILED, "session_create", binding_error
        )
    return supertokens_user_id


def _is_recognizable_core_outage(error: Optional[BaseException]) -> bool:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, MigrationError) and error.reason is MigrationErrorReason.CORE_UNAVAILABLE:
            return True
        if isinstance(error, httpx.HTTPStatusError):
            return 500 <= error.response.status_code < 600
        if isinstance(error, (httpx.RequestError, ConnectionError, TimeoutError, asyncio.TimeoutError)):
            return True
        for field in ("status", "status_code", "statusCode"):
            value = getattr(error, field, None)
            if isinstance(value, int) and not isinstance(value, bool) and 500 <= value < 600:
                return True
        # SDK 0.31.3's Querier wraps HTTP errors in this exact envelope; the body is opaque.
        if (
            type(error) is Exception
            and len(error.args) == 1
            and isinstance(error.args[0], str)
            and re.fullmatch(
                r"SuperTokens core threw an error for a (?:GET|POST|PUT|DELETE) request to path: "
                r"'/(?!/)[A-Za-z0-9_./%\-]*' with status code: 5[0-9]{2} and message: [\s\S]*",
                error.args[0],
            ) is not None
        ):
            return True
        error = getattr(error, "__cause__", None) or getattr(error, "__context__", None)
    return False


async def associate_user_login_methods_to_tenant(
    user: User, tenant_id: str, user_context: UserContext,
    source: Optional[RowndIdentitySnapshot] = None,
) -> bool:
    associated = False
    for login_method in user.login_methods:
        if source is not None and not (
            any(_migration_method_matches_identity(login_method, identity) for identity in source.expected_identities)
            or (not source.expected_identities and rownd_compatibility.is_guest_login_method(login_method))
        ):
            continue
        if tenant_id in login_method.tenant_ids:
            continue
        association = await multitenancy_asyncio.associate_user_to_tenant(
            tenant_id, login_method.recipe_user_id, user_context
        )
        if getattr(association, "status", None) != "OK":
            raise RuntimeError(
                "Failed to associate migrated user with tenant: %s"
                % getattr(association, "status", "ERROR")
            )
        associated = True
    return associated


async def revoke_all_user_sessions(session: SessionContainer, user_context: UserContext) -> None:
    await session_asyncio.revoke_all_sessions_for_user(
        session.get_user_id(user_context),
        revoke_sessions_for_linked_accounts=True,
        tenant_id=session.get_tenant_id(user_context),
        user_context=user_context,
    )


async def delete_user_and_linked_accounts(user_id: str, user_context: UserContext) -> None:
    await delete_user(user_id, remove_all_linked_accounts=True, user_context=user_context)


async def get_raw_user_metadata(
    user_id: str, user_context: Optional[UserContext] = None
) -> JsonDict:
    result = await usermetadata_asyncio.get_user_metadata(user_id, user_context)
    return result.metadata or {}


def get_original_rownd_user_id(metadata: JsonDict) -> Optional[str]:
    user_id = as_json_dict(as_json_dict(metadata.get("original_rownd_user")).get("data")).get(
        "user_id"
    )
    return user_id if isinstance(user_id, str) else None


def merge_missing_values(primary: JsonDict, secondary: JsonDict) -> JsonDict:
    merged = {**primary}
    for key, secondary_value in secondary.items():
        if key not in merged:
            merged[key] = secondary_value
        elif isinstance(merged[key], dict) and isinstance(secondary_value, dict):
            merged[key] = merge_missing_values(
                cast(JsonDict, merged[key]), cast(JsonDict, secondary_value)
            )
    return merged


def json_values_equal(left: object, right: object) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            json_values_equal(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(json_values_equal(a, b) for a, b in zip(left, right))
    return left == right


class LinkedMetadataProjection(TypedDict):
    primary_user_id: str
    linked_user_ids: List[str]
    primary_metadata: JsonDict
    combined_metadata: JsonDict
    metadata_update: JsonDict
    rownd_metadata_source_user_id: Optional[str]
    rownd_metadata_source_metadata: JsonDict


class LinkedMetadataInspection(LinkedMetadataProjection):
    user: Optional[User]
    mapping: Optional[GetUserIdMappingOkResult]
    linked_metadata: List[Tuple[str, JsonDict]]
    # Literal SDK-visible metadata reused by dual-write; None means it was not read.
    sdk_metadata: Optional[JsonDict]


def combine_linked_metadata(
    primary_user_id: str,
    primary_metadata: JsonDict,
    linked_metadata: List[Tuple[str, JsonDict]],
    mapped_rownd_user_id: Optional[str] = None,
    *,
    config: Optional[RowndPluginConfig] = None,
) -> LinkedMetadataProjection:
    ordered = sorted(
        linked_metadata,
        key=lambda item: (
            not (
                mapped_rownd_user_id is not None
                and get_original_rownd_user_id(item[1]) == mapped_rownd_user_id
            ),
            item[0],
        ),
    )
    primary_rownd_user_id = get_original_rownd_user_id(primary_metadata)
    canonical_linked_metadata = (
        next(
            (
                item
                for item in ordered
                if get_original_rownd_user_id(item[1]) == mapped_rownd_user_id
            ),
            None,
        )
        if mapped_rownd_user_id is not None
        else None
    )
    metadata_update: JsonDict = {}
    canonical = get_metadata_mode(config) == "canonical"
    authoritative_fields = rownd_compatibility.get_authoritative_profile_fields(
        primary_metadata, canonical=canonical,
    )
    for _, metadata in ordered:
        for key, value in metadata.items():
            if (
                key in _LINKED_OPERATIONAL_METADATA_FIELDS
                or is_sign_in_method_operational_metadata_key(key)
                or (canonical and rownd_compatibility.is_canonical_reserved_metadata_key(key))
                or key == "original_rownd_user"
                or key in authoritative_fields
            ):
                continue
            current = metadata_update[key] if key in metadata_update else primary_metadata.get(key)
            if key not in metadata_update and key not in primary_metadata:
                metadata_update[key] = value
            elif isinstance(current, dict) and isinstance(value, dict):
                merged = merge_missing_values(cast(JsonDict, current), cast(JsonDict, value))
                if merged != current:
                    metadata_update[key] = merged

    primary_is_source = primary_rownd_user_id is not None and (
        mapped_rownd_user_id is None
        or primary_rownd_user_id == mapped_rownd_user_id
        or canonical_linked_metadata is None
    )
    source_user_id = (
        primary_user_id
        if primary_is_source
        else (
            canonical_linked_metadata[0]
            if canonical_linked_metadata is not None
            else next(
                (
                    linked_user_id
                    for linked_user_id, metadata in ordered
                    if get_original_rownd_user_id(metadata) is not None
                ),
                None,
            )
        )
    )
    profile_metadata = (
        primary_metadata if source_user_id in {None, primary_user_id}
        else next(metadata for user_id, metadata in ordered if user_id == source_user_id)
    )
    if source_user_id is None and "original_rownd_user" not in profile_metadata:
        profile_metadata = next(
            (metadata for _, metadata in ordered if "original_rownd_user" in metadata), {},
        )
    if "original_rownd_user" in profile_metadata:
        original = profile_metadata["original_rownd_user"]
        if isinstance(original, dict):
            original_id = get_original_rownd_user_id(profile_metadata)
            data = dict(as_json_dict(original.get("data")))
            if original_id is not None:
                for metadata in [primary_metadata, *(item[1] for item in ordered)]:
                    if get_original_rownd_user_id(metadata) != original_id:
                        continue
                    profile_data = as_json_dict(as_json_dict(metadata.get("original_rownd_user")).get("data"))
                    for key, value in profile_data.items():
                        if not rownd_compatibility.is_identity_field(key):
                            data.setdefault(key, value)
                if data != original.get("data"):
                    original = {**original, "data": data}
            # Authority fields stay on the selected snapshot; only variant membership unions.
            variants: List[str] = []
            for metadata in [profile_metadata, primary_metadata, *(item[1] for item in ordered)]:
                profile = as_json_dict(metadata.get("original_rownd_user"))
                memberships = as_json_dict(profile.get("attributes")).get("rownd:app_variants")
                if isinstance(memberships, str):
                    memberships = [memberships]
                if isinstance(memberships, list):
                    for variant in memberships:
                        if isinstance(variant, str) and variant not in variants:
                            variants.append(variant)
            if variants:
                original = {
                    **original,
                    "attributes": {
                        **as_json_dict(original.get("attributes")), "rownd:app_variants": variants,
                    },
                }
        if original != primary_metadata.get("original_rownd_user"):
            metadata_update["original_rownd_user"] = original
    return {
        "primary_user_id": primary_user_id,
        "linked_user_ids": [linked_user_id for linked_user_id, _ in ordered],
        "primary_metadata": primary_metadata,
        "combined_metadata": {**primary_metadata, **metadata_update},
        "metadata_update": metadata_update,
        "rownd_metadata_source_user_id": source_user_id,
        "rownd_metadata_source_metadata": (
            profile_metadata if source_user_id is not None else primary_metadata
        ),
    }


async def get_primary_user_mapping(
    user_id: str,
    user_context: Optional[UserContext] = None,
    *,
    operation: Optional[ProfileReadOperation] = None,
    record_only: bool = False,
) -> Optional[GetUserIdMappingOkResult]:
    context = user_context if user_context is not None else {}

    async def lookup(kind: Literal["SUPERTOKENS", "EXTERNAL", "ANY"]):
        if operation is None:
            return await get_user_id_mapping(user_id, kind, context)
        return await operation.read(
            "mapping", (kind, user_id), lambda: get_user_id_mapping(user_id, kind, context)
        )

    # Core prefers the internal namespace on collision. Ownership checks stay directional.
    if record_only:
        mapping = await lookup("ANY")
        return mapping if isinstance(mapping, GetUserIdMappingOkResult) else None
    internal = await lookup("SUPERTOKENS")
    if isinstance(internal, GetUserIdMappingOkResult):
        return internal
    external = await lookup("EXTERNAL")
    return external if isinstance(external, GetUserIdMappingOkResult) else None


def get_mapped_email_pointer_fallback(primary: JsonDict, alias: JsonDict, user: User) -> JsonDict:
    if any(
        key in primary
        for key in (
            "rownd_email_metadata_version",
            "rownd_email_recipe_user_ids",
            "rownd_email_recipe_user_id",
        )
    ):
        return {}

    def owns_method(value: object, tenant_id: Optional[str] = None) -> bool:
        return any(
            method.recipe_user_id.get_as_string() == value
            and method.email
            and not rownd_compatibility.is_supertokens_fake_email(method.email)
            and (tenant_id is None or tenant_id in method.tenant_ids)
            for method in user.login_methods
        )

    if "rownd_email_recipe_user_ids" in alias:
        scoped = alias["rownd_email_recipe_user_ids"]
        if not isinstance(scoped, dict):
            return {}
        return {
            "rownd_email_recipe_user_ids": {
                tenant: value for tenant, value in scoped.items() if owns_method(value, tenant)
            }
        }
    scalar = alias.get("rownd_email_recipe_user_id")
    return {"rownd_email_recipe_user_id": scalar} if owns_method(scalar) else {}


_EMAIL_SELECTION_KEYS = ("rownd_email_recipe_user_id", "rownd_email_recipe_user_ids")


async def same_verified_email_patch(
    user: User, metadata: JsonDict, decided: JsonDict, config: RowndPluginConfig,
    user_context: Optional[UserContext], *, selected: Optional[Tuple[str, str]] = None,
) -> JsonDict:
    """Saving the current, already verified email publishes only the email state that differs.

    Unversioned selectors are still published, so the primary takes over email selection.
    """
    keys = [*_EMAIL_SELECTION_KEYS, "rownd_pending_verification"]
    changed = [
        key for key in keys if key in decided and (
            not json_values_equal(decided[key], metadata.get(key))
            or (key != "rownd_pending_verification" and "rownd_email_metadata_version" not in metadata)
        )
    ]
    stale = config.metadata_mode == "dual-write" and await sdk_email_selection_is_stale(user, user_context)
    if not changed and not stale:
        return {}
    if selected is not None:
        # The method was chosen from an earlier view. If the primary already selects another
        # one for this tenant, an email change completed since, and its selection wins.
        tenant_id, method_id = selected
        ids = metadata.get("rownd_email_recipe_user_ids")
        current = as_json_dict(ids).get(tenant_id) if ids is not None else metadata.get("rownd_email_recipe_user_id")
        if current is not None and current != method_id:
            return {}
    # If another request changed any email state since this one decided (for example by
    # completing an email change), that request's state wins.
    fresh = await get_primary_email_metadata(user, create_uncached_user_context(user_context or {}))
    if any(
        not json_values_equal(fresh.get(key), metadata.get(key))
        for key in (*keys, "rownd_email_metadata_version", "original_rownd_user")
    ):
        return {}
    patch = {key: decided[key] for key in changed}
    # Rewriting current selectors mirrors them again after an earlier mirror failed.
    if stale:
        for key in _EMAIL_SELECTION_KEYS:
            if key not in patch and key in fresh:
                patch[key] = fresh[key]
    return patch


async def sdk_email_selection_is_stale(user: User, user_context: Optional[UserContext]) -> bool:
    inspection = await inspect_linked_user_metadata(user.id, user_context)
    primary = cast(JsonDict, inspection["primary_metadata"])
    sdk = inspection["sdk_metadata"]
    if sdk is None or user.id == inspection["primary_user_id"]:
        return False
    return any(
        key in primary and not json_values_equal(primary[key], sdk.get(key))
        for key in ("rownd_email_metadata_version", *_EMAIL_SELECTION_KEYS)
    )


async def get_primary_email_metadata(
    user: User,
    user_context: Optional[UserContext],
    starting_tenant: Optional[str] = None,
    *,
    record_only: bool = False,
) -> JsonDict:
    mapping = await get_primary_user_mapping(user.id, user_context, record_only=record_only)
    primary = await get_raw_user_metadata(
        mapping.supertokens_user_id if mapping else user.id, user_context
    )
    if mapping is None:
        return primary
    alias = await get_raw_user_metadata(mapping.external_user_id, user_context)
    if starting_tenant is not None and "rownd_email_metadata_version" not in primary:
        pending = alias.get("rownd_pending_verification", [])
        if not isinstance(pending, list) or any(
            isinstance(plan, dict)
            and plan.get("tenantId", PUBLIC_TENANT_ID) == starting_tenant
            and (
                plan.get("status") == "COMMITTING"
                or "retiredMethods" in plan
                or "targetCanonicalRecipeUserId" in plan
            )
            for plan in pending
        ):
            raise RowndEmailChangeError(
                "CONFLICT",
                409,
                EMAIL_CHANGE_CLEANUP_INCOMPLETE_MESSAGE,
            )
    return {**primary, **get_mapped_email_pointer_fallback(primary, alias, user)}


async def inspect_linked_user_metadata(
    user_id: str,
    user_context: Optional[UserContext] = None,
    user_override: Optional[User] = None,
    *,
    operation: Optional[ProfileReadOperation] = None,
    config: Optional[RowndPluginConfig] = None,
    record_only: bool = False,
) -> LinkedMetadataInspection:
    async def read_user(selector: str) -> Optional[User]:
        if operation is None:
            return await get_user(selector, user_context)
        return await operation.read("user", selector, lambda: get_user(selector, user_context))

    async def read_metadata(selector: str) -> JsonDict:
        if operation is None:
            return await get_raw_user_metadata(selector, user_context)
        return await operation.read(
            "metadata", selector, lambda: get_raw_user_metadata(selector, user_context)
        )

    user = user_override if user_override is not None else await read_user(user_id)
    reference_id = user_id
    visited = {user_id}
    while user is None:
        reference = await read_metadata(reference_id)
        target = reference.get("rownd_migration_canonical_target", reference.get("rownd_migration_target"))
        if not isinstance(target, str) or not target or target in visited:
            break
        visited.add(target)
        reference_id = target
        user = await read_user(target)
    if user is None:
        metadata = await read_metadata(user_id)
        return {
            **combine_linked_metadata(user_id, metadata, [], config=config),
            "user": None, "mapping": None, "linked_metadata": [], "sdk_metadata": None,
        }

    # Profile reads only discover records. Session flows already warm directional ownership keys.
    mapping = await get_primary_user_mapping(
        user.id, user_context, operation=operation, record_only=record_only or operation is not None,
    )
    primary_user_id = mapping.supertokens_user_id if mapping else user.id
    linked_user_ids = sorted(
        {
            method.recipe_user_id.get_as_string()
            for method in user.login_methods
            if method.recipe_user_id.get_as_string() != primary_user_id
        }
        | (visited - {primary_user_id})
    )
    metadata_results = await asyncio.gather(
        read_metadata(primary_user_id),
        *(
            read_metadata(linked_user_id)
            for linked_user_id in linked_user_ids
        ),
    )
    linked_metadata = list(zip(linked_user_ids, metadata_results[1:]))
    alias = None
    if mapping:
        alias = dict(linked_metadata).get(mapping.external_user_id)
        if alias is None:
            alias = await read_metadata(mapping.external_user_id)
    return assemble_linked_metadata(
        user, mapping, primary_user_id, metadata_results[0], linked_metadata, alias, config=config,
    )


def assemble_linked_metadata(
    user: User,
    mapping: Optional[GetUserIdMappingOkResult],
    primary_user_id: str,
    primary_metadata: JsonDict,
    linked_metadata: List[Tuple[str, JsonDict]],
    alias: Optional[JsonDict],
    *,
    config: Optional[RowndPluginConfig] = None,
) -> LinkedMetadataInspection:
    combined = combine_linked_metadata(
        primary_user_id, primary_metadata, linked_metadata,
        mapping.external_user_id if mapping else None, config=config,
    )
    sdk_metadata = primary_metadata if user.id == primary_user_id else None
    if mapping and alias is not None:
        combined["combined_metadata"].update(
            get_mapped_email_pointer_fallback(primary_metadata, alias, user)
        )
        if sdk_metadata is None and user.id == mapping.external_user_id:
            sdk_metadata = alias
    return {
        **combined,
        "user": user,
        "mapping": mapping,
        "linked_metadata": linked_metadata,
        "sdk_metadata": sdk_metadata,
    }


async def get_user_metadata(user_id: str, user_context: Optional[UserContext] = None) -> JsonDict:
    inspection = await inspect_linked_user_metadata(user_id, user_context)
    return cast(JsonDict, inspection["combined_metadata"])


async def inspect_user_presentation_metadata(
    user_id: str,
    user_context: Optional[UserContext] = None,
    user_override: Optional[User] = None,
    *,
    operation: Optional[ProfileReadOperation] = None,
    config: Optional[RowndPluginConfig] = None,
) -> PolicyPresence:
    if get_metadata_mode(config) != "canonical":
        return await inspect_linked_user_metadata(
            user_id, user_context, user_override=user_override, operation=operation,
        )
    user = user_override
    if user is None:
        user = (
            await get_user(user_id, user_context) if operation is None else
            await operation.read("user", user_id, lambda: get_user(user_id, user_context))
        )
    if user is None:
        return {"user": None, "primary_user_id": user_id, "primary_metadata": {}, "combined_metadata": {},
                "linked_metadata": [], "sdk_metadata": None}
    sdk_user_id = user.id
    metadata = (
        await get_raw_user_metadata(sdk_user_id, user_context) if operation is None else
        await operation.read(
            "metadata", sdk_user_id, lambda: get_raw_user_metadata(sdk_user_id, user_context)
        )
    )
    return {"user": user, "primary_user_id": sdk_user_id, "primary_metadata": metadata, "combined_metadata": metadata,
            "linked_metadata": [], "sdk_metadata": metadata}


_logger = logging.getLogger(__name__)
_MAX_MIRROR_WRITES = 3


async def reread_user_metadata(user_id: str, user_context: Optional[UserContext]) -> JsonDict:
    """Re-read a record another request may have changed since this one last read it."""
    # The SDK clears its cache before a PUT, so a parallel read can fill it while the PUT is in flight.
    if user_context is not None:
        clear_supertokens_core_call_cache(user_context)
    return await get_raw_user_metadata(user_id, user_context)


async def mirror_compatibility_presentation_write(
    sdk_user_id: str,
    primary_user_id: str,
    primary_metadata: JsonDict,
    written_user_id: str,
    user_context: Optional[UserContext],
    *,
    profile_fields: Optional[JsonDict] = None,
    updates_email_state: bool = False,
    original_rownd_user: object = None,
    sdk_metadata: Optional[JsonDict] = None,
    sdk_metadata_predates_write: bool = False,
) -> None:
    """Apply a compatibility write's presentation effect to the SDK-visible record.

    Core has no conditional update, so overlapping mirrors can land out of order.
    Whoever writes the SDK record therefore re-reads the primary afterwards and
    repairs what it left stale, and whoever writes the primary never skips its
    mirror based on an SDK snapshot older than that write.
    """
    mirrors_authority = sdk_user_id != primary_user_id
    mirrors_write = sdk_user_id != written_user_id
    if not mirrors_authority and not mirrors_write:
        return

    # Profile keys to mirror even when they are not authoritative on the primary.
    keys = set(profile_fields or {})

    def written_keys(primary: JsonDict, sdk: Optional[JsonDict]) -> JsonDict:
        mirror: JsonDict = {}
        authoritative = set(rownd_compatibility.get_authoritative_profile_fields(primary))
        for key in keys:
            if not rownd_compatibility.can_update_meta_field(key, primary.get(key), "dual-write"):
                continue
            value = primary.get(key)
            if key in authoritative:
                # Core cannot store a top-level null; leave it to the offline copy's refusal.
                if key not in primary or value is not None:
                    mirror[key] = value
            # Without authority the view falls back to the linked copy of an absent key and
            # fills missing object members from it, so neither may be dropped here.
            elif value is not None:
                sdk_value = sdk.get(key) if sdk is not None else None
                mirror[key] = (
                    merge_missing_values(value, sdk_value)
                    if isinstance(value, dict) and isinstance(sdk_value, dict) else value
                )
        if updates_email_state:
            mirror.update({key: primary.get(key) for key in PRESENTATION_EMAIL_STATE_FIELDS})
        return mirror

    def build_mirror(
        primary: JsonDict, original: object, sdk: Optional[JsonDict], sdk_original_record: Optional[JsonDict],
    ) -> JsonDict:
        mirror = written_keys(primary, sdk)
        if mirrors_write and isinstance(original, dict) and sdk_original_record is not None:
            sdk_selected = get_original_rownd_user_id(sdk_original_record) == sdk_user_id
            written_selected = get_original_rownd_user_id({"original_rownd_user": original}) == sdk_user_id
            # A selected original shadows an unselected one, as in compatibility reads.
            if written_selected or not sdk_selected:
                sdk_original = (
                    as_json_dict(sdk_original_record.get("original_rownd_user"))
                    if sdk_selected or not written_selected else {}
                )
                mirror["original_rownd_user"] = rownd_compatibility.canonical_original_rownd_user(
                    merge_missing_values(original, sdk_original)
                )
        if mirrors_authority:
            mirror["rownd_profile_authoritative_fields"] = primary.get("rownd_profile_authoritative_fields")
            # The view takes authoritative values from the primary alone, and a write can
            # establish authority without carrying the value (e.g. dropped activity keys).
            for key in rownd_compatibility.get_authoritative_profile_fields(primary):
                if rownd_compatibility.is_canonical_reserved_metadata_key(key):
                    continue
                if key not in primary or primary[key] is not None:
                    mirror[key] = primary.get(key)
            # Recorded variant keys only ever appear, so they are copied and never deleted.
            mirror.update({
                key: True for key, value in primary.items()
                if rownd_compatibility.is_app_variant_key(key) and value is True
            })
        if sdk is None:
            return mirror
        return {
            key: value for key, value in mirror.items()
            if (key in sdk if value is None else not json_values_equal(value, sdk.get(key)))
        }

    # A write that already needs a PUT can include authority without another read.
    if sdk_metadata is None and (
        isinstance(original_rownd_user, dict) or not written_keys(primary_metadata, None)
    ):
        sdk_metadata = await get_raw_user_metadata(sdk_user_id, user_context)
    mirror = build_mirror(primary_metadata, original_rownd_user, sdk_metadata, sdk_metadata)
    if not mirror and sdk_metadata_predates_write:
        sdk_metadata = await reread_user_metadata(sdk_user_id, user_context)
        mirror = build_mirror(primary_metadata, original_rownd_user, sdk_metadata, sdk_metadata)
    if not mirror:
        return

    original = original_rownd_user
    for _ in range(_MAX_MIRROR_WRITES):
        written = await usermetadata_asyncio.update_user_metadata(sdk_user_id, mirror, user_context)
        if not mirrors_authority:
            return
        # Keep checking every key written here, even if the primary stops claiming authority over it.
        keys.update(mirror)
        primary = await reread_user_metadata(primary_user_id, user_context)
        if isinstance(original, dict):
            # An original written to a linked record cannot be checked against the primary.
            original = primary.get("original_rownd_user") if written_user_id == primary_user_id else None
        # Repairs merge with the original found before this mirror, because merging with the
        # one it wrote could restore members the primary has since dropped.
        if "original_rownd_user" not in mirror:
            sdk_metadata = written.metadata
        mirror = build_mirror(primary, original, written.metadata, sdk_metadata)
        if "original_rownd_user" in mirror:
            # Sign-ins can add variants directly to the SDK record's original; keep them.
            current = await reread_user_metadata(sdk_user_id, user_context)
            if not json_values_equal(
                current.get("original_rownd_user"), written.metadata.get("original_rownd_user")
            ):
                sdk_metadata = current
            mirror = build_mirror(primary, original, current, sdk_metadata)
        if not mirror:
            return
    _logger.warning(
        "RowndMigrationPlugin: dual-write mirror kept racing other writes; "
        "owner is left for a later write or the final canonical check."
    )


async def update_canonical_presentation_metadata(
    user_id: str, metadata_update: JsonDict, user_context: Optional[UserContext],
) -> Tuple[User, JsonDict]:
    user = await get_user(user_id, user_context)
    if user is None:
        raise RowndPluginError("User not found in Rownd")
    updates = {
        key: value for key, value in metadata_update.items()
        if not rownd_compatibility.is_internal_metadata_field(key, canonical=True)
    }
    updates.update({
        f"{ROWND_PROFILE_AUTHORITY_PREFIX}{key}": True for key in updates
        if not rownd_compatibility.is_identity_field(key)
    })
    result = await usermetadata_asyncio.update_user_metadata(user.id, updates, user_context)
    return user, result.metadata


async def update_primary_user_metadata(
    user_id: str,
    metadata_update: JsonDict,
    user_context: Optional[UserContext] = None,
    profile_update: bool = False,
    *,
    config: Optional[RowndPluginConfig] = None,
) -> str:
    user = await get_user(user_id, user_context)
    mapping = await get_primary_user_mapping(user.id, user_context, record_only=profile_update) if user else None
    primary_user_id = mapping.supertokens_user_id if mapping else user.id if user else user_id
    updates = {
        key: value
        for key, value in metadata_update.items()
        if key != "rownd_profile_authoritative_fields" and not is_sign_in_method_operational_metadata_key(key)
    }
    profile_fields = (
        [
            key
            for key in updates
            if not rownd_compatibility.is_internal_metadata_field(key)
            and not rownd_compatibility.is_identity_field(key)
        ]
        if profile_update
        else []
    )
    if profile_fields:
        current = await get_raw_user_metadata(primary_user_id, user_context)
        updates["rownd_profile_authoritative_fields"] = [
            *dict.fromkeys([*rownd_compatibility.get_authoritative_profile_fields(current), *profile_fields])
        ]
    updates_email_state = any(
        key in updates
        for key in (
            "rownd_pending_verification",
            "rownd_email_recipe_user_ids",
            "rownd_email_recipe_user_id",
        )
    )
    alias = None
    if updates_email_state:
        if mapping and user:
            primary = await get_raw_user_metadata(primary_user_id, user_context)
            alias = await get_raw_user_metadata(mapping.external_user_id, user_context)
            fallback = get_mapped_email_pointer_fallback(
                primary, alias, user,
            )
            updates = {**fallback, **updates}
        updates["rownd_email_metadata_version"] = 1
    result = await usermetadata_asyncio.update_user_metadata(primary_user_id, updates, user_context)
    if user and mapping and get_metadata_mode(config) == "dual-write":
        await mirror_compatibility_presentation_write(
            user.id, primary_user_id, result.metadata, primary_user_id, user_context,
            profile_fields=metadata_update if profile_update else None,
            updates_email_state=updates_email_state,
            original_rownd_user=updates.get("original_rownd_user"),
            sdk_metadata=alias if user.id == mapping.external_user_id else None,
            sdk_metadata_predates_write=True,
        )
    return user.id if user else user_id


async def replace_primary_user_metadata(
    user_id: str,
    metadata: JsonDict,
    user_context: Optional[UserContext] = None,
) -> None:
    mapping = await get_primary_user_mapping(user_id, user_context)
    primary_user_id = mapping.supertokens_user_id if mapping else user_id
    current = await get_raw_user_metadata(primary_user_id, create_uncached_user_context(user_context or {}))
    # Clearing the row would also erase independently published disconnect intent.
    patch = {
        key: metadata.get(key) for key in current.keys() | metadata.keys()
        # Variant keys only ever record memberships, so a restore never removes one.
        if not is_sign_in_method_operational_metadata_key(key) and not rownd_compatibility.is_app_variant_key(key)
        and not json_values_equal(current.get(key), metadata.get(key))
    }
    if patch:
        await usermetadata_asyncio.update_user_metadata(primary_user_id, patch, user_context)


async def update_user_metadata(
    user_id: str, input_meta: JsonDict, user_context: Optional[UserContext] = None
) -> JsonDict:
    canonical = get_metadata_mode() == "canonical"
    writable = {
        key: value for key, value in input_meta.items()
        if key not in rownd_compatibility.ACTIVITY_METADATA_FIELDS
    }
    if writable and canonical:
        user, updated = await update_canonical_presentation_metadata(user_id, writable, user_context)
        sdk_user_id = user.id
    elif writable:
        sdk_user_id = await update_primary_user_metadata(
            user_id, writable, user_context, profile_update=True
        )
        updated = (await inspect_linked_user_metadata(sdk_user_id, user_context, record_only=True))["combined_metadata"]
    else:
        operation = ProfileReadOperation()
        user = await operation.read("user", user_id, lambda: get_user(user_id, user_context))
        sdk_user_id = user.id if user else user_id
        inspection = await inspect_user_presentation_metadata(
            sdk_user_id, user_context, user, operation=operation
        )
        updated = cast(JsonDict, inspection["combined_metadata"])
    return {
        "id": sdk_user_id,
        "meta": rownd_compatibility.public_metadata(updated, canonical=canonical),
    }


async def update_user_data(
    config: RowndPluginConfig,
    user_id: str,
    input_data: JsonDict,
    tenant_id: str = PUBLIC_TENANT_ID,
    user_context: Optional[UserContext] = None,
    *,
    preserve_response_selector: bool = False,
) -> JsonDict:
    if config.metadata_mode == "canonical":
        user, metadata = await update_canonical_presentation_metadata(user_id, input_data, user_context)
        return rownd_compatibility.project_rownd_compat_user(
            user_id if preserve_response_selector else user.id, user, metadata, config, tenant_id, None,
        )
    sdk_user_id = await update_primary_user_metadata(
        user_id, input_data, user_context, profile_update=True, config=config,
    )
    return await get_rownd_compat_user(
        user_id if preserve_response_selector else sdk_user_id,
        config,
        tenant_id,
        user_context=user_context,
    )


async def get_rownd_compat_user(
    user_id: str,
    config: Optional[RowndPluginConfig] = None,
    tenant_id: str = PUBLIC_TENANT_ID,
    metadata_override: Optional[JsonDict] = None,
    user_override: Optional[User] = None,
    user_context: Optional[UserContext] = None,
    *,
    include_activity: bool = False,
    telemetry_client: Optional[RowndTelemetryClient] = None,
) -> JsonDict:
    operation = ProfileReadOperation()
    context = create_derived_user_context(
        user_context if user_context is not None else {}, {"rowndProfileOperationId": operation.id}
    )
    failed = True
    try:
        inspection = (
            {}
            if metadata_override is not None and user_override is not None
            else await inspect_user_presentation_metadata(
                user_id, context, user_override, operation=operation, config=config,
            )
        )
        st_user = (
            user_override if user_override is not None else cast(Optional[User], inspection["user"])
        )
        if st_user is None:
            raise RowndPluginError("User not found in Rownd")
        metadata = (
            metadata_override if metadata_override is not None
            else cast(JsonDict, inspection["combined_metadata"])
        )
        latest_session_info = (
            await get_latest_session_info(st_user.id, tenant_id, context, operation=operation)
            if include_activity else None
        )
        profile = rownd_compatibility.project_rownd_compat_user(
            user_id, st_user, metadata, config, tenant_id, latest_session_info,
            include_activity=include_activity,
        )
        failed = False
        return profile
    finally:
        operation.finish(include_activity, config, telemetry_client, failed)


async def get_latest_session_info(
    user_id: str,
    tenant_id: str = PUBLIC_TENANT_ID,
    user_context: Optional[UserContext] = None,
    *,
    operation: Optional[ProfileReadOperation] = None,
) -> Optional[SessionInformationResult]:
    async def list_handles() -> List[str]:
        return await session_asyncio.get_all_session_handles_for_user(
            user_id,
            fetch_sessions_for_linked_accounts=True,
            tenant_id=tenant_id,
            user_context=user_context,
        )
    handles = (
        await list_handles() if operation is None
        else await operation.read("sessionList", (user_id, tenant_id), list_handles)
    )

    async def read_session(handle: str) -> Optional[SessionInformationResult]:
        if operation is None:
            return await session_asyncio.get_session_information(handle, user_context)
        return await operation.read(
            "sessionDetail", handle,
            lambda: session_asyncio.get_session_information(handle, user_context),
        )

    latest = None
    for start in range(0, len(handles), 4):
        results = await asyncio.gather(
            *(read_session(handle) for handle in handles[start:start + 4]), return_exceptions=True
        )
        for session_info in results:
            if isinstance(session_info, BaseException):
                raise session_info
            if session_info is not None and (
                latest is None or session_info.time_created > latest.time_created
            ):
                latest = session_info
    return latest


async def build_rownd_session_claims(
    config: RowndPluginConfig,
    user_id: str,
    current_payload: JsonDict,
    app_variant_id: Optional[str],
    user_context: Optional[UserContext] = None,
) -> JsonDict:
    from .migration_plan import current_session_evidence

    evidence = current_session_evidence(config, user_id, user_context or {})
    if evidence is not None and app_variant_id is None:
        return rownd_compatibility.build_rownd_session_claim_payload(
            config, user_id, evidence.user(), json.loads(evidence.metadata_json), current_payload, None,
        )
    inspection = await inspect_user_presentation_metadata(user_id, user_context, config=config)
    user = cast(Optional[User], inspection["user"])
    metadata = cast(JsonDict, inspection["combined_metadata"]) if user else {}
    return rownd_compatibility.build_rownd_session_claim_payload(
        config, user_id, user, metadata, current_payload, app_variant_id
    )


async def build_rownd_session_and_anonymous_claims(
    config: RowndPluginConfig,
    user_id: str,
    current_payload: JsonDict,
    app_variant_id: Optional[str],
    user_context: UserContext,
    recipe_user_id: Optional[str] = None,
    creating: bool = False,
    *,
    user_snapshot: Optional[User] = None,
    inspect_policy: Optional[Callable[[PolicyPresence], Awaitable[None]]] = None,
) -> Tuple[JsonDict, JsonDict]:
    from .session_authentication import session_authentication_origin
    from .migration_plan import current_session_evidence

    evidence = (
        current_session_evidence(config, user_id, user_context, recipe_user_id)
        if creating and app_variant_id is None and user_snapshot is None else None
    )
    if evidence is not None:
        user = evidence.user()
        metadata = json.loads(evidence.metadata_json)
        if inspect_policy is not None:
            rows = {id_: json.loads(raw) for id_, raw in evidence.records}
            await inspect_policy({
                "user": user, "primary_user_id": evidence.target, "primary_metadata": rows[evidence.target],
                "combined_metadata": metadata, "linked_metadata": [
                    (id_, rows[id_]) for id_ in dict.fromkeys((
                        evidence.source_id, *(method.recipe_user_id.get_as_string() for method in user.login_methods),
                    )) if id_ != evidence.target
                ], "sdk_metadata": rows[user.id],
            })
    else:
        inspection = await inspect_user_presentation_metadata(
            user_id, user_context, user_snapshot, config=config,
        )
        user = cast(Optional[User], inspection["user"])
        metadata = cast(JsonDict, inspection["combined_metadata"]) if user else {}
        if inspect_policy is not None:
            await inspect_policy(inspection)
    origin = await session_authentication_origin(
        user, recipe_user_id, current_payload, user_context, creating
    )
    rownd_claims = rownd_compatibility.build_rownd_session_claim_payload(
        config, user_id, user, metadata, current_payload, app_variant_id,
        authentication_origin=origin,
    )
    is_anonymous = rownd_claims.get("auth_level") in {
        GUEST_AUTH_METHOD_ID,
        INSTANT_AUTH_METHOD_ID,
    }
    from supertokens_python.utils import get_timestamp_ms

    return rownd_claims, {"is_anonymous": {"v": is_anonymous, "t": get_timestamp_ms()}}


async def build_rownd_oauth_payload(
    config: RowndPluginConfig,
    user: Optional[User],
    scopes: List[str],
    current_payload: Optional[JsonDict],
    tenant_id: Optional[str],
    user_context: UserContext,
) -> JsonDict:
    payload = current_payload or {}
    metadata = (
        cast(
            JsonDict,
            (await inspect_user_presentation_metadata(
                user.id, user_context, user, config=config
            ))["combined_metadata"],
        )
        if user
        else {}
    )
    rownd_audience = rownd_compatibility.get_rownd_oauth_audience(
        requested_audience=rownd_compatibility.first_string(
            user_context.get("rowndOAuthAudience")
        )
    )
    if "email" in scopes and get_original_rownd_user_id(metadata) is not None:
        payload = {key: value for key, value in payload.items() if key not in {"email", "email_verified"}}
    return {
        **payload,
        **(
            rownd_compatibility.build_standard_oauth_claims(
                user, scopes, metadata, tenant_id, canonical=config.metadata_mode == "canonical",
            )
            if user
            else {}
        ),
        **(
            rownd_compatibility.build_rownd_session_claim_payload(
                config, user.id, user, metadata, payload, None, RESERVED_OAUTH_CLAIMS
            )
            if user
            else {}
        ),
        **({"aud": rownd_audience} if rownd_audience else {}),
    }


async def build_rownd_oauth_user_info(
    user: User,
    access_token_payload: JsonDict,
    scopes: List[str],
    current_payload: Optional[JsonDict],
    tenant_id: str,
    user_context: Optional[UserContext] = None,
) -> JsonDict:
    payload = current_payload or {}
    standard_claims: JsonDict = {}
    if {"email", "phone", "profile"}.intersection(scopes):
        inspection = await inspect_user_presentation_metadata(user.id, user_context, user)
        metadata = cast(JsonDict, inspection["combined_metadata"])
        if "email" in scopes and get_original_rownd_user_id(metadata) is not None:
            payload = {key: value for key, value in payload.items() if key not in {"email", "email_verified"}}
        standard_claims = rownd_compatibility.build_standard_oauth_claims(
            user, scopes, metadata, tenant_id, canonical=get_metadata_mode() == "canonical",
        )
    return {
        **payload,
        **standard_claims,
        **rownd_compatibility.pick_oauth_user_info_rownd_claims(access_token_payload),
    }


class _VariantState(NamedTuple):
    original: JsonDict
    attributes: JsonDict
    by_tenant: JsonDict
    overlay: JsonDict
    variants: List[str]
    has_tenant_variants: bool


def _variant_state(
    config: RowndPluginConfig, metadata: JsonDict, tenant_id: str, view_metadata: Optional[JsonDict] = None,
) -> _VariantState:
    original = as_json_dict(metadata.get("original_rownd_user"))
    attributes = as_json_dict(original.get("attributes"))
    # Variants recorded as separate keys may sit on any record the view merges.
    folded = rownd_compatibility.with_recorded_app_variants(attributes, {**(view_metadata or {}), **metadata})
    by_tenant = as_json_dict(folded.get("rownd:app_variants_by_tenant"))
    overlay = as_json_dict(metadata.get(ROWND_APP_VARIANTS_KEY)) if config.metadata_mode == "canonical" else {}
    scoped = tenant_id != PUBLIC_TENANT_ID
    has_tenant_variants = scoped and tenant_id in by_tenant
    legacy = (
        by_tenant.get(tenant_id) if scoped and (has_tenant_variants or config.resolve_config)
        else folded.get("rownd:app_variants")
    )
    variants = rownd_compatibility.get_string_list(overlay.get(tenant_id, legacy))
    return _VariantState(original, attributes, by_tenant, overlay, variants, has_tenant_variants)


async def record_rownd_app_variant_for_user(
    config: RowndPluginConfig,
    user_id: str,
    app_variant_id: Optional[str],
    user_context: Optional[UserContext] = None,
    *,
    user_snapshot: Optional[User] = None,
    tenant_id: str = PUBLIC_TENANT_ID,
    validated_sdk_metadata: Optional[JsonDict] = None,
) -> None:
    if not app_variant_id:
        return
    assert_app_variant_is_configured(config, app_variant_id)
    operation_context = user_context if user_context is not None else {}
    canonical = config.metadata_mode == "canonical"
    inspection = None
    if canonical:
        # A validation snapshot can prove membership, never seed an overlay replacement.
        if (
            validated_sdk_metadata and user_snapshot and user_snapshot.id == user_id
            and not any(is_sign_in_method_operational_metadata_key(key) for key in validated_sdk_metadata)
            and app_variant_id in _variant_state(config, validated_sdk_metadata, tenant_id).variants
        ):
            return
        user = user_snapshot or await get_user(user_id, operation_context)
        if user is None:
            raise RowndPluginError("User not found in Rownd")
        metadata_user_id = user.id
        metadata = await get_raw_user_metadata(
            metadata_user_id, create_uncached_user_context(operation_context)
        )
    else:
        inspection = (
            await inspect_linked_user_metadata(user_id, operation_context)
            if user_snapshot is None
            else await inspect_linked_user_metadata(user_id, operation_context, user_snapshot)
        )
        metadata_user_id = cast(
            str, inspection.get("rownd_metadata_source_user_id") or inspection["primary_user_id"],
        )
        metadata = await get_raw_user_metadata(
            metadata_user_id, create_uncached_user_context(operation_context)
        )
        if not json_values_equal(metadata, inspection["rownd_metadata_source_metadata"]):
            clear_supertokens_core_call_cache(operation_context)
        if "original_rownd_user" in metadata and not validate_migration_metadata(
            {"original_rownd_user": metadata["original_rownd_user"]}
        ).valid:
            return
    original, attributes, by_tenant, overlay, app_variants, has_tenant_variants = _variant_state(
        config, metadata, tenant_id,
        as_json_dict(inspection.get("combined_metadata")) if inspection is not None else None,
    )
    if not canonical and "attributes" in original and not isinstance(original["attributes"], dict):
        return
    scoped = tenant_id != PUBLIC_TENANT_ID
    records_keys = not canonical and config.app_variant_storage == "keys"

    async def mirror_variant(
        written: JsonDict, *, sdk_metadata_predates_write: bool = False, mirrors_original: bool = True,
    ) -> None:
        if config.metadata_mode != "dual-write" or inspection is None:
            return
        user = cast(Optional[User], inspection["user"])
        if user is None:
            return
        primary_id = cast(str, inspection["primary_user_id"])
        written_original = as_json_dict(written.get("original_rownd_user"))
        await mirror_compatibility_presentation_write(
            user.id, primary_id,
            written if metadata_user_id == primary_id else inspection["primary_metadata"],
            metadata_user_id, operation_context,
            original_rownd_user=(
                written_original if mirrors_original and isinstance(written_original.get("data"), dict) else None
            ),
            sdk_metadata=written if user.id == metadata_user_id else inspection["sdk_metadata"],
            sdk_metadata_predates_write=sdk_metadata_predates_write,
        )

    async def mirror_variant_keys(written: JsonDict) -> None:
        # Canonical mode reads the SDK record alone, so it needs every recorded variant key.
        if config.metadata_mode != "dual-write" or inspection is None:
            return
        user = cast(Optional[User], inspection["user"])
        if user is None:
            return
        sdk = written if user.id == metadata_user_id else as_json_dict(inspection["sdk_metadata"])
        primary_id = inspection["primary_user_id"]
        primary = written if metadata_user_id == primary_id else as_json_dict(inspection["primary_metadata"])
        recorded = {**as_json_dict(inspection.get("combined_metadata")), **written}
        # The mirror's repair loop copies keys held on the primary; this copies the rest.
        missing = {
            key: True for key, value in recorded.items()
            if rownd_compatibility.is_app_variant_key(key) and value is True and sdk.get(key) is not True
            and (user.id == primary_id or primary.get(key) is not True)
        }
        if missing:
            await usermetadata_asyncio.update_user_metadata(user.id, missing, operation_context)

    if app_variant_id in app_variants:
        try:
            # With keys, variant recording never writes an original, not even the SDK record's copy.
            await mirror_variant(metadata, mirrors_original=not records_keys)
            await mirror_variant_keys(metadata)
        except Exception:
            log_debug(config, "Rownd app variant mirror replay failed")
        return
    variants = [*app_variants, app_variant_id]
    if canonical:
        await usermetadata_asyncio.update_user_metadata(
            metadata_user_id, {ROWND_APP_VARIANTS_KEY: {**overlay, tenant_id: variants}}, operation_context,
        )
        clear_supertokens_core_call_cache(operation_context)
        return
    if records_keys:
        # A tenant's first keys copy the list it inherits, as the legacy writer does.
        recorded = variants if scoped and not has_tenant_variants and not config.resolve_config else [app_variant_id]
        result = await usermetadata_asyncio.update_user_metadata(
            metadata_user_id,
            {rownd_compatibility.app_variant_key(tenant_id, variant): True for variant in recorded},
            operation_context,
        )
        if config.metadata_mode == "dual-write":
            await mirror_variant(
                result.metadata, mirrors_original=False,
                sdk_metadata_predates_write=inspection is not None and metadata_user_id == inspection["primary_user_id"],
            )
        await mirror_variant_keys(result.metadata)
        return

    updated_attributes = (
        {**attributes, "rownd:app_variants_by_tenant": {**by_tenant, tenant_id: variants}}
        if scoped else {**attributes, "rownd:app_variants": variants}
    )
    updated_original = {**original, "attributes": updated_attributes}
    # Compatibility metadata must not invent Rownd provenance for unmigrated users.
    if config.metadata_mode == "dual-write":
        if not isinstance(original.get("data"), dict):
            updated_original["data"] = {"user_id": user_id}
        if not isinstance(original.get("verified_data"), dict):
            updated_original["verified_data"] = {}
    result = await usermetadata_asyncio.update_user_metadata(
        metadata_user_id,
        {"original_rownd_user": updated_original},
        operation_context,
    )
    if config.metadata_mode == "dual-write":
        await mirror_variant(
            result.metadata,
            sdk_metadata_predates_write=inspection is not None and metadata_user_id == inspection["primary_user_id"],
        )


_BULK_IMPORT_TOTAL_TIMEOUT_SECONDS = 15.0
_BULK_IMPORT_MAX_RESPONSE_BYTES = 1024 * 1024


async def import_user(
    user_import: JsonDict,
    supertokens_config: SupertokensConfig,
    user_context: UserContext,
) -> JsonDict:
    imported_metadata = as_json_dict(user_import.get("userMetadata"))
    if any(is_sign_in_method_operational_metadata_key(key) for key in imported_metadata):
        raise DisconnectedSignInMethodError("DISCONNECT_RESTORATION_BLOCKED")
    selectors = {
        id_ for id_ in (optional_string(user_import.get("externalUserId")), get_original_rownd_user_id(imported_metadata))
        if id_ is not None
    }
    for selector in selectors:
        await assert_no_disconnected_sign_in_methods(selector, user_context)
    methods = as_json_list(user_import.get("loginMethods"))
    owners: set[str] = set()
    for raw_method in methods:
        method = as_json_dict(raw_method)
        for tenant_id in as_json_list(method.get("tenantIds", [PUBLIC_TENANT_ID])):
            if not isinstance(tenant_id, str):
                continue
            provider, subject = optional_string(method.get("thirdPartyId")), optional_string(method.get("thirdPartyUserId"))
            if method.get("recipeId") == "thirdparty" and provider and subject:
                await assert_sign_in_identity_not_indexed(tenant_id, provider, subject, user_context)
            for account_info in import_method_account_infos(method):
                clear_supertokens_core_call_cache(user_context)
                owners.update(user.id for user in await list_users_by_account_info(tenant_id, account_info, False, user_context))
    for owner in owners:
        await assert_no_disconnected_sign_in_methods(owner, user_context)
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    if supertokens_config.api_key:
        headers["api-key"] = supertokens_config.api_key

    async def perform_request() -> JsonDict:
        async with httpx.AsyncClient(timeout=5.0) as client:
            async with client.stream(
                "POST",
                supertokens_config.connection_uri.rstrip("/") + "/bulk-import/import",
                headers=headers,
                json=user_import,
            ) as res:
                invalid_response = MigrationError(
                    MigrationErrorReason.CORE_UNAVAILABLE
                    if 500 <= res.status_code < 600 else MigrationErrorReason.MIGRATION_INCOMPLETE,
                    "bulk_import",
                )
                # Reject compression before HTTPX can inflate an unbounded decoded chunk.
                if res.headers.get("content-encoding", "identity").strip().lower() != "identity":
                    raise invalid_response
                content_length = res.headers.get("content-length")
                if content_length is not None:
                    try:
                        length = int(content_length)
                    except ValueError:
                        raise invalid_response from None
                    if length < 0 or length > _BULK_IMPORT_MAX_RESPONSE_BYTES:
                        raise invalid_response
                body = bytearray()
                async for chunk in res.aiter_bytes():
                    if len(body) + len(chunk) > _BULK_IMPORT_MAX_RESPONSE_BYTES:
                        raise invalid_response
                    body.extend(chunk)
                if not 200 <= res.status_code < 300:
                    raise _BulkImportError(res.status_code, body.decode("utf-8", errors="replace"))
                try:
                    data = json.loads(body)
                except (ValueError, RecursionError):
                    raise invalid_response from None
                if not isinstance(data, dict) or data.get("status") != "OK":
                    raise invalid_response
                user = data.get("user")
                if not isinstance(user, dict) or not user:
                    raise invalid_response
                return user

    try:
        # No transport retries: a timed-out write may have committed. Reconciliation must inspect.
        imported = await asyncio.wait_for(perform_request(), timeout=_BULK_IMPORT_TOTAL_TIMEOUT_SECONDS)
        clear_supertokens_core_call_cache(user_context)
        if id_ := optional_string(imported.get("id")):
            selectors.add(id_)
        for id_ in selectors | owners:
            await assert_no_disconnected_sign_in_methods(id_, user_context)
        return imported
    except (httpx.RequestError, asyncio.TimeoutError):
        raise MigrationError(MigrationErrorReason.CORE_UNAVAILABLE, "bulk_import") from None
    finally:
        clear_supertokens_core_call_cache(user_context)


def login_method_matches_import(login_method: LoginMethod, method_import: JsonDict) -> bool:
    recipe_id = method_import.get("recipeId")
    if login_method.recipe_id != recipe_id:
        return False
    if recipe_id == "thirdparty":
        third_party_user_id = optional_string(method_import.get("thirdPartyUserId"))
        third_party_id = optional_string(method_import.get("thirdPartyId"))
        if not third_party_user_id or not third_party_id:
            return False
        return login_method.has_same_third_party_info_as(
            ThirdPartyInfo(
                third_party_user_id,
                third_party_id,
            )
        )
    if recipe_id == "passwordless":
        email = optional_string(method_import.get("email"))
        return (
            login_method.has_same_email_as(email)
            if email
            else login_method.has_same_phone_number_as(
                optional_string(method_import.get("phoneNumber"))
            )
        )
    return login_method.has_same_email_as(optional_string(method_import.get("email")))


def import_method_account_infos(method_import: JsonDict) -> List[AccountInfoInput]:
    if method_import.get("recipeId") == "thirdparty":
        third_party_user_id = optional_string(method_import.get("thirdPartyUserId"))
        third_party_id = optional_string(method_import.get("thirdPartyId"))
        email = optional_string(method_import.get("email"))
        if not third_party_user_id or not third_party_id or not email:
            raise RuntimeError("Migrated third-party login method is incomplete")
        return [
            AccountInfoInput(
                third_party=ThirdPartyInfo(
                    third_party_user_id,
                    third_party_id,
                )
            ),
            AccountInfoInput(email=email),
        ]
    email = optional_string(method_import.get("email"))
    if email:
        return [AccountInfoInput(email=email)]
    phone_number = optional_string(method_import.get("phoneNumber"))
    if phone_number:
        return [AccountInfoInput(phone_number=phone_number)]
    raise RuntimeError("Migrated login method has no account information")


def login_method_owns_import_account_info(
    user: User, login_method: LoginMethod, method_import: JsonDict
) -> bool:
    if login_method_matches_import(login_method, method_import):
        return True
    if not user.is_primary_user:
        return False

    email = optional_string(method_import.get("email"))
    if method_import.get("recipeId") == "thirdparty":
        return login_method.has_same_email_as(email)
    if method_import.get("recipeId") == "passwordless" and not email:
        return login_method.has_same_phone_number_as(
            optional_string(method_import.get("phoneNumber"))
        )
    return login_method.has_same_email_as(email)


class ImportMethodInspection(NamedTuple):
    method_import: JsonDict
    owners: List[Tuple[User, LoginMethod]]
    match: Optional[Tuple[User, LoginMethod]]
    reconciliation_match: Optional[Tuple[User, LoginMethod]]


async def inspect_import_method(
    method_import: JsonDict,
    tenant_id: str,
    user_context: UserContext,
) -> ImportMethodInspection:
    user_lists = await asyncio.gather(
        *(
            list_users_by_account_info(
                tenant_id,
                account_info,
                False,
                user_context,
            )
            for account_info in import_method_account_infos(method_import)
        )
    )
    users = {user.id: user for user_list in user_lists for user in user_list}.values()
    owners = [
        (user, login_method)
        for user in users
        for login_method in user.login_methods
        if tenant_id in login_method.tenant_ids
        and login_method_owns_import_account_info(user, login_method, method_import)
    ]
    match = next(
        (
            owner
            for owner in owners
            if login_method_matches_import(owner[1], method_import)
            and (
                method_import.get("recipeId") == "thirdparty"
                or method_import.get("recipeId") == "passwordless"
                or (method_import.get("isVerified") is True and owner[1].verified)
            )
        ),
        None,
    )
    reconciliation_match = match
    if (
        reconciliation_match is None
        and method_import.get("recipeId") == "passwordless"
        and isinstance(method_import.get("email"), str)
        and method_import.get("isVerified") is True
    ):
        reconciliation_match = next(
            (owner for owner in owners if owner[0].is_primary_user and owner[1].verified),
            None,
        )
    return ImportMethodInspection(method_import, owners, match, reconciliation_match)


async def create_missing_login_method(
    method_import: JsonDict,
    tenant_id: str,
    primary_user_id: str,
    user_context: UserContext,
) -> Tuple[RecipeUserId, bool]:
    reconciliation_context = create_derived_user_context(
        user_context, {"rowndDisableAutomaticAccountLinking": True}
    )
    if method_import.get("recipeId") == "thirdparty":
        third_party_id = optional_string(method_import.get("thirdPartyId"))
        third_party_user_id = optional_string(method_import.get("thirdPartyUserId"))
        email = optional_string(method_import.get("email"))
        if not third_party_id or not third_party_user_id or not email:
            raise RuntimeError("Migrated third-party login method is incomplete")
        await assert_sign_in_identity_not_indexed(tenant_id, third_party_id, third_party_user_id, reconciliation_context)
        result = await thirdparty_asyncio.manually_create_or_update_user(
            tenant_id=tenant_id,
            third_party_id=third_party_id,
            third_party_user_id=third_party_user_id,
            email=email,
            is_verified=bool(method_import.get("isVerified")),
            user_context=reconciliation_context,
        )
        if not isinstance(result, ManuallyCreateOrUpdateUserOkResult):
            raise RuntimeError(
                "Failed to create migrated third-party login method: %s"
                % getattr(result, "status", "ERROR")
            )
        if not result.created_new_recipe_user and not await sdk_user_id_matches_internal_target(
            result.user.id, primary_user_id, reconciliation_context
        ):
            raise RuntimeError(
                "Migrated third-party login method belongs to another SuperTokens user"
            )
        return result.recipe_user_id, result.created_new_recipe_user

    if method_import.get("recipeId") == "passwordless":
        email = optional_string(method_import.get("email"))
        phone_number = optional_string(method_import.get("phoneNumber"))
        result = await passwordless_asyncio.signinup(
            tenant_id,
            email,
            phone_number,
            None,
            reconciliation_context,
        )
        if not result.created_new_recipe_user and not await sdk_user_id_matches_internal_target(
            result.user.id, primary_user_id, reconciliation_context
        ):
            raise RuntimeError(
                "Migrated passwordless login method belongs to another SuperTokens user"
            )
        return result.recipe_user_id, result.created_new_recipe_user

    raise RuntimeError(
        "Cannot reconcile unsupported login method: %s" % method_import.get("recipeId")
    )


async def resolve_supertokens_user_id(user_id: str, user_context: UserContext) -> str:
    mapping = await get_user_id_mapping(user_id, "EXTERNAL", user_context)
    return mapping.supertokens_user_id if isinstance(mapping, GetUserIdMappingOkResult) else user_id


async def freshly_resolve_sdk_user_id_to_internal(
    sdk_user_id: str, user_context: UserContext
) -> str:
    clear_supertokens_core_call_cache(user_context)
    return await resolve_supertokens_user_id(sdk_user_id, user_context)


async def sdk_user_id_matches_internal_target(
    sdk_user_id: str, expected_internal_user_id: str, user_context: UserContext
) -> bool:
    if sdk_user_id == expected_internal_user_id:
        return True
    resolved_sdk_user_id = await freshly_resolve_sdk_user_id_to_internal(sdk_user_id, user_context)
    return resolved_sdk_user_id == expected_internal_user_id


async def assert_user_is_not_mapped_to_another_rownd_user(
    supertokens_user_id: str,
    rownd_user_id: str,
    user_context: UserContext,
) -> None:
    mapping = await get_user_id_mapping(supertokens_user_id, "SUPERTOKENS", user_context)
    if isinstance(mapping, GetUserIdMappingOkResult) and mapping.external_user_id != rownd_user_id:
        raise RuntimeError("A migrated login method is already mapped to another Rownd user")


async def assert_rownd_user_id_can_be_mapped(
    supertokens_user_id: str,
    rownd_user_id: str,
    user_context: UserContext,
) -> bool:
    external_mapping = await get_user_id_mapping(rownd_user_id, "EXTERNAL", user_context)
    if isinstance(external_mapping, GetUserIdMappingOkResult):
        if not await sdk_user_id_matches_internal_target(
            external_mapping.supertokens_user_id, supertokens_user_id, user_context
        ):
            raise RuntimeError("The Rownd user ID is already mapped to another SuperTokens user")
        return True

    internal_mapping = await get_user_id_mapping(supertokens_user_id, "SUPERTOKENS", user_context)
    if isinstance(internal_mapping, GetUserIdMappingOkResult):
        if internal_mapping.external_user_id != rownd_user_id:
            raise RuntimeError("The SuperTokens user is already mapped to another external user ID")
        return True
    return False


async def ensure_primary_user(
    user: User,
    login_method: LoginMethod,
    supertokens_user_id: str,
    user_context: UserContext,
) -> str:
    if user.is_primary_user:
        return supertokens_user_id
    result = await accountlinking_asyncio.create_primary_user(
        login_method.recipe_user_id,
        user_context,
    )
    if isinstance(result, CreatePrimaryUserOkResult):
        return supertokens_user_id
    if isinstance(result, CreatePrimaryUserRecipeUserIdAlreadyLinkedError):
        if await sdk_user_id_matches_internal_target(
            result.primary_user_id, supertokens_user_id, user_context
        ):
            return supertokens_user_id
        raise RuntimeError("A migrated login method belongs to a different primary user")
    raise RuntimeError("A migrated login method belongs to a different primary user")


async def create_unforced_rownd_user_id_mapping(
    supertokens_user_id: str,
    rownd_user_id: str,
    user_context: UserContext,
) -> bool:
    try:
        mapping_result = await create_user_id_mapping(
            supertokens_user_id,
            rownd_user_id,
            force=False,
            user_context=user_context,
        )
    except KeyError as error:
        if error.args != ("does_external_user_id_exist",):
            raise
        clear_supertokens_core_call_cache(user_context)
        existing = await get_user_id_mapping(rownd_user_id, "EXTERNAL", user_context)
        if isinstance(
            existing, GetUserIdMappingOkResult
        ) and await sdk_user_id_matches_internal_target(
            existing.supertokens_user_id, supertokens_user_id, user_context
        ):
            return False
        raise
    if isinstance(mapping_result, CreateUserIdMappingOkResult):
        return True
    clear_supertokens_core_call_cache(user_context)
    existing = await get_user_id_mapping(rownd_user_id, "EXTERNAL", user_context)
    if isinstance(existing, GetUserIdMappingOkResult) and await sdk_user_id_matches_internal_target(
        existing.supertokens_user_id, supertokens_user_id, user_context
    ):
        return False
    raise RuntimeError(
        "Failed to map migrated Rownd user ID: %s" % getattr(mapping_result, "status", "ERROR")
    )


async def _read_mapping_postcondition(
    supertokens_user_id: str,
    rownd_user_id: str,
    user_context: UserContext,
) -> Literal["ABSENT", "EXACT", "CONFLICT"]:
    clear_supertokens_core_call_cache(user_context)
    external, internal = await asyncio.gather(
        get_user_id_mapping(rownd_user_id, "EXTERNAL", user_context),
        get_user_id_mapping(supertokens_user_id, "SUPERTOKENS", user_context),
    )
    external_ok = isinstance(external, GetUserIdMappingOkResult)
    internal_ok = isinstance(internal, GetUserIdMappingOkResult)
    if not external_ok and not internal_ok:
        return "ABSENT"
    if (
        external_ok
        and external.external_user_id == rownd_user_id
        and external.supertokens_user_id == supertokens_user_id
        and internal_ok
        and internal.external_user_id == rownd_user_id
        and internal.supertokens_user_id == supertokens_user_id
    ):
        return "EXACT"
    return "CONFLICT"


async def _create_rownd_user_id_mapping(
    source: FreshMigrationSource,
    target: PinnedMigrationTarget,
    user_context: UserContext,
    read_fresh_source: Callable[[], Awaitable[Optional[FreshMigrationSource]]],
) -> bool:
    async def preflight() -> Tuple[FreshMigrationSource, bool]:
        fresh = await read_fresh_source()
        if fresh is None:
            raise MigrationError(
                MigrationErrorReason.ROWND_USER_NOT_FOUND, "rownd_profile_fetch"
            )
        assert_source_authority(fresh)
        if fresh.snapshot != source.snapshot:
            raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "mapping")
        snapshot = await read_fresh_migration_snapshot(
            fresh.snapshot, user_context, target
        )
        external = snapshot.mapping.external_lookup
        internal = snapshot.mapping.internal_lookups.get(target.user_id)
        if (
            external is not None and external.supertokens_user_id != target.user_id
        ) or (
            internal is not None and internal.external_user_id != fresh.snapshot.rownd_user_id
        ):
            raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "mapping")
        disposition = classify_migration_snapshot(snapshot, target)
        if disposition.status is MigrationDispositionStatus.BLOCKED:
            raise MigrationError(
                disposition.reason or MigrationErrorReason.MIGRATION_STATE_INVALID,
                "mapping",
            )
        exact = (
            external is not None
            and external.external_user_id == fresh.snapshot.rownd_user_id
            and external.supertokens_user_id == target.user_id
            and internal is not None
            and internal.external_user_id == fresh.snapshot.rownd_user_id
            and internal.supertokens_user_id == target.user_id
        )
        if exact:
            return fresh, True
        expected_mutation = MigrationMutation("CREATE_MAPPING", target_user_id=target.user_id)
        if (
            disposition.status is not MigrationDispositionStatus.REPAIRABLE
            or expected_mutation not in disposition.mutations
        ):
            raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "mapping")
        return fresh, False

    initial_source, mapping_exists = await preflight()
    if mapping_exists:
        return False

    try:
        result = await create_user_id_mapping(
            target.user_id,
            initial_source.snapshot.rownd_user_id,
            force=False,
            user_context=user_context,
        )
    except Exception as error:
        postcondition = await _read_mapping_postcondition(
            target.user_id, initial_source.snapshot.rownd_user_id, user_context
        )
        if postcondition == "EXACT":
            return True
        if postcondition == "CONFLICT":
            raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "mapping", error) from error
        if _is_non_auth_mapping_rejection(error):
            _, mapping_exists = await preflight()
            if mapping_exists:
                return False
            raise MigrationError(
                MigrationErrorReason.CORE_CAPABILITY_REQUIRED, "mapping", error
            ) from error
        raise

    if isinstance(result, (CreateUserIdMappingOkResult, UserIdMappingAlreadyExistsError)):
        postcondition = await _read_mapping_postcondition(
            target.user_id, initial_source.snapshot.rownd_user_id, user_context
        )
        if postcondition != "EXACT":
            raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "mapping")
        return isinstance(result, CreateUserIdMappingOkResult)

    postcondition = await _read_mapping_postcondition(
        target.user_id, initial_source.snapshot.rownd_user_id, user_context
    )
    if postcondition == "EXACT":
        return True
    if postcondition == "CONFLICT":
        raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "mapping")
    raise RuntimeError(
        "Failed to map migrated Rownd user ID: %s" % getattr(result, "status", "ERROR")
    )


def _import_method_matches_expected_identity(
    method_import: JsonDict, identity: ExpectedIdentity
) -> bool:
    if identity.recipe_id == "thirdparty":
        return (
            method_import.get("recipeId") == "thirdparty"
            and method_import.get("thirdPartyId") == identity.provider_id
            and method_import.get("thirdPartyUserId") == identity.provider_user_id
        )
    return method_import.get("recipeId") == "passwordless" and (
        normalize_email(cast(str, method_import.get("email", ""))) == identity.identifier
        if identity.identifier_type == "email"
        else method_import.get("phoneNumber") == core_phone_number(cast(str, identity.identifier))
    )


def _build_online_migration_import(source: FreshMigrationSource) -> JsonDict:
    tenant_id = source.snapshot.tenant_id if source.snapshot.tenant_id != PUBLIC_TENANT_ID else None
    # The offline mapper preserves raw IDs; online imports must match the inspected identities.
    data = dict(as_json_dict(source.rownd_user.get("data")))
    for identity in source.snapshot.expected_identities:
        if identity.recipe_id == "thirdparty":
            data["%s_id" % identity.provider_id] = identity.provider_user_id
        elif identity.identifier_type == "phone":
            data["phone_number"] = identity.identifier
        elif identity.identifier_type == "email":
            data["email"] = identity.identifier
    mapped = rownd_compatibility.map_rownd_user_to_supertokens(
        {**source.rownd_user, "data": data}, tenant_id, migration_complete=False
    )
    mapped_methods = as_json_list(mapped.get("loginMethods"))
    login_methods = [
        method
        for method in mapped_methods
        if any(
            _import_method_matches_expected_identity(method, identity)
            for identity in source.snapshot.expected_identities
        )
    ]
    for method in login_methods:
        identity = next(
            identity for identity in source.snapshot.expected_identities
            if _import_method_matches_expected_identity(method, identity)
        )
        method["isVerified"] = identity.recipe_id == "passwordless" and identity.verified
    if not login_methods and not source.snapshot.expected_identities:
        bridge_user = {
            **source.rownd_user,
            "data": {"user_id": source.snapshot.rownd_user_id},
            "verified_data": {},
        }
        login_methods = as_json_list(
            rownd_compatibility.map_rownd_user_to_supertokens(
                cast(JsonDict, bridge_user), tenant_id, migration_complete=False
            ).get("loginMethods")
        )
    if login_methods:
        login_methods[0]["isPrimary"] = True
    return cast(
        JsonDict,
        {
            "externalUserId": source.snapshot.rownd_user_id,
            "loginMethods": login_methods,
            "userMetadata": rownd_compatibility.build_rownd_user_metadata(
                source.rownd_user, migration_complete=False
            ),
        },
    )


async def _apply_to_fresh_migration_method(
    recipe_user_id: str,
    target_user_id: str,
    user_context: UserContext,
    mutate: Callable[[RecipeUserId], Awaitable[Any]],
    permitted_unlinked_owner: Optional[IdentityOwner] = None,
    expected_identity: Optional[ExpectedIdentity] = None,
    expected_tenant_id: Optional[str] = None,
    expected_rownd_user_id: Optional[str] = None,
    expected_owner: Optional[IdentityOwner] = None,
) -> Any:
    clear_supertokens_core_call_cache(user_context)
    user = await get_user(recipe_user_id, user_context)
    method = next(
        (
            candidate
            for candidate in (user.login_methods if user else [])
            if candidate.recipe_user_id.get_as_string() == recipe_user_id
        ),
        None,
    )
    if user is None or method is None:
        raise MigrationError(MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link")
    if expected_identity is not None and not _migration_method_matches_identity(method, expected_identity):
        raise MigrationError(MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link")
    immutable_owner = expected_owner or permitted_unlinked_owner
    if immutable_owner is not None and (
        (immutable_owner.time_joined is not None and method.time_joined != immutable_owner.time_joined)
        or (immutable_owner.internal_recipe_user_id is not None and
            await resolve_supertokens_user_id(recipe_user_id, user_context) != immutable_owner.internal_recipe_user_id)
    ):
        raise MigrationError(MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link")
    current_primary_user_id = await resolve_supertokens_user_id(user.id, user_context)
    if permitted_unlinked_owner is not None:
        normalized_identifier = (
            "%s:%s" % (expected_identity.provider_id, expected_identity.provider_user_id)
            if expected_identity is not None and expected_identity.recipe_id == "thirdparty"
            else expected_identity.identifier if expected_identity is not None else None
        )
        mapping = await get_user_id_mapping(
            current_primary_user_id, "SUPERTOKENS", user_context
        )
        if (
            expected_identity is None
            or permitted_unlinked_owner.recipe_user_id != recipe_user_id
            or permitted_unlinked_owner.identity_key != expected_identity.key
            or permitted_unlinked_owner.recipe_id != expected_identity.recipe_id
            or permitted_unlinked_owner.normalized_identifier != normalized_identifier
            or not _migration_method_matches_identity(method, expected_identity)
            or method.verified != permitted_unlinked_owner.verified
            or permitted_unlinked_owner.is_primary_user
            or user.is_primary_user
            or current_primary_user_id != permitted_unlinked_owner.primary_user_id
            or isinstance(mapping, GetUserIdMappingOkResult)
            or (
                expected_tenant_id is not None
                and expected_tenant_id not in method.tenant_ids
            )
        ):
            raise MigrationError(
                MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link"
            )
        metadata = validate_migration_metadata(
            await get_raw_user_metadata(current_primary_user_id, user_context),
            expected_tenant_id or "public",
        )
        if not metadata.valid:
            raise MigrationError(MigrationErrorReason.MIGRATION_STATE_INVALID, "account_link")
        original_rownd_user_id = (
            metadata.value.original_rownd_user_id if metadata.value is not None else None
        )
        if (
            original_rownd_user_id is not None
            and original_rownd_user_id != expected_rownd_user_id
        ):
            raise MigrationError(
                MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link"
            )
        if (
            not (
                expected_identity.verified
                and (expected_identity.recipe_id == "thirdparty" or method.verified)
            )
            and (
                expected_rownd_user_id is None
                or original_rownd_user_id != expected_rownd_user_id
            )
        ):
            raise MigrationError(
                MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link"
            )
    elif current_primary_user_id != target_user_id:
        raise MigrationError(MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link")
    return await mutate(method.recipe_user_id)


async def _assert_fresh_link_target_authority(
    source: RowndIdentitySnapshot,
    pinned_target: PinnedMigrationTarget,
    user_context: UserContext,
) -> None:
    clear_supertokens_core_call_cache(user_context)
    target_user = await get_user(pinned_target.user_id, user_context)
    if target_user is None:
        raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "account_link")
    if await resolve_supertokens_user_id(target_user.id, user_context) != pinned_target.user_id:
        raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "account_link")

    external = await get_user_id_mapping(source.rownd_user_id, "EXTERNAL", user_context)
    internal = await get_user_id_mapping(pinned_target.user_id, "SUPERTOKENS", user_context)
    external_ok = isinstance(external, GetUserIdMappingOkResult)
    internal_ok = isinstance(internal, GetUserIdMappingOkResult)
    exact_external = (
        external_ok
        and external.external_user_id == source.rownd_user_id
        and external.supertokens_user_id == pinned_target.user_id
    )
    exact_internal = (
        internal_ok
        and internal.external_user_id == source.rownd_user_id
        and internal.supertokens_user_id == pinned_target.user_id
    )
    if pinned_target.user_id != source.rownd_user_id:
        valid_mapping = exact_external and exact_internal
    else:
        valid_mapping = (not external_ok and not internal_ok) or (
            exact_external and exact_internal
        )
    if not valid_mapping:
        raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "account_link")


async def _link_fresh_migration_method(
    recipe_user_id: str,
    identity: ExpectedIdentity,
    owner: IdentityOwner,
    source: FreshMigrationSource,
    pinned_target: PinnedMigrationTarget,
    user_context: UserContext,
    read_fresh_source: Callable[[], Awaitable[Optional[FreshMigrationSource]]],
) -> Tuple[Optional[Any], Optional[FreshMigrationSource]]:
    async def link(method_recipe_user_id: RecipeUserId) -> Any:
        latest_source = await read_fresh_source()
        if latest_source is None:
            raise MigrationError(
                MigrationErrorReason.ROWND_USER_NOT_FOUND, "rownd_profile_fetch"
            )
        if latest_source.snapshot != source.snapshot:
            raise _MigrationSourceChanged(latest_source)
        await _assert_fresh_link_target_authority(
            latest_source.snapshot, pinned_target, user_context
        )
        return await _apply_to_fresh_migration_method(
            recipe_user_id,
            pinned_target.user_id,
            user_context,
            lambda fresh_recipe_user_id: accountlinking_asyncio.link_accounts(
                fresh_recipe_user_id, pinned_target.user_id, user_context
            ),
            owner,
            identity,
            latest_source.snapshot.tenant_id,
            latest_source.snapshot.rownd_user_id,
        )

    try:
        result = await _apply_to_fresh_migration_method(
            recipe_user_id,
            pinned_target.user_id,
            user_context,
            link,
            owner,
            identity,
            source.snapshot.tenant_id,
            source.snapshot.rownd_user_id,
        )
        if isinstance(result, LinkAccountsRecipeUserIdAlreadyLinkedError):
            latest_source = await read_fresh_source()
            if latest_source is None:
                raise MigrationError(
                    MigrationErrorReason.ROWND_USER_NOT_FOUND, "rownd_profile_fetch"
                )
            if latest_source.snapshot != source.snapshot:
                return None, latest_source
            await _assert_fresh_link_target_authority(
                latest_source.snapshot, pinned_target, user_context
            )
            clear_supertokens_core_call_cache(user_context)
            linked_user = await get_user(recipe_user_id, user_context)
            linked_method = next(
                (
                    method
                    for method in (linked_user.login_methods if linked_user else [])
                    if method.recipe_user_id.get_as_string() == recipe_user_id
                    and _migration_method_matches_identity(method, identity)
                    and source.snapshot.tenant_id in method.tenant_ids
                ),
                None,
            )
            if (
                linked_user is None
                or linked_method is None
                or not linked_user.is_primary_user
                or await resolve_supertokens_user_id(linked_user.id, user_context)
                != pinned_target.user_id
            ):
                raise MigrationError(
                    MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link"
                )
            linked_metadata = validate_migration_metadata(
                await get_raw_user_metadata(pinned_target.user_id, user_context),
                latest_source.snapshot.tenant_id,
            )
            if (
                not linked_metadata.valid
                or linked_metadata.value is None
                or (
                    linked_metadata.value.original_rownd_user_id is not None
                    and linked_metadata.value.original_rownd_user_id
                    != latest_source.snapshot.rownd_user_id
                )
            ):
                raise MigrationError(
                    MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link"
                )
        return result, None
    except _MigrationSourceChanged as changed:
        return None, changed.source


async def _verify_migration_email(
    recipe_user_id: RecipeUserId,
    email: str,
    tenant_id: str,
    user_context: UserContext,
) -> None:
    token_result = await emailverification_asyncio.create_email_verification_token(
        tenant_id, recipe_user_id, email, user_context
    )
    token = getattr(token_result, "token", None)
    if getattr(token_result, "status", None) != "OK" or not isinstance(token, str):
        raise RuntimeError("Failed to create migration verification token")
    result = await emailverification_asyncio.verify_email_using_token(
        tenant_id, token, False, user_context
    )
    if getattr(result, "status", None) != "OK":
        raise RuntimeError("Failed to verify migrated email")


async def apply_migration_repairs(
    disposition: MigrationDisposition,
    source: FreshMigrationSource,
    pinned_target: Optional[PinnedMigrationTarget],
    supertokens_config: SupertokensConfig,
    user_context: UserContext,
    read_fresh_source: Callable[[], Awaitable[Optional[FreshMigrationSource]]],
    migration_state: Optional[JsonDict] = None,
) -> Optional[FreshMigrationSource]:
    async def read_guarded_disposition(
        mutation: MigrationMutation,
    ) -> Tuple[FreshMigrationSource, Optional[MigrationSnapshot], bool]:
        fresh = await read_fresh_source()
        if fresh is None:
            raise MigrationError(
                MigrationErrorReason.ROWND_USER_NOT_FOUND, "rownd_profile_fetch"
            )
        assert_source_authority(fresh)
        if fresh.snapshot != source.snapshot:
            return fresh, None, False
        snapshot = await read_fresh_migration_snapshot(fresh.snapshot, user_context, pinned_target)
        current = classify_migration_snapshot(snapshot, pinned_target)
        if current.status is MigrationDispositionStatus.BLOCKED:
            if migration_state is not None:
                migration_state.pop("blocked_identity_type", None)
                if current.target is not None:
                    migration_state["target_source"] = current.target.source.value
                else:
                    migration_state.pop("target_source", None)
                if current.blocked_identity_type is not None:
                    migration_state["blocked_identity_type"] = current.blocked_identity_type
            raise MigrationError(
                current.reason or MigrationErrorReason.MIGRATION_STATE_INVALID,
                "state_inspect",
            )
        return (
            fresh,
            snapshot,
            (
                current.status is MigrationDispositionStatus.REPAIRABLE
                and mutation in current.mutations
            ),
        )

    for mutation in disposition.mutations:
        fresh, snapshot, should_apply = await read_guarded_disposition(mutation)
        if fresh.snapshot != source.snapshot:
            return fresh
        if snapshot is None:
            raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")
        if not should_apply:
            continue
        await assert_source_not_superseded(fresh.snapshot.rownd_user_id, user_context)

        if mutation.type == "IMPORT_USER":
            await import_user(
                _build_online_migration_import(fresh), supertokens_config, user_context
            )
            clear_supertokens_core_call_cache(user_context)
            continue
        if pinned_target is None:
            raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")
        target_user_id = pinned_target.user_id
        if mutation.type == "CREATE_MAPPING":
            await _create_rownd_user_id_mapping(
                fresh,
                pinned_target,
                user_context,
                read_fresh_source,
            )
            await repair_provider_lifecycle(fresh, pinned_target, user_context, read_fresh_source)
            continue
        if mutation.type == "MAKE_PRIMARY":
            user = await get_user(cast(str, mutation.target_user_id), user_context)
            if user is None or not user.login_methods:
                raise RuntimeError("Migration target has no login method")
            await ensure_primary_user(
                user,
                user.login_methods[0],
                cast(str, mutation.target_user_id),
                user_context,
            )
            clear_supertokens_core_call_cache(user_context)
            continue
        if mutation.type == "CREATE_IDENTITY":
            identity = cast(ExpectedIdentity, mutation.identity)
            method_import = next(
                (
                    method
                    for method in as_json_list(
                        _build_online_migration_import(fresh).get("loginMethods")
                    )
                    if _import_method_matches_expected_identity(method, identity)
                ),
                None,
            )
            if method_import is None:
                raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "account_link")
            if identity.recipe_id == "thirdparty" or not identity.verified:
                # Import never updates a raced owner or verifies an unproven contact. Its
                # atomic provenance write also permits recovery after an interrupted link.
                introduction_metadata = await checkpoint_introduction(
                    fresh, target_user_id, identity, user_context
                ) if identity.recipe_id == "thirdparty" else {}
                imported = await import_user(
                    {
                        "loginMethods": [{k: v for k, v in method_import.items() if k != "isPrimary"}],
                        "userMetadata": {"original_rownd_user": fresh.rownd_user, **introduction_metadata},
                    },
                    supertokens_config,
                    user_context,
                )
                imported_id = imported.get("id")
                if not isinstance(imported_id, str) or not imported_id:
                    raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "account_link")
                recipe_user_id = RecipeUserId(imported_id)
            else:
                recipe_user_id, _ = await create_missing_login_method(
                    method_import, fresh.snapshot.tenant_id, target_user_id, user_context
                )
            clear_supertokens_core_call_cache(user_context)
            created_user = await get_user(recipe_user_id.get_as_string(), user_context)
            if created_user is None:
                raise RuntimeError("Created migrated login method was not found")
            if identity.recipe_id == "thirdparty":
                created_method = next((method for method in created_user.login_methods
                    if method.recipe_user_id.get_as_string() == recipe_user_id.get_as_string()
                    and _migration_method_matches_identity(method, identity)), None)
                if created_method is None:
                    raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "account_link")
                await confirm_introduction(introduction_metadata, created_method, user_context)
            if not await sdk_user_id_matches_internal_target(
                created_user.id, target_user_id, user_context
            ):
                before_link_source = await read_fresh_source()
                if before_link_source is None:
                    raise MigrationError(
                        MigrationErrorReason.ROWND_USER_NOT_FOUND, "rownd_profile_fetch"
                    )
                if before_link_source.snapshot != fresh.snapshot:
                    return before_link_source
                before_link = await read_fresh_migration_snapshot(
                    before_link_source.snapshot, user_context, pinned_target
                )
                created_owner = next(
                    (
                        owner
                        for owner in before_link.owners
                        if owner.identity_key == identity.key
                        and owner.recipe_user_id == recipe_user_id.get_as_string()
                    ),
                    None,
                )
                if (
                    created_owner is None
                    or created_owner.is_primary_user
                    or before_link.mapping.internal_lookups.get(created_owner.primary_user_id)
                    is not None
                ):
                    raise MigrationError(
                        MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER,
                        "account_link",
                    )
                link_result, changed_source = await _link_fresh_migration_method(
                    recipe_user_id.get_as_string(),
                    identity,
                    created_owner,
                    before_link_source,
                    pinned_target,
                    user_context,
                    read_fresh_source,
                )
                if changed_source is not None:
                    return changed_source
                already_linked = isinstance(
                    link_result, LinkAccountsRecipeUserIdAlreadyLinkedError
                )
                if not isinstance(link_result, LinkAccountsOkResult) and not already_linked:
                    raise RuntimeError(
                        "Failed to link created migration identity: %s"
                        % getattr(link_result, "status", "ERROR")
                    )
                clear_supertokens_core_call_cache(user_context)
            continue
        if mutation.type == "LINK_IDENTITY":
            owner = next(
                (
                    candidate
                    for candidate in snapshot.owners
                    if candidate.recipe_user_id == mutation.recipe_user_id
                ),
                None,
            )
            if owner is None or owner.is_primary_user:
                raise MigrationError(
                    MigrationErrorReason.PRIMARY_ACCOUNT_MERGE_REQUIRED,
                    "account_link",
                )
            identity = next(
                (
                    candidate
                    for candidate in fresh.snapshot.expected_identities
                    if candidate.key == owner.identity_key
                ),
                None,
            )
            if identity is None:
                raise MigrationError(
                    MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "account_link"
                )
            if identity.recipe_id == "thirdparty":
                await checkpoint_introduction(fresh, target_user_id, identity, user_context, owner.recipe_user_id)
            result, changed_source = await _link_fresh_migration_method(
                cast(str, mutation.recipe_user_id),
                identity,
                owner,
                fresh,
                pinned_target,
                user_context,
                read_fresh_source,
            )
            if changed_source is not None:
                return changed_source
            if not isinstance(
                result, (LinkAccountsOkResult, LinkAccountsRecipeUserIdAlreadyLinkedError)
            ):
                raise RuntimeError(
                    "Failed to link migrated login method: %s" % getattr(result, "status", "ERROR")
                )
            clear_supertokens_core_call_cache(user_context)
            continue
        if mutation.type == "VERIFY_IDENTITY":
            identity_key = next(
                (
                    owner.identity_key
                    for owner in snapshot.owners
                    if owner.recipe_user_id == mutation.recipe_user_id
                ),
                None,
            )
            identity = next(
                (
                    candidate
                    for candidate in fresh.snapshot.expected_identities
                    if candidate.key == identity_key
                ),
                None,
            )
            if (
                identity is None
                or identity.recipe_id != "passwordless"
                or identity.identifier_type != "email"
                or identity.identifier is None
                or not identity.verified
            ):
                raise RuntimeError("Unsupported migration verification method")
            email_to_verify = cast(str, identity.identifier)

            async def verify(recipe_user_id: RecipeUserId) -> None:
                await _verify_migration_email(
                    recipe_user_id,
                    email_to_verify,
                    fresh.snapshot.tenant_id,
                    user_context,
                )

            await _apply_to_fresh_migration_method(
                cast(str, mutation.recipe_user_id),
                target_user_id,
                user_context,
                verify,
                expected_identity=identity,
                expected_owner=next(owner for owner in snapshot.owners if owner.recipe_user_id == mutation.recipe_user_id),
            )
            clear_supertokens_core_call_cache(user_context)
            continue

        if mutation.type == "ASSOCIATE_IDENTITY":
            owner = next(owner for owner in snapshot.owners if owner.recipe_user_id == mutation.recipe_user_id)
            if mutation.identity is not None:
                await checkpoint_introduction(fresh, target_user_id, mutation.identity, user_context,
                                              recipe=mutation.recipe_user_id, membership=True)

            async def associate(recipe_user_id: RecipeUserId) -> None:
                result = await multitenancy_asyncio.associate_user_to_tenant(
                    fresh.snapshot.tenant_id, recipe_user_id, user_context
                )
                if getattr(result, "status", None) != "OK":
                    raise MigrationError(MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER, "tenant_associate")

            await _apply_to_fresh_migration_method(
                cast(str, mutation.recipe_user_id), target_user_id, user_context, associate,
                expected_identity=mutation.identity, expected_owner=owner,
            )
            clear_supertokens_core_call_cache(user_context)
            continue

        current = classify_migration_snapshot(snapshot, pinned_target)
        if current.status is not MigrationDispositionStatus.REPAIRABLE or any(
            repair.type != "WRITE_METADATA" for repair in current.mutations
        ):
            continue
        await repair_provider_lifecycle(fresh, pinned_target, user_context, read_fresh_source)
        email = next(
            (
                identity.identifier
                for identity in fresh.snapshot.expected_identities
                if identity.recipe_id == "passwordless" and identity.identifier_type == "email"
            ),
            None,
        )
        email_owner = next(
            (
                owner
                for owner in snapshot.owners
                if email
                and owner.identity_key == "passwordless:email:%s" % email
                and owner.primary_user_id == target_user_id
                and fresh.snapshot.tenant_id in owner.tenant_ids
            ),
            None,
        )
        current_metadata = await get_raw_user_metadata(target_user_id, user_context)
        metadata_inspection = await inspect_linked_user_metadata(target_user_id, user_context)
        metadata_source_user_id = cast(
            str,
            metadata_inspection.get("rownd_metadata_source_user_id") or target_user_id,
        )
        publication_source = await read_fresh_source()
        if publication_source is None:
            raise MigrationError(
                MigrationErrorReason.ROWND_USER_NOT_FOUND, "rownd_profile_fetch"
            )
        if publication_source.snapshot != fresh.snapshot:
            return publication_source
        profile = publication_source.rownd_user
        previous_profiles = [as_json_dict(current_metadata.get("original_rownd_user"))]
        if metadata_source_user_id != target_user_id:
            source_metadata = await get_raw_user_metadata(metadata_source_user_id, user_context)
            previous_profiles.append(as_json_dict(source_metadata.get("original_rownd_user")))
        app_variants: List[str] = []
        for variant_profile in [profile, *previous_profiles]:
            variants = as_json_dict(variant_profile.get("attributes")).get("rownd:app_variants")
            if isinstance(variants, str):
                variants = [variants]
            if isinstance(variants, list):
                for variant in variants:
                    if isinstance(variant, str) and variant not in app_variants:
                        app_variants.append(variant)
        if app_variants:
            profile = {
                **profile,
                "attributes": {
                    **as_json_dict(profile.get("attributes")),
                    "rownd:app_variants": app_variants,
                },
            }
        profile_metadata = rownd_compatibility.build_rownd_user_metadata(
            profile, migration_complete=False
        )
        if metadata_source_user_id != target_user_id:
            await usermetadata_asyncio.update_user_metadata(
                metadata_source_user_id, profile_metadata, user_context
            )
        metadata = {
            **(profile_metadata if metadata_source_user_id == target_user_id else {}),
            "rownd_migration_complete": True,
            **(
                {
                    "rownd_email_recipe_user_id": email_owner.recipe_user_id,
                    "rownd_email_recipe_user_ids": {
                        **as_json_dict(current_metadata.get("rownd_email_recipe_user_ids")),
                        publication_source.snapshot.tenant_id: email_owner.recipe_user_id,
                    },
                }
                if email_owner is not None
                else {}
            ),
        }
        await usermetadata_asyncio.update_user_metadata(target_user_id, metadata, user_context)
        clear_supertokens_core_call_cache(user_context)
        completion_written = validate_migration_metadata(
            await get_raw_user_metadata(target_user_id, user_context),
            publication_source.snapshot.tenant_id,
        )
        profile_written = (
            completion_written
            if metadata_source_user_id == target_user_id
            else validate_migration_metadata(
                await get_raw_user_metadata(metadata_source_user_id, user_context),
                publication_source.snapshot.tenant_id,
            )
        )
        if (
            not completion_written.valid
            or completion_written.value is None
            or completion_written.value.legacy_complete is not True
            or not profile_written.valid
            or profile_written.value is None
            or profile_written.value.original_rownd_user_id
            != publication_source.snapshot.rownd_user_id
            or (
                email_owner is not None
                and completion_written.value.canonical_email_recipe_user_id
                != email_owner.recipe_user_id
            )
        ):
            raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "metadata_finalize")
    return None


async def read_fresh_migration_session_method(
    source: RowndIdentitySnapshot,
    target: PinnedMigrationTarget,
    user_context: UserContext,
    anonymous_auth_level: Optional[str] = None,
) -> RecipeUserId:
    clear_supertokens_core_call_cache(user_context)
    user = await get_user(target.user_id, user_context)
    if user is None:
        raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")
    if await resolve_supertokens_user_id(user.id, user_context) != target.user_id:
        raise MigrationError(MigrationErrorReason.MAPPING_CONFLICT, "state_inspect")
    email_identity = next(
        (identity for identity in source.expected_identities if identity.identifier_type == "email"),
        None,
    )
    canonical_id = None
    if email_identity is not None:
        metadata = validate_migration_metadata(
            await get_raw_user_metadata(target.user_id, user_context), source.tenant_id,
        )
        if not metadata.valid or metadata.value is None:
            raise MigrationError(MigrationErrorReason.MIGRATION_STATE_INVALID, "state_inspect")
        canonical_id = metadata.value.canonical_email_recipe_user_id
        if canonical_id is None:
            raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")
    for method in sorted(user.login_methods, key=lambda method: method.recipe_user_id.get_as_string()):
        if source.tenant_id not in method.tenant_ids:
            continue
        if anonymous_auth_level is not None and rownd_compatibility.get_third_party_info(method) != (
            anonymous_auth_level, source.rownd_user_id,
        ):
            continue
        if email_identity is not None and (
            method.recipe_user_id.get_as_string() != canonical_id
            or not _migration_method_matches_identity(method, email_identity)
        ):
            continue
        if source.expected_identities and not any(
            _migration_method_matches_identity(method, identity)
            for identity in source.expected_identities
        ):
            continue
        recipe_user_id = method.recipe_user_id.get_as_string()
        owner = await get_user(recipe_user_id, user_context)
        if (
            owner is not None
            and await resolve_supertokens_user_id(owner.id, user_context) == target.user_id
            and any(
                candidate.recipe_user_id.get_as_string() == recipe_user_id
                and source.tenant_id in candidate.tenant_ids
                and (
                    anonymous_auth_level is None
                    or rownd_compatibility.get_third_party_info(candidate)
                    == (anonymous_auth_level, source.rownd_user_id)
                )
                and (email_identity is None or _migration_method_matches_identity(candidate, email_identity))
                and (
                    not source.expected_identities
                    or any(
                        _migration_method_matches_identity(candidate, identity)
                        for identity in source.expected_identities
                    )
                )
                for candidate in owner.login_methods
            )
        ):
            return method.recipe_user_id
    raise MigrationError(MigrationErrorReason.MIGRATION_INCOMPLETE, "state_inspect")


async def reconcile_rownd_user_with_existing_login_methods(
    user_import: JsonDict,
    tenant_id: str,
    user_context: UserContext,
) -> bool:
    external_user_id = user_import.get("externalUserId")
    if not isinstance(external_user_id, str):
        raise RuntimeError("Migrated Rownd user has no external user ID")

    clear_supertokens_core_call_cache(user_context)
    method_imports = as_json_list(user_import.get("loginMethods"))
    inspections = await asyncio.gather(
        *(inspect_import_method(method, tenant_id, user_context) for method in method_imports)
    )
    matches = [
        inspection.reconciliation_match
        for inspection in inspections
        if inspection.reconciliation_match is not None
    ]
    if not matches:
        if any(inspection.owners for inspection in inspections):
            raise RuntimeError(
                "Migrated account information is reserved by an existing SuperTokens user "
                "and cannot be safely reconciled"
            )
        return False

    third_party_matches = [
        inspection.match
        for inspection in inspections
        if inspection.method_import.get("recipeId") == "thirdparty"
        and inspection.match is not None
    ]
    target_user, target_login_method = third_party_matches[0] if third_party_matches else matches[0]
    resolved_user_ids: Dict[str, "asyncio.Task[str]"] = {}

    def resolve_user_id(user_id: str) -> "asyncio.Task[str]":
        task = resolved_user_ids.get(user_id)
        if task is None:
            task = asyncio.create_task(resolve_supertokens_user_id(user_id, user_context))
            resolved_user_ids[user_id] = task
        return task

    target_supertokens_user_id = await resolve_user_id(target_user.id)
    owner_inputs = [
        (inspection.method_import, owner, login_method)
        for inspection in inspections
        for owner, login_method in inspection.owners
    ]
    owner_ids = await asyncio.gather(*(resolve_user_id(owner.id) for _, owner, _ in owner_inputs))
    inspected_owners = [
        (*owner_input, owner_id) for owner_input, owner_id in zip(owner_inputs, owner_ids)
    ]
    foreign_owners = [
        owner_info for owner_info in inspected_owners if owner_info[3] != target_supertokens_user_id
    ]
    for owner_id in {target_supertokens_user_id, *(entry[3] for entry in foreign_owners)}:
        await assert_no_disconnected_sign_in_methods_at_internal_owner(owner_id, user_context, fresh=True)
    can_link_verified_email_owners = (
        bool(third_party_matches)
        and all(
            owner_id == target_supertokens_user_id
            for method, _, _, owner_id in inspected_owners
            if method.get("recipeId") == "thirdparty"
        )
        and all(
            method.get("recipeId") == "passwordless"
            and isinstance(method.get("email"), str)
            and method.get("isVerified") is True
            and login_method.recipe_id == "passwordless"
            and login_method.has_same_email_as(cast(str, method["email"]))
            and not owner.is_primary_user
            for method, owner, login_method, _ in foreign_owners
        )
    )
    if foreign_owners and not can_link_verified_email_owners:
        raise RuntimeError("A migrated login method belongs to a different SuperTokens user")
    for _, _, _, owner_id in foreign_owners:
        await assert_user_is_not_mapped_to_another_rownd_user(
            owner_id,
            external_user_id,
            user_context,
        )
    unsupported = next(
        (
            inspection.method_import
            for inspection in inspections
            if inspection.match is None
            and inspection.method_import.get("recipeId") == "emailpassword"
        ),
        None,
    )
    if unsupported is not None:
        raise RuntimeError("Cannot reconcile unsupported login method: emailpassword")

    clear_supertokens_core_call_cache(user_context)
    existing_mapping_matches = await assert_rownd_user_id_can_be_mapped(
        target_supertokens_user_id, external_user_id, user_context
    )
    mapping_exists = target_supertokens_user_id == external_user_id or existing_mapping_matches
    primary_user_id = await ensure_primary_user(
        target_user,
        target_login_method,
        target_supertokens_user_id,
        user_context,
    )
    foreign_recipe_user_ids = {
        login_method.recipe_user_id.get_as_string(): login_method.recipe_user_id
        for _, _, login_method, _ in foreign_owners
    }
    for recipe_user_id in foreign_recipe_user_ids.values():
        link_result = await accountlinking_asyncio.link_accounts(
            recipe_user_id,
            primary_user_id,
            user_context,
        )
        if not isinstance(link_result, LinkAccountsOkResult):
            raise RuntimeError(
                "Failed to link migrated login method: %s" % getattr(link_result, "status", "ERROR")
            )
    for inspection in inspections:
        method_import = inspection.method_import
        if inspection.match is not None:
            continue
        verified_matching_email = None
        email = optional_string(method_import.get("email"))
        if method_import.get("recipeId") == "passwordless" and email:
            verified_matching_email = next(
                (
                    method
                    for method in target_user.login_methods
                    if tenant_id in method.tenant_ids
                    and method.verified
                    and method.has_same_email_as(email)
                ),
                None,
            )
        effective_import = (
            {**method_import, "isVerified": True}
            if verified_matching_email is not None
            else method_import
        )
        recipe_user_id, _ = await create_missing_login_method(
            effective_import, tenant_id, primary_user_id, user_context
        )
        created_user = await get_user(recipe_user_id.get_as_string(), user_context)
        if created_user is None:
            raise RuntimeError("Created migrated login method was not found")
        if not await sdk_user_id_matches_internal_target(
            created_user.id, primary_user_id, user_context
        ):
            link_result = await accountlinking_asyncio.link_accounts(
                recipe_user_id, primary_user_id, user_context
            )
            already_linked = isinstance(
                link_result, LinkAccountsRecipeUserIdAlreadyLinkedError
            ) and await sdk_user_id_matches_internal_target(
                link_result.primary_user_id, primary_user_id, user_context
            )
            if not isinstance(link_result, LinkAccountsOkResult) and not already_linked:
                raise RuntimeError(
                    "Failed to link migrated login method: %s"
                    % getattr(link_result, "status", "ERROR")
                )
        if (
            effective_import.get("recipeId") == "passwordless"
            and email
            and not effective_import.get("isVerified")
        ):
            await emailverification_asyncio.unverify_email(
                recipe_user_id,
                email,
                user_context,
            )

    if not mapping_exists:
        clear_supertokens_core_call_cache(user_context)
        mapping_exists = await assert_rownd_user_id_can_be_mapped(
            primary_user_id, external_user_id, user_context
        )
        if not mapping_exists:
            await create_unforced_rownd_user_id_mapping(
                primary_user_id, external_user_id, user_context
            )
    await usermetadata_asyncio.update_user_metadata(
        primary_user_id,
        as_json_dict(user_import.get("userMetadata")),
        user_context,
    )
    return True


async def sync_imported_email_verification_state(
    recipe_user_id: RecipeUserId,
    user_id: Optional[str],
    tenant_id: str,
    user_context: UserContext,
) -> None:
    metadata = await get_user_metadata(user_id or recipe_user_id.get_as_string(), user_context)
    original = as_json_dict(metadata.get("original_rownd_user"))
    data = as_json_dict(original.get("data"))
    verified_data = as_json_dict(original.get("verified_data"))
    email = data.get("email")
    if not isinstance(email, str) or not rownd_compatibility.is_rownd_email_verified(
        verified_data.get("email"), email
    ):
        return
    try:
        token_result = await emailverification_asyncio.create_email_verification_token(
            tenant_id, recipe_user_id, email, user_context
        )
        token = getattr(token_result, "token", None)
        if isinstance(token, str):
            await emailverification_asyncio.verify_email_using_token(
                tenant_id, token, False, user_context
            )
    except Exception:
        return


async def start_pending_email_verification(
    config: RowndPluginConfig,
    session: SessionContainer,
    email: str,
    user_context: UserContext,
) -> JsonDict:
    if config.email_change.get("retirement_mode", "observe") == "guard":
        raise RowndEmailChangeError(
            "EMAIL_CHANGE_DISABLED",
            409,
            "email changes are disabled while email credential retirement guard mode is active",
        )
    user_id = session.get_user_id(user_context)
    tenant_id = session.get_tenant_id(user_context)
    user = await get_user(user_id, user_context)
    if user is None:
        raise RowndPluginError("User not found in Rownd")
    canonical = config.metadata_mode == "canonical"
    metadata_inspection = (
        await inspect_user_presentation_metadata(user.id, user_context, user, config=config)
        if canonical else await inspect_linked_user_metadata(user.id, user_context)
    )
    metadata = await get_primary_email_metadata(user, user_context, tenant_id)
    combined_metadata = cast(JsonDict, metadata_inspection["combined_metadata"])
    normalized_email = normalize_email(email)
    if not normalized_email:
        raise RowndEmailChangeError("INVALID_EMAIL", 400, "email must be a non-empty string")
    passwordless_method = find_canonical_passwordless_method(user, combined_metadata, tenant_id)
    tenant_login_methods = [
        method for method in user.login_methods if tenant_id in method.tenant_ids
    ]
    has_passwordless_method = any(
        method.recipe_id == "passwordless" for method in tenant_login_methods
    )
    initiating_login_method = next(
        (
            method
            for method in user.login_methods
            if method.recipe_user_id.get_as_string()
            == session.get_recipe_user_id(user_context).get_as_string()
            and tenant_id in method.tenant_ids
        ),
        None,
    )
    can_add_passwordless = (
        not has_passwordless_method
        and initiating_login_method is not None
        and rownd_compatibility.is_real_third_party_method(initiating_login_method)
        and all(
            rownd_compatibility.is_real_third_party_method(method)
            for method in tenant_login_methods
        )
    )
    if passwordless_method is None and not can_add_passwordless:
        raise RowndEmailChangeError(
            "CONFLICT", 409, "the account has no passwordless sign-in method"
        )
    current_email = as_json_dict(
        (
            await get_rownd_compat_user(
                user_id,
                config,
                tenant_id,
                metadata_override=combined_metadata,
                user_override=user,
                user_context=user_context,
            )
        ).get("data")
    ).get("email")
    pending = get_pending_verifications(metadata)
    def is_current_pending_email(item: JsonDict) -> bool:
        return item.get("field") == "email" and (
            not canonical or (item.get("tenantId") or PUBLIC_TENANT_ID) == tenant_id
        )

    pending_email_verifications = [item for item in pending if is_current_pending_email(item)]
    if any(item.get("status") == "COMMITTING" for item in pending_email_verifications):
        raise RowndEmailChangeError("CONFLICT", 409, "an email change is already being committed")

    async def revoke_pending_tokens() -> None:
        for verification in pending_email_verifications:
            await revoke_pending_email_verification_tokens(
                user,
                verification,
                session.get_recipe_user_id(user_context),
                user_context,
            )

    if isinstance(current_email, str) and normalize_email(current_email) == normalized_email:
        if canonical:
            await revoke_pending_tokens()
        current_passwordless_method = next(
            (
                method
                for method in user.login_methods
                if method.recipe_id == "passwordless"
                and tenant_id in method.tenant_ids
                and method.verified
                and method.email
                and normalize_email(method.email) == normalized_email
            ),
            None,
        )
        if canonical:
            pointers: JsonDict = {}
            if current_passwordless_method is not None:
                recipe_id = current_passwordless_method.recipe_user_id.get_as_string()
                await publish_verified_email_presentation_metadata(
                    user.id, normalized_email, recipe_id, tenant_id, user_context,
                )
                clear_supertokens_core_call_cache(user_context)
                metadata = await get_primary_email_metadata(user, user_context)
                pointers = verified_email_pointer_patch(metadata, recipe_id, tenant_id)
            if pending_email_verifications or current_passwordless_method is not None:
                await update_primary_user_metadata(
                    user_id,
                    {**pointers, "rownd_pending_verification": [
                        item for item in get_pending_verifications(metadata) if not is_current_pending_email(item)
                    ]},
                    user_context,
                )
            return await get_rownd_compat_user(user_id, config, tenant_id, user_context=user_context)
        decided = {
            **(
                {
                    "rownd_email_recipe_user_id": (
                        current_passwordless_method.recipe_user_id.get_as_string()
                    ),
                    "rownd_email_recipe_user_ids": {
                        # The primary's own selection, once it has one, so the race check covers it.
                        **as_json_dict((
                            metadata if "rownd_email_recipe_user_ids" in metadata
                            or "rownd_email_metadata_version" in metadata else combined_metadata
                        ).get("rownd_email_recipe_user_ids")),
                        tenant_id: current_passwordless_method.recipe_user_id.get_as_string(),
                    },
                }
                if current_passwordless_method is not None
                else {}
            ),
            "rownd_pending_verification": [
                item for item in pending if item.get("field") != "email"
            ],
        }
        updated_metadata: JsonDict = {}
        if pending_email_verifications or current_passwordless_method is not None:
            updated_metadata = await same_verified_email_patch(
                user, metadata, decided, config, user_context,
                selected=(tenant_id, current_passwordless_method.recipe_user_id.get_as_string())
                if current_passwordless_method is not None else None,
            )
        if "rownd_pending_verification" in updated_metadata:
            # Only now, so a save that leaves a concurrent change alone does not revoke its link.
            await revoke_pending_tokens()
        if updated_metadata:
            await update_primary_user_metadata(user_id, updated_metadata, user_context)
        return await get_rownd_compat_user(
            user_id,
            config,
            tenant_id,
            metadata_override={**combined_metadata, **updated_metadata},
            user_override=user,
            user_context=user_context,
        )

    await assert_email_available_for_user(normalized_email, user.id, user_context)
    purpose = "UPDATE_PASSWORDLESS" if passwordless_method else "ADD_PASSWORDLESS"
    verification_recipe_user_id = (
        passwordless_method.recipe_user_id
        if passwordless_method
        else session.get_recipe_user_id(user_context)
    )
    for verification in pending_email_verifications:
        await revoke_pending_email_verification_tokens(
            user,
            verification,
            session.get_recipe_user_id(user_context),
            user_context,
        )

    now = datetime.now(timezone.utc)
    pending_verification_id = str(uuid.uuid4())
    pending_verification: JsonDict = {
        "id": pending_verification_id,
        "field": "email",
        "value": email,
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "tenantId": tenant_id,
        "purpose": purpose,
        "initiatingSessionHandle": session.get_handle(user_context),
        "verificationRecipeUserId": verification_recipe_user_id.get_as_string(),
        "status": "PENDING",
    }
    await update_primary_user_metadata(
        user_id,
        {
            "rownd_pending_verification": [
                *[item for item in pending if not is_current_pending_email(item)],
                pending_verification,
            ],
        },
        user_context,
    )

    try:
        await emailverification_asyncio.revoke_email_verification_tokens(
            tenant_id, verification_recipe_user_id, normalized_email, user_context
        )
        await emailverification_asyncio.unverify_email(
            verification_recipe_user_id, normalized_email, user_context
        )
        result = await emailverification_asyncio.send_email_verification_email(
            tenant_id,
            user_id,
            verification_recipe_user_id,
            normalized_email,
            create_pending_email_verification_user_context(
                user_context, pending_verification_id
            ),
        )
        if getattr(result, "status", None) != "OK":
            raise RuntimeError("A fresh email verification could not be created")
    except Exception:
        with suppress(Exception):
            await emailverification_asyncio.revoke_email_verification_tokens(
                tenant_id, verification_recipe_user_id, normalized_email, user_context
            )
        await remove_pending_email_verification(user_id, pending_verification_id, user_context)
        raise
    if canonical:
        clear_supertokens_core_call_cache(user_context)
        return await get_rownd_compat_user(user_id, config, tenant_id, user_context=user_context)
    return await get_rownd_compat_user(
        user_id,
        config,
        tenant_id,
        metadata_override=combined_metadata,
        user_override=user,
        user_context=user_context,
    )


async def resolve_pending_email_verification_token(
    token: str,
    query_pending_verification_id: Optional[str],
    tenant_id: str,
    session: Optional[SessionContainer],
    user_context: UserContext,
) -> Dict[str, str]:
    if query_pending_verification_id is None:
        return {"status": "NOT_PENDING"}
    if session is None:
        return {"status": "INVALID_PENDING"}

    session_handle = session.get_handle(user_context)
    session_user_id = session.get_user_id(user_context)
    session_tenant_id = session.get_tenant_id(user_context)
    if session_tenant_id != tenant_id:
        return {"status": "INVALID_PENDING"}
    session_information = await session_asyncio.get_session_information(
        session_handle, user_context
    )
    if (
        session_information is None
        or session_information.session_handle != session_handle
        or not await sdk_user_id_matches_internal_target(
            session_user_id, session_information.user_id, user_context
        )
        or session_information.tenant_id != session_tenant_id
    ):
        return {"status": "INVALID_PENDING"}

    mapping = await get_primary_user_mapping(session_user_id, user_context)
    metadata = await get_raw_user_metadata(
        mapping.supertokens_user_id if mapping else session_user_id, user_context
    )
    pending_verification = next(
        (
            verification
            for verification in get_pending_verifications(metadata)
            if verification.get("id") == query_pending_verification_id
            and verification.get("field") == "email"
            and verification.get("status") == "PENDING"
            and verification.get("initiatingSessionHandle") == session_handle
            and (verification.get("tenantId") or PUBLIC_TENANT_ID) == tenant_id
            and verification.get("purpose") in {"UPDATE_PASSWORDLESS", "ADD_PASSWORDLESS"}
        ),
        None,
    )
    if pending_verification is None:
        return {"status": "INVALID_PENDING"}
    try:
        await assert_email_change_session_claims(session_handle, user_context)
    except RowndEmailChangeError:
        return {"status": "INVALID_PENDING"}
    return {
        "status": "OK",
        "core_token": token,
        "pending_verification_id": query_pending_verification_id,
        "user_id": session_user_id,
    }


async def validate_email_replacement_target(
    user_id: str,
    plan: JsonDict,
    user_context: UserContext,
) -> User:
    tenant = cast(str, plan.get("tenantId") or PUBLIC_TENANT_ID)
    target = cast(str, plan["targetCanonicalRecipeUserId"])
    owner = await get_user(target, user_context)
    method = (
        next(
            (item for item in owner.login_methods if item.recipe_user_id.get_as_string() == target),
            None,
        )
        if owner
        else None
    )
    if (
        owner is None
        or owner.id != user_id
        or method is None
        or method.recipe_id != "passwordless"
        or not method.verified
        or tenant not in method.tenant_ids
        or normalize_email(method.email) != normalize_email(plan["value"])
    ):
        raise RowndEmailChangeError("CONFLICT", 409, "email reconciliation target changed")
    return owner


async def reconcile_committing_email_verification(
    user_id: str,
    expected_plan: JsonDict,
    user_context: UserContext,
) -> None:
    """Resume only a persisted, validated plan; never infer cleanup from an email hint."""
    clear_supertokens_core_call_cache(user_context)
    mapping = await get_primary_user_mapping(user_id, user_context)
    metadata_id = mapping.supertokens_user_id if mapping else user_id
    metadata = await get_raw_user_metadata(metadata_id, user_context)
    tenant = cast(str, expected_plan.get("tenantId") or PUBLIC_TENANT_ID)
    parsed = parse_tenant_pending_email_verifications(metadata, tenant)
    if isinstance(parsed, EmailCredentialAuthorization):
        raise RowndEmailChangeError("CONFLICT", 409, "invalid email reconciliation state")
    plans = [item for item in parsed if isinstance(item, ParsedCommittingEmailVerification)]
    plan = next(
        (
            item
            for item in get_pending_verifications(metadata)
            if item.get("id") == expected_plan.get("id")
        ),
        None,
    )
    if len(plans) != 1 or plan is None or plan != expected_plan:
        raise RowndEmailChangeError("CONFLICT", 409, "email reconciliation state changed")
    owner = await validate_email_replacement_target(user_id, plan, user_context)
    target = cast(str, plan["targetCanonicalRecipeUserId"])
    retired = dict(plans[0].retired_methods)
    # Include credentials attached before recovery, but persist the complete set
    # before removing anything so a crash after disassociation remains recoverable.
    for method in owner.login_methods:
        method_id = method.recipe_user_id.get_as_string()
        if (
            method.recipe_id == "passwordless"
            and method.email
            and tenant in method.tenant_ids
            and method_id != target
        ):
            if method_id in retired and retired[method_id] != normalize_email(method.email):
                raise email_ownership_conflict()
            retired[method_id] = normalize_email(method.email)
    expanded = {
        **plan,
        "retiredMethods": [
            {"recipeUserId": key, "normalizedEmail": value} for key, value in retired.items()
        ],
    }
    if expanded != plan:
        await update_primary_user_metadata(
            user_id,
            {
                "rownd_pending_verification": [
                    expanded if item.get("id") == plan["id"] else item
                    for item in get_pending_verifications(metadata)
                ],
            },
            user_context,
        )
        plan = expanded
    # Validate every extant record, including zero-tenant orphans, before cleanup.
    for method_id, email in retired.items():
        old_owner = await get_user(method_id, user_context)
        if old_owner is None:
            continue
        old_method = next(
            (
                item
                for item in old_owner.login_methods
                if item.recipe_user_id.get_as_string() == method_id
            ),
            None,
        )
        if old_owner.id == user_id and old_method is None:
            # Deleting the primary recipe leaves its stable primary identity alive.
            continue
        if (
            old_owner.id != user_id
            or old_method is None
            or old_method.recipe_id != "passwordless"
            or normalize_email(old_method.email) != email
        ):
            raise email_ownership_conflict()
    canonical = get_metadata_mode() == "canonical"
    if canonical:
        await publish_verified_email_presentation_metadata(
            user_id, normalize_email(plan["value"]), target, tenant, user_context,
        )
    for email in retired.values():
        result = await passwordless_asyncio.revoke_all_codes(
            tenant,
            email=email,
            user_context=user_context,
        )
        if not isinstance(result, RevokeAllCodesOkResult):
            raise RowndEmailChangeError("CONFLICT", 409, "could not revoke replaced email codes")
    for method_id, email in retired.items():
        clear_supertokens_core_call_cache(user_context)
        old_owner = await get_user(method_id, user_context)
        if old_owner is None:
            continue
        old_method = next(
            (
                item
                for item in old_owner.login_methods
                if item.recipe_user_id.get_as_string() == method_id
            ),
            None,
        )
        if old_owner.id == user_id and old_method is None:
            continue
        if (
            old_owner.id != user_id
            or old_method is None
            or old_method.recipe_id != "passwordless"
            or normalize_email(old_method.email) != email
        ):
            raise email_ownership_conflict()
        if tenant in old_method.tenant_ids:
            result = await multitenancy_asyncio.disassociate_user_from_tenant(
                tenant,
                old_method.recipe_user_id,
                user_context,
            )
            if getattr(result, "status", None) != "OK":
                raise RowndEmailChangeError("CONFLICT", 409, "could not retire replaced email")
        clear_supertokens_core_call_cache(user_context)
        refreshed = await get_user(method_id, user_context)
        if refreshed is None:
            continue
        method = next(
            (
                item
                for item in refreshed.login_methods
                if item.recipe_user_id.get_as_string() == method_id
            ),
            None,
        )
        if refreshed.id == user_id and method is None:
            continue
        if (
            refreshed.id != user_id
            or method is None
            or method.recipe_id != "passwordless"
            or normalize_email(method.email) != email
            or tenant in method.tenant_ids
        ):
            raise email_ownership_conflict()
        if not method.tenant_ids:
            await delete_user(
                method_id, remove_all_linked_accounts=False, user_context=user_context
            )
    await session_asyncio.revoke_all_sessions_for_user(user_id, True, None, user_context)
    clear_supertokens_core_call_cache(user_context)
    final_metadata = await get_raw_user_metadata(metadata_id, user_context)
    final_parsed = parse_tenant_pending_email_verifications(final_metadata, tenant)
    if (
        isinstance(final_parsed, EmailCredentialAuthorization)
        or len(
            [item for item in final_parsed if isinstance(item, ParsedCommittingEmailVerification)]
        )
        != 1
    ):
        raise RowndEmailChangeError("CONFLICT", 409, "email reconciliation state changed")
    final_plan = next(
        (
            item
            for item in get_pending_verifications(final_metadata)
            if item.get("id") == plan["id"]
        ),
        None,
    )
    if final_plan != plan:
        raise RowndEmailChangeError("CONFLICT", 409, "email reconciliation state changed")
    owner = await validate_email_replacement_target(user_id, plan, user_context)
    if any(
        method.recipe_id == "passwordless"
        and method.email
        and tenant in method.tenant_ids
        and method.recipe_user_id.get_as_string() != target
        for method in owner.login_methods
    ):
        raise RowndEmailChangeError("CONFLICT", 409, "email retirement is incomplete")
    if canonical:
        updated = verified_email_pointer_patch(final_metadata, target, tenant)
    else:
        inspection = await inspect_linked_user_metadata(user_id, user_context)
        updated = build_verified_email_metadata(
            final_metadata, normalize_email(plan["value"]), target, tenant,
            cast(JsonDict, inspection["combined_metadata"]),
        )
    updated["rownd_pending_verification"] = [
        item
        for item in get_pending_verifications(final_metadata)
        if not (
            item.get("field") == "email" and (item.get("tenantId") or PUBLIC_TENANT_ID) == tenant
        )
    ]
    await update_primary_user_metadata(
        user_id,
        {
            key: value
            for key, value in updated.items()
            if key not in final_metadata or not json_values_equal(value, final_metadata[key])
        },
        user_context,
    )


async def complete_pending_email_verification(
    recipe_user_id: RecipeUserId,
    email: str,
    user_context: UserContext,
    tenant_id: str = PUBLIC_TENANT_ID,
    session_handle: Optional[str] = None,
    pending_verification_id: Optional[str] = None,
    pending_user_id: Optional[str] = None,
) -> Optional[Dict[str, object]]:
    if get_active_rownd_config().email_change.get("retirement_mode", "observe") == "guard":
        raise RowndEmailChangeError(
            "EMAIL_CHANGE_DISABLED",
            409,
            "email changes are disabled while email credential retirement guard mode is active",
        )
    user = await get_user(recipe_user_id.get_as_string(), user_context)
    user_id = user.id if user else recipe_user_id.get_as_string()

    def log_failure(
        step: str,
        sessions_revoked: bool,
        error: Optional[BaseException] = None,
        outcome: str = "rejected",
    ) -> None:
        _log_email_change_completion_failure(
            step, pending_verification_id, sessions_revoked, error, outcome
        )

    if pending_user_id and user_id != pending_user_id:
        log_failure("pending-owner-mismatch", False)
        if pending_verification_id:
            await remove_pending_email_verification(
                pending_user_id, pending_verification_id, user_context
            )
        raise RowndEmailChangeError(
            "CONFLICT",
            409,
            "email change session is no longer active; start the email change again",
        )
    primary_mapping = await get_primary_user_mapping(user_id, user_context)
    primary_metadata_user_id = primary_mapping.supertokens_user_id if primary_mapping else user_id
    metadata = await get_raw_user_metadata(primary_metadata_user_id, user_context)
    canonical = get_metadata_mode() == "canonical"
    pending = get_pending_verifications(metadata)
    normalized_email = normalize_email(email)
    pending_verification = next(
        (
            item
            for item in pending
            if (not pending_verification_id or item.get("id") == pending_verification_id)
            and item.get("field") == "email"
            and normalize_email(cast(str, item["value"])) == normalized_email
            and (item.get("tenantId") or PUBLIC_TENANT_ID) == tenant_id
            and (
                not item.get("verificationRecipeUserId")
                or item.get("verificationRecipeUserId") == recipe_user_id.get_as_string()
            )
        ),
        None,
    )
    if not pending_verification:
        if pending_verification_id:
            log_failure("pending-verification-missing", False)
            try:
                await emailverification_asyncio.unverify_email(
                    recipe_user_id, normalized_email, user_context
                )
            finally:
                await remove_pending_email_verification(
                    user_id, pending_verification_id, user_context
                )
            raise RowndEmailChangeError(
                "CONFLICT",
                409,
                "email change session is no longer active; start the email change again",
            )
        return None

    purpose = pending_verification.get("purpose")
    if purpose != "UPDATE_PASSWORDLESS" and purpose != "ADD_PASSWORDLESS":
        log_failure("unsupported-purpose", False)
        await reject_inactive_pending_email_verification(
            user_id, pending_verification, recipe_user_id, normalized_email, user_context
        )

    initiating_session_handle = optional_string(pending_verification.get("initiatingSessionHandle"))
    pending_status = pending_verification.get("status")
    if pending_status == "COMMITTING":
        log_failure("pending-verification-committing", False)
        raise RowndEmailChangeError(
            "CONFLICT", 409, EMAIL_CHANGE_CLEANUP_INCOMPLETE_MESSAGE
        )
    if (
        (pending_status if pending_status is not None else "PENDING") != "PENDING"
        or not initiating_session_handle
        or initiating_session_handle != session_handle
    ):
        log_failure("initiating-session-mismatch", False)
        await reject_inactive_pending_email_verification(
            user_id, pending_verification, recipe_user_id, normalized_email, user_context
        )

    completion_phase = "PENDING"
    skip_pending_cleanup = False
    rollback_credential_change: Optional[Callable[[], Awaitable[None]]] = None
    initiating_session = await session_asyncio.get_session_information(
        cast(str, initiating_session_handle), user_context
    )
    if (
        initiating_session is None
        or not await sdk_user_id_matches_internal_target(
            user_id, initiating_session.user_id, user_context
        )
        or initiating_session.tenant_id != tenant_id
    ):
        log_failure("initiating-session-inactive", False)
        await reject_inactive_pending_email_verification(
            user_id, pending_verification, recipe_user_id, normalized_email, user_context
        )
    try:
        await assert_email_change_session_claims(cast(str, initiating_session_handle), user_context)
    except BaseException as error:
        log_failure("initiating-session-claims", False, error)
        raise
    initiating_recipe_user_id: Optional[RecipeUserId] = None
    step = "check-target-email-available"
    try:
        await assert_email_available_for_user(normalized_email, user_id, user_context)
        step = "load-initiating-method"
        current_user = await get_user(user_id, user_context)
        initiating_login_method = (
            next(
                iter(
                    [
                        method
                        for method in current_user.login_methods
                        if await sdk_user_id_matches_internal_target(
                            method.recipe_user_id.get_as_string(),
                            initiating_session.recipe_user_id.get_as_string(),
                            user_context,
                        )
                        and tenant_id in method.tenant_ids
                    ]
                ),
                None,
            )
            if current_user
            else None
        )
        if current_user is None or initiating_login_method is None:
            step = "initiating-method-missing"
            await reject_inactive_pending_email_verification(
                user_id, pending_verification, recipe_user_id, normalized_email, user_context
            )
        passwordless_method = find_pending_passwordless_method(
            current_user, pending_verification, tenant_id
        )
        can_add_passwordless = (
            purpose == "ADD_PASSWORDLESS"
            and all(
                rownd_compatibility.is_real_third_party_method(method)
                for method in current_user.login_methods
                if tenant_id in method.tenant_ids
            )
            and rownd_compatibility.is_real_third_party_method(initiating_login_method)
            and pending_verification.get("verificationRecipeUserId")
            == initiating_login_method.recipe_user_id.get_as_string()
        )
        if (purpose == "UPDATE_PASSWORDLESS" and passwordless_method is None) or (
            purpose == "ADD_PASSWORDLESS" and not can_add_passwordless
        ):
            step = "target-method-ineligible"
            await reject_inactive_pending_email_verification(
                user_id, pending_verification, recipe_user_id, normalized_email, user_context
            )

        async def inspect_verified_email_metadata(canonical_id: str) -> Tuple[JsonDict, JsonDict]:
            if canonical:
                target = await get_raw_user_metadata(primary_metadata_user_id, user_context)
                presentation = (
                    target if primary_metadata_user_id == user_id else
                    await get_raw_user_metadata(user_id, user_context)
                )
                # Validate the presentation before performing any credential changes.
                verified_email_presentation_patch(
                    presentation, user_id, normalized_email, canonical_id, tenant_id,
                )
                return target, {
                    **target,
                    **verified_email_pointer_patch(target, canonical_id, tenant_id),
                    "rownd_pending_verification": [
                        item for item in get_pending_verifications(target)
                        if item.get("id") != pending_verification.get("id")
                    ],
                }
            inspection = await inspect_linked_user_metadata(user_id, user_context)
            target = cast(JsonDict, inspection["primary_metadata"])
            combined = cast(JsonDict, inspection["combined_metadata"])
            mapping = await get_primary_user_mapping(user_id, user_context)
            mapped_linked_rownd_user_id = None
            # Validate raw linked snapshots too; combining can hide conflicting IDs or shapes.
            for method in current_user.login_methods:
                linked_id = method.recipe_user_id.get_as_string()
                if linked_id == primary_metadata_user_id:
                    continue
                linked_metadata = await get_raw_user_metadata(linked_id, user_context)
                build_verified_email_metadata(
                    linked_metadata,
                    normalized_email, canonical_id, tenant_id, combined,
                )
                if (
                    mapping is not None
                    and mapping.supertokens_user_id == inspection["primary_user_id"]
                    and linked_id == inspection["rownd_metadata_source_user_id"]
                    and get_original_rownd_user_id(linked_metadata) == mapping.external_user_id
                ):
                    mapped_linked_rownd_user_id = mapping.external_user_id
            return target, build_verified_email_metadata(
                target, normalized_email, canonical_id, tenant_id, combined,
                mapped_linked_rownd_user_id=mapped_linked_rownd_user_id,
            )

        # Validate the prospective profile before revoking sessions or adding credentials.
        step = "validate-prospective-metadata"
        await inspect_verified_email_metadata(recipe_user_id.get_as_string())

        completion_phase = "REVOKING_INITIATOR"
        step = "revoke-initiating-session"
        if not await session_asyncio.revoke_session(
            cast(str, initiating_session_handle), user_context
        ):
            # Another completion (or a sign-out) won the revoke, so this request
            # never held the lock and must not invalidate anyone else's session
            # or disturb pending verification state owned by a concurrent winner.
            completion_phase = "REVOKE_LOST"
            skip_pending_cleanup = True
            step = "initiating-session-already-revoked"
            raise RowndEmailChangeError(
                "CONFLICT",
                409,
                "email change session is no longer active; start the email change again",
            )
        completion_phase = "PREPARING"
        initiating_recipe_user_id = initiating_login_method.recipe_user_id
        step = "revoke-all-sessions"
        await session_asyncio.revoke_all_sessions_for_user(user_id, True, None, user_context)
        step = "reload-pending-verification"
        clear_supertokens_core_call_cache(user_context)
        committing_metadata = await get_raw_user_metadata(primary_metadata_user_id, user_context)
        tenant_pending = [
            item
            for item in get_pending_verifications(committing_metadata)
            if item.get("field") == "email"
            and (item.get("tenantId") or PUBLIC_TENANT_ID) == tenant_id
        ]
        committing_verification = next(
            (item for item in tenant_pending if item.get("id") == pending_verification.get("id")),
            None,
        )
        if (
            committing_verification is None
            or committing_verification.get("status", "PENDING") != "PENDING"
        ):
            step = "pending-verification-changed"
            skip_pending_cleanup = True
            if any(item.get("status") == "COMMITTING" for item in tenant_pending):
                initiating_recipe_user_id = None
                raise RowndEmailChangeError(
                    "CONFLICT",
                    409,
                    EMAIL_CHANGE_CLEANUP_INCOMPLETE_MESSAGE,
                )
            raise RowndEmailChangeError(
                "CONFLICT",
                409,
                "email change session is no longer active; start the email change again",
            )

        step = "passwordless-sign-in-up"
        with verified_email_change_destination(tenant_id, normalized_email):
            passwordless_user = await passwordless_asyncio.signinup(
                tenant_id,
                normalized_email,
                None,
                None,
                create_derived_user_context(
                    user_context, {"rowndDisableAutomaticAccountLinking": True}
                ),
            )
        reuses_linked_method = (
            not passwordless_user.created_new_recipe_user
            and passwordless_user.user.id == user_id
            and any(
                method.recipe_user_id.get_as_string()
                == passwordless_user.recipe_user_id.get_as_string()
                and tenant_id in method.tenant_ids
                for method in passwordless_user.user.login_methods
            )
        )
        if not passwordless_user.created_new_recipe_user and not reuses_linked_method:
            raise email_ownership_conflict()
        if passwordless_user.created_new_recipe_user:

            async def rollback_add() -> None:
                await delete_user(
                    passwordless_user.recipe_user_id.get_as_string(),
                    remove_all_linked_accounts=False,
                    user_context=user_context,
                )

            rollback_credential_change = rollback_add
            step = "check-created-target-email-available"
            await assert_email_available_for_user(
                normalized_email,
                [user_id, passwordless_user.user.id],
                user_context,
            )
            step = "ensure-primary-user"
            primary_user_id = await ensure_stable_primary_user(
                current_user, initiating_recipe_user_id, user_context
            )
            if primary_user_id != user_id:
                raise RowndEmailChangeError(
                    "CONFLICT", 409, "the account changed before email verification completed"
                )
            step = "link-accounts"
            link_result = await accountlinking_asyncio.link_accounts(
                passwordless_user.recipe_user_id, primary_user_id, user_context
            )
            if not isinstance(link_result, LinkAccountsOkResult):
                raise email_ownership_conflict()
        canonical_email_recipe_user_id = passwordless_user.recipe_user_id.get_as_string()

        if get_active_rownd_config().email_change.get("retirement_mode", "enforce") == "enforce":
            step = "validate-replacement-plan"
            linked_user = await get_user(user_id, user_context)
            if linked_user is None:
                raise email_ownership_conflict()
            plan = {
                **pending_verification,
                "status": "COMMITTING",
                "schemaVersion": 2,
                "initiatingRecipeUserId": initiating_recipe_user_id.get_as_string(),
                "targetCanonicalRecipeUserId": canonical_email_recipe_user_id,
                "retiredMethods": [
                    {
                        "recipeUserId": method.recipe_user_id.get_as_string(),
                        "normalizedEmail": normalize_email(method.email),
                    }
                    for method in linked_user.login_methods
                    if method.recipe_id == "passwordless"
                    and method.email
                    and tenant_id in method.tenant_ids
                    and method.recipe_user_id.get_as_string() != canonical_email_recipe_user_id
                ],
            }
            await validate_email_replacement_target(user_id, plan, user_context)
            target_metadata, prepared_metadata = await inspect_verified_email_metadata(
                canonical_email_recipe_user_id,
            )
            # A lost response is not proof that publication failed. Roll back only
            # when a fresh Core read confirms the unchanged pre-publication state.
            completion_phase = "COMMITTING"
            step = "publish-replacement-plan"
            try:
                await update_primary_user_metadata(
                    user_id,
                    {
                        **{
                            key: value
                            for key, value in prepared_metadata.items()
                            if key not in target_metadata or not json_values_equal(value, target_metadata[key])
                        },
                        "rownd_pending_verification": [
                            plan if item.get("id") == plan["id"] else item
                            for item in get_pending_verifications(committing_metadata)
                        ],
                    },
                    user_context,
                )
            except Exception:
                with suppress(Exception):
                    clear_supertokens_core_call_cache(user_context)
                    publication_state = await get_raw_user_metadata(
                        primary_metadata_user_id, user_context
                    )
                    if json_values_equal(publication_state, target_metadata):
                        completion_phase = "PREPARING"
                raise
            step = "reconcile-committing-verification"
            await reconcile_committing_email_verification(user_id, plan, user_context)
            return {
                "user_id": user_id,
                "recipe_user_id": passwordless_user.recipe_user_id,
                "initiating_session_handle": initiating_session_handle,
                "replace_session": True,
            }
        step = "publish-verified-email-metadata"
        await session_asyncio.revoke_all_sessions_for_user(user_id, True, None, user_context)
        target_metadata, updated_metadata = await inspect_verified_email_metadata(
            canonical_email_recipe_user_id,
        )
        previous_presentation = None
        if get_metadata_mode() == "dual-write" and primary_metadata_user_id != user_id:
            sdk_metadata = await get_raw_user_metadata(user_id, user_context)
            previous_presentation = {
                key: sdk_metadata.get(key)
                for key in ("original_rownd_user", *PRESENTATION_EMAIL_STATE_FIELDS)
            }
        # Unchanged top-level nulls are values, not metadata-patch deletion requests.
        try:
            await update_primary_user_metadata(
                user_id,
                {
                    key: value
                    for key, value in updated_metadata.items()
                    if key not in target_metadata or not json_values_equal(value, target_metadata[key])
                },
                user_context,
            )
        except Exception:
            # The mirror can fail after the primary was written. Rolling back the credential
            # would then leave the records selecting a deleted method, so roll back only
            # when a fresh read confirms the primary is unchanged.
            if previous_presentation is not None:
                completion_phase = "COMMITTING"
                with suppress(Exception):
                    if json_values_equal(
                        await reread_user_metadata(primary_metadata_user_id, user_context), target_metadata
                    ):
                        completion_phase = "PREPARING"
            raise
        if canonical:
            previous_presentation = await publish_verified_email_presentation_metadata(
                user_id, normalized_email, canonical_email_recipe_user_id, tenant_id, user_context,
            )
        completion_phase = "COMPLETED"

        async def rollback_on_session_replacement_failure() -> None:
            rollback_errors: List[Exception] = []
            operations: List[Callable[[], Awaitable[object]]] = []
            if rollback_credential_change:
                operations.append(rollback_credential_change)

            async def unverify() -> None:
                await emailverification_asyncio.unverify_email(
                    recipe_user_id, normalized_email, user_context
                )

            async def restore_metadata() -> None:
                await replace_primary_user_metadata(
                    user_id,
                    {
                        **target_metadata,
                        "rownd_pending_verification": [
                            item
                            for item in get_pending_verifications(target_metadata)
                            if item.get("id") != pending_verification.get("id")
                        ],
                    },
                    user_context,
                )
                if previous_presentation is not None and primary_metadata_user_id != user_id:
                    await usermetadata_asyncio.update_user_metadata(
                        user_id, previous_presentation, user_context,
                    )

            async def revoke_sessions() -> None:
                await session_asyncio.revoke_all_sessions_for_user(
                    user_id, True, None, user_context
                )

            operations.extend([unverify, restore_metadata, revoke_sessions])
            for operation in operations:
                try:
                    await operation()
                except Exception as rollback_error:
                    rollback_errors.append(rollback_error)
            if rollback_errors:
                log_warning(
                    get_active_rownd_config(),
                    "email_change_replacement_session_rollback_failed reconciliation_required=true",
                )
                raise RowndEmailChangeError(
                    "CONFLICT",
                    409,
                    "email change rollback failed; account reconciliation is required",
                )

        return {
            "user_id": user_id,
            "recipe_user_id": passwordless_user.recipe_user_id,
            "initiating_session_handle": initiating_session_handle,
            "replace_session": True,
            "rollback_on_session_replacement_failure": (rollback_on_session_replacement_failure),
        }
    except Exception as error:
        if completion_phase == "COMMITTING":
            log_warning(
                get_active_rownd_config(),
                f"email_change_reconciliation_required error={type(error).__name__}",
            )
            await asyncio.gather(
                session_asyncio.revoke_all_sessions_for_user(user_id, True, None, user_context),
                return_exceptions=True,
            )
            log_failure(step, True, error, "cleanup-incomplete")
            # Retired methods may already be gone, possibly including the initiating
            # one, so no identity is known to be safe to re-issue a session for.
            raise RowndEmailChangeSessionsRevokedError(
                "CONFLICT",
                409,
                EMAIL_CHANGE_CLEANUP_INCOMPLETE_MESSAGE,
                user_id=user_id,
                step=step,
                recoverable_recipe_user_id=None,
            ) from error
        if completion_phase != "COMPLETED":
            rollback_error: Optional[Exception] = None
            if rollback_credential_change:
                try:
                    await rollback_credential_change()
                except Exception as caught_rollback_error:
                    rollback_error = caught_rollback_error
            # A thrown revoke has an unknown outcome, unlike a confirmed loss.
            needs_session_cleanup = completion_phase in ("REVOKING_INITIATOR", "PREPARING")
            if needs_session_cleanup:
                await asyncio.gather(
                    session_asyncio.revoke_all_sessions_for_user(user_id, True, None, user_context),
                    return_exceptions=True,
                )
            if rollback_error is not None:
                log_warning(
                    get_active_rownd_config(),
                    "email_change_rollback_failed reconciliation_required=true",
                )
                log_failure(step, True, rollback_error, "rollback-failed")
                raise RowndEmailChangeSessionsRevokedError(
                    "CONFLICT",
                    409,
                    "email change rollback failed; account reconciliation is required",
                    user_id=user_id,
                    step=step,
                    recoverable_recipe_user_id=None,
                ) from rollback_error
            if skip_pending_cleanup:
                pending_cleanup = "skipped"
            else:
                pending_cleanup = "fulfilled"
                try:
                    await cleanup_pending_email_verification(
                        user_id,
                        pending_verification,
                        recipe_user_id,
                        normalized_email,
                        user_context,
                    )
                except Exception:
                    pending_cleanup = "rejected"
            rolled_back = "rolled-back" if rollback_credential_change else "nothing-to-roll-back"
            log_failure(
                step,
                needs_session_cleanup,
                error,
                f"{rolled_back},pending-cleanup-{pending_cleanup}",
            )
            if needs_session_cleanup:
                recoverable_recipe_user_id = (
                    initiating_recipe_user_id.get_as_string()
                    if initiating_recipe_user_id is not None
                    else None
                )
                if isinstance(error, RowndEmailChangeError):
                    raise RowndEmailChangeSessionsRevokedError(
                        error.code,
                        error.http_status,
                        str(error),
                        user_id=user_id,
                        step=step,
                        recoverable_recipe_user_id=recoverable_recipe_user_id,
                        error_code=error.error_code,
                    ) from error
                raise RowndEmailChangeSessionsRevokedError(
                    "CONFLICT",
                    500,
                    EMAIL_CHANGE_COMPLETION_FAILED_MESSAGE,
                    user_id=user_id,
                    step=step,
                    recoverable_recipe_user_id=recoverable_recipe_user_id,
                ) from error
        raise error


def get_pending_verifications(metadata: JsonDict) -> List[JsonDict]:
    return [
        item
        for item in as_json_list(metadata.get("rownd_pending_verification"))
        if all(isinstance(item.get(key), str) for key in ("id", "field", "value", "created_at"))
    ]


def normalize_email(email: object) -> str:
    return email.strip().lower() if isinstance(email, str) else ""


def _nonempty_string(value: object) -> Optional[str]:
    return value if isinstance(value, str) and bool(value.strip()) else None


def parse_tenant_pending_email_verifications(
    metadata: JsonDict, tenant_id: str
) -> Union[
    tuple[ParsedPendingEmailVerification | ParsedCommittingEmailVerification, ...],
    EmailCredentialAuthorization,
]:
    if "rownd_pending_verification" not in metadata:
        return ()
    raw_pending = metadata["rownd_pending_verification"]
    if not isinstance(raw_pending, list):
        return EmailCredentialAuthorization(
            EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
        )

    parsed: List[ParsedPendingEmailVerification | ParsedCommittingEmailVerification] = []
    for raw in raw_pending:
        if not isinstance(raw, dict):
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
            )
        raw_tenant_value = raw.get("tenantId", PUBLIC_TENANT_ID)
        raw_tenant = _nonempty_string(raw_tenant_value)
        if raw_tenant is None or raw_tenant != raw_tenant.strip():
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
            )
        if raw_tenant != tenant_id:
            continue
        field = raw.get("field")
        if field != "email":
            continue
        operation_id = _nonempty_string(raw.get("id"))
        normalized_value = _nonempty_string(raw.get("normalizedEmail"))
        legacy_value = _nonempty_string(raw.get("value"))
        value = normalized_value or legacy_value
        purpose = raw.get("purpose")
        verification_id = _nonempty_string(raw.get("verificationRecipeUserId"))
        created_at = _nonempty_string(raw.get("created_at"))
        status = raw.get("status", "PENDING")
        if (
            operation_id is None
            or value is None
            or purpose not in {"UPDATE_PASSWORDLESS", "ADD_PASSWORDLESS"}
            or verification_id is None
            or created_at is None
            or status not in {"PENDING", "COMMITTING"}
        ):
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
            )
        normalized = normalize_email(value)
        if (
            not normalized
            or (normalized_value is not None and normalized_value != normalized)
            or (
                normalized_value is not None
                and legacy_value is not None
                and normalize_email(legacy_value) != normalized_value
            )
        ):
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
            )
        if status == "PENDING":
            if not _nonempty_string(raw.get("initiatingSessionHandle")):
                return EmailCredentialAuthorization(
                    EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
                )
            parsed.append(
                ParsedPendingEmailVerification(
                    operation_id, tenant_id, normalized, cast(Any, purpose), verification_id
                )
            )
            continue

        target_id = _nonempty_string(raw.get("targetCanonicalRecipeUserId"))
        initiating_recipe_user_id = _nonempty_string(raw.get("initiatingRecipeUserId"))
        initiating_session_handle = _nonempty_string(raw.get("initiatingSessionHandle"))
        retired = raw.get("retiredMethods")
        if (
            raw.get("schemaVersion") != 2
            or target_id is None
            or initiating_recipe_user_id is None
            or initiating_session_handle is None
            or not isinstance(retired, list)
        ):
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
            )
        retired_methods: List[tuple[str, str]] = []
        for method in retired:
            if not isinstance(method, dict):
                return EmailCredentialAuthorization(
                    EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
                )
            retired_id = _nonempty_string(method.get("recipeUserId"))
            retired_email = _nonempty_string(method.get("normalizedEmail"))
            if retired_id is None or retired_email is None or normalize_email(retired_email) != retired_email:
                return EmailCredentialAuthorization(
                    EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
                )
            retired_methods.append((retired_id, retired_email))
        retired_ids = [recipe_user_id for recipe_user_id, _ in retired_methods]
        if target_id in retired_ids or len(retired_ids) != len(set(retired_ids)):
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED, EmailCredentialReason.SECURITY_METADATA
            )
        parsed.append(
            ParsedCommittingEmailVerification(
                operation_id,
                tenant_id,
                normalized,
                cast(Any, purpose),
                verification_id,
                initiating_recipe_user_id,
                initiating_session_handle,
                target_id,
                tuple(retired_methods),
            )
        )
    return tuple(parsed)


def classify_email_credential(
    user: User,
    metadata: JsonDict,
    tenant_id: str,
    email: str,
    consumed_recipe_user_id: Optional[str] = None,
) -> EmailCredentialAuthorization:
    normalized_email = normalize_email(email)
    methods = [
        method
        for method in user.login_methods
        if method.recipe_id == "passwordless"
        and tenant_id in method.tenant_ids
        and bool(method.email)
    ]
    method_ids = [method.recipe_user_id.get_as_string() for method in methods]
    if (
        not normalized_email
        or len(method_ids) != len(set(method_ids))
        or any(not normalize_email(cast(str, method.email)) for method in methods)
    ):
        return EmailCredentialAuthorization(
            EmailCredentialState.MALFORMED,
            EmailCredentialReason.CANONICAL_TOPOLOGY,
            user.id,
        )

    canonical_map_present = "rownd_email_recipe_user_ids" in metadata
    canonical_id: Optional[str]
    if canonical_map_present:
        canonical_map = metadata["rownd_email_recipe_user_ids"]
        if not isinstance(canonical_map, dict) or any(
            _nonempty_string(value) is None for value in canonical_map.values()
        ):
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED,
                EmailCredentialReason.SECURITY_METADATA,
                user.id,
            )
        raw_canonical = canonical_map.get(tenant_id)
        if raw_canonical is not None and _nonempty_string(raw_canonical) is None:
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED,
                EmailCredentialReason.SECURITY_METADATA,
                user.id,
            )
        canonical_id = cast(Optional[str], raw_canonical)
    else:
        raw_canonical = metadata.get("rownd_email_recipe_user_id")
        if raw_canonical is not None and _nonempty_string(raw_canonical) is None:
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED,
                EmailCredentialReason.SECURITY_METADATA,
                user.id,
            )
        canonical_id = cast(Optional[str], raw_canonical)

    pending = parse_tenant_pending_email_verifications(metadata, tenant_id)
    if isinstance(pending, EmailCredentialAuthorization):
        return EmailCredentialAuthorization(pending.state, pending.reason, user.id)
    committing = [item for item in pending if isinstance(item, ParsedCommittingEmailVerification)]
    if len(committing) > 1:
        return EmailCredentialAuthorization(
            EmailCredentialState.AMBIGUOUS, EmailCredentialReason.SECURITY_METADATA, user.id
        )
    methods_by_id = {
        method.recipe_user_id.get_as_string(): normalize_email(cast(str, method.email))
        for method in methods
    }
    if committing:
        plan = committing[0]
        target_method = next(
            (
                method
                for method in methods
                if method.recipe_user_id.get_as_string()
                == plan.target_canonical_recipe_user_id
            ),
            None,
        )
        expected_retired = {
            (method_id, method_email)
            for method_id, method_email in methods_by_id.items()
            if method_id != plan.target_canonical_recipe_user_id
        }
        if (
            canonical_id != plan.target_canonical_recipe_user_id
            or plan.initiating_recipe_user_id != plan.verification_recipe_user_id
            or target_method is None
            or not target_method.verified
            or methods_by_id.get(plan.target_canonical_recipe_user_id) != plan.normalized_email
            or set(plan.retired_methods) != expected_retired
        ):
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED,
                EmailCredentialReason.CANONICAL_TOPOLOGY,
                user.id,
            )
        if plan.purpose == "UPDATE_PASSWORDLESS":
            if plan.initiating_recipe_user_id not in {
                method_id for method_id, _ in plan.retired_methods
            }:
                return EmailCredentialAuthorization(
                    EmailCredentialState.MALFORMED,
                    EmailCredentialReason.CANONICAL_TOPOLOGY,
                    user.id,
                )
        else:
            initiating_method = next(
                (
                    method
                    for method in user.login_methods
                    if tenant_id in method.tenant_ids
                    and method.recipe_user_id.get_as_string() == plan.initiating_recipe_user_id
                    and method.recipe_user_id.get_as_string()
                    != plan.target_canonical_recipe_user_id
                ),
                None,
            )
            if (
                initiating_method is None
                or not rownd_compatibility.is_real_third_party_method(initiating_method)
                or len(methods) != 1
                or bool(plan.retired_methods)
            ):
                return EmailCredentialAuthorization(
                    EmailCredentialState.MALFORMED,
                    EmailCredentialReason.CANONICAL_TOPOLOGY,
                    user.id,
                )
        matching = [
            method
            for method in methods
            if normalize_email(cast(str, method.email)) == normalized_email
        ]
        if len(matching) != 1:
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED,
                EmailCredentialReason.METHOD_MISMATCH,
                user.id,
            )
        matching_id = matching[0].recipe_user_id.get_as_string()
        if consumed_recipe_user_id is not None and consumed_recipe_user_id != matching_id:
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED,
                EmailCredentialReason.METHOD_MISMATCH,
                user.id,
                matching_id,
            )
        if matching_id == plan.target_canonical_recipe_user_id:
            return EmailCredentialAuthorization(
                EmailCredentialState.TARGET_COMMITTING,
                EmailCredentialReason.COMMITTING_TARGET,
                user.id,
                matching_id,
            )
        return EmailCredentialAuthorization(
            EmailCredentialState.RETIRED,
            EmailCredentialReason.NONCANONICAL,
            user.id,
            matching_id,
        )

    if canonical_id is None:
        # Historical display preferences do not retire attached credentials.
        matching_verified = [
            method for method in methods
            if method.verified
            and normalize_email(cast(str, method.email)) == normalized_email
            and not rownd_compatibility.is_supertokens_fake_email(method.email)
            and not normalized_email.endswith("@anonymous.local")
        ]
        pending = metadata.get("rownd_pending_verification", [])
        has_retirement = not isinstance(pending, list) or any(
            isinstance(plan, dict)
            and plan.get("tenantId", PUBLIC_TENANT_ID) == tenant_id
            and (
                plan.get("status") == "COMMITTING"
                or "targetCanonicalRecipeUserId" in plan
                or "retiredMethods" in plan
            )
            for plan in pending
        )
        candidate_emails = {
            normalize_email(cast(str, method.email)) for method in methods
            if not rownd_compatibility.is_supertokens_fake_email(method.email)
        }
        original = metadata.get("original_rownd_user")
        original_data = original.get("data") if isinstance(original, dict) else None
        historical_email = original_data.get("email") if isinstance(original_data, dict) else None
        inferred = len(candidate_emails) == 1 or (
            isinstance(historical_email, str) and normalize_email(historical_email) in candidate_emails
        )
        if matching_verified and inferred and not has_retirement:
            matching_id = (
                consumed_recipe_user_id if consumed_recipe_user_id is not None
                else matching_verified[0].recipe_user_id.get_as_string()
            )
            if any(
                method.recipe_user_id.get_as_string() == matching_id
                for method in matching_verified
            ):
                return EmailCredentialAuthorization(
                    EmailCredentialState.ALLOW, EmailCredentialReason.CANONICAL,
                    user.id, matching_id,
                )
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED, EmailCredentialReason.METHOD_MISMATCH, user.id,
            )
        if not methods:
            if consumed_recipe_user_id is not None:
                return EmailCredentialAuthorization(
                    EmailCredentialState.MALFORMED,
                    EmailCredentialReason.METHOD_MISMATCH,
                    user.id,
                )
            return EmailCredentialAuthorization(
                EmailCredentialState.ALLOW,
                EmailCredentialReason.NO_OWNER,
                user.id,
            )
        if len(methods) > 1:
            return EmailCredentialAuthorization(
                EmailCredentialState.AMBIGUOUS,
                EmailCredentialReason.CANONICAL_TOPOLOGY,
                user.id,
            )
        canonical_id = method_ids[0] if method_ids else None
    if canonical_id not in method_ids:
        return EmailCredentialAuthorization(
            EmailCredentialState.MALFORMED,
            EmailCredentialReason.CANONICAL_TOPOLOGY,
            user.id,
        )
    canonical_method = next(
        method
        for method in methods
        if method.recipe_user_id.get_as_string() == canonical_id
    )
    if not canonical_method.verified:
        migration = validate_migration_metadata(metadata, tenant_id)
        if not (
            migration.valid and migration.value
            and migration.value.legacy_complete is True
            and migration.value.canonical_email_recipe_user_id == canonical_id
        ):
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED,
                EmailCredentialReason.CANONICAL_TOPOLOGY,
                user.id,
            )

    matching = [method for method in methods if normalize_email(cast(str, method.email)) == normalized_email]
    if len(matching) != 1:
        return EmailCredentialAuthorization(
            EmailCredentialState.MALFORMED,
            EmailCredentialReason.METHOD_MISMATCH,
            user.id,
        )
    matching_id = matching[0].recipe_user_id.get_as_string()
    if consumed_recipe_user_id is not None and consumed_recipe_user_id != matching_id:
        return EmailCredentialAuthorization(
            EmailCredentialState.MALFORMED,
            EmailCredentialReason.METHOD_MISMATCH,
            user.id,
            matching_id,
        )
    if matching_id == canonical_id:
        return EmailCredentialAuthorization(
            EmailCredentialState.ALLOW,
            EmailCredentialReason.CANONICAL,
            user.id,
            matching_id,
        )
    return EmailCredentialAuthorization(
        EmailCredentialState.RETIRED,
        EmailCredentialReason.NONCANONICAL,
        user.id,
        matching_id,
    )


def _has_passwordless_email(user: User, tenant_id: str, email: str) -> bool:
    return any(
        method.recipe_id == "passwordless" and tenant_id in method.tenant_ids and method.has_same_email_as(email)
        for method in user.login_methods
    )


async def inspect_passwordless_authentication_candidates(
    tenant_id: str, email: str, user_context: UserContext,
) -> dict[str, PolicyPresence]:
    normalized = normalize_email(email)
    if not normalized:
        return {}
    # Match the SDK's pre-auth lookup so it can reuse this request's Core result.
    users = await list_users_by_account_info(tenant_id, AccountInfoInput(email=normalized), True, user_context)
    candidates: dict[str, PolicyPresence] = {}
    for user in users:
        if _has_passwordless_email(user, tenant_id, normalized):
            candidates[user.id] = await inspect_linked_user_metadata(user.id, user_context, user)
    return candidates


async def authorize_passwordless_email(
    tenant_id: str,
    email: str,
    user_context: UserContext,
    consumed_recipe_user_id: Optional[str] = None,
    expected_owner_user_id: Optional[str] = None,
) -> EmailCredentialAuthorization:
    from .authentication_operation import PASSWORDLESS_ISSUANCE, PasswordlessIssuance, get_operation

    clear_supertokens_core_call_cache(user_context)
    normalized_email = normalize_email(email)
    if not normalized_email:
        return EmailCredentialAuthorization(
            EmailCredentialState.MALFORMED, EmailCredentialReason.METHOD_MISMATCH
        )
    owners = await list_users_by_account_info(
        tenant_id, AccountInfoInput(email=normalized_email), False, user_context
    )
    owners_by_id = {owner.id: owner for owner in owners}
    issuance = get_operation(user_context, PASSWORDLESS_ISSUANCE, PasswordlessIssuance)
    if not owners_by_id:
        if consumed_recipe_user_id is not None:
            return EmailCredentialAuthorization(
                EmailCredentialState.MALFORMED, EmailCredentialReason.OWNER_CHANGED
            )
        return EmailCredentialAuthorization(
            EmailCredentialState.ALLOW, EmailCredentialReason.NO_OWNER
        )
    if len(owners_by_id) != 1:
        if issuance:
            for candidate in owners_by_id.values():
                if _has_passwordless_email(candidate, tenant_id, normalized_email):
                    issuance.remember_inspection(
                        candidate.id, await inspect_linked_user_metadata(candidate.id, user_context, candidate),
                    )
        return EmailCredentialAuthorization(
            EmailCredentialState.AMBIGUOUS, EmailCredentialReason.MULTIPLE_OWNERS
        )
    owner = next(iter(owners_by_id.values()))
    record_only = consumed_recipe_user_id is None and expected_owner_user_id is None
    if get_active_rownd_config().email_change.get("retirement_mode", "enforce") == "enforce":
        recovery_metadata = await get_primary_email_metadata(owner, user_context, record_only=record_only)
        for plan in get_pending_verifications(recovery_metadata):
            if (
                plan.get("status") == "COMMITTING"
                and (plan.get("tenantId") or PUBLIC_TENANT_ID) == tenant_id
                and normalize_email(plan.get("value")) == normalized_email
            ):
                await reconcile_committing_email_verification(owner.id, plan, user_context)
                clear_supertokens_core_call_cache(user_context)
                refreshed_owner = await get_user(owner.id, user_context)
                if refreshed_owner is None:
                    raise email_ownership_conflict()
                owner = refreshed_owner
    inspection = await inspect_linked_user_metadata(owner.id, user_context, owner, record_only=record_only)
    if issuance and _has_passwordless_email(owner, tenant_id, normalized_email):
        issuance.remember_inspection(owner.id, inspection)
    inspected_user = cast(Optional[User], inspection["user"])
    primary_user_id = cast(str, inspection["primary_user_id"])
    expected_primary_user_id = expected_owner_user_id
    if expected_owner_user_id is not None:
        expected_mapping = await get_primary_user_mapping(expected_owner_user_id, user_context)
        if expected_mapping is not None:
            expected_primary_user_id = expected_mapping.supertokens_user_id
    if (
        inspected_user is None
        or (expected_primary_user_id is not None and primary_user_id != expected_primary_user_id)
    ):
        return EmailCredentialAuthorization(
            EmailCredentialState.MALFORMED, EmailCredentialReason.OWNER_CHANGED, primary_user_id
        )
    result = classify_email_credential(
        inspected_user,
        await get_primary_email_metadata(inspected_user, user_context, record_only=record_only),
        tenant_id,
        normalized_email,
        consumed_recipe_user_id,
    )
    return EmailCredentialAuthorization(
        result.state, result.reason, primary_user_id, result.recipe_user_id
    )


async def resolve_passwordless_device_email(
    tenant_id: str,
    pre_auth_session_id: str,
    user_context: UserContext,
    device_id: Optional[str] = None,
) -> Optional[str]:
    by_pre_auth = await passwordless_asyncio.list_codes_by_pre_auth_session_id(
        tenant_id, pre_auth_session_id, user_context
    )
    if by_pre_auth is None:
        return None
    if device_id is not None:
        by_device = await passwordless_asyncio.list_codes_by_device_id(
            tenant_id, device_id, user_context
        )
        if by_device is None or by_device.pre_auth_session_id != by_pre_auth.pre_auth_session_id:
            return None
        if by_device.email != by_pre_auth.email or by_device.phone_number != by_pre_auth.phone_number:
            return None
    has_email = isinstance(by_pre_auth.email, str) and bool(by_pre_auth.email)
    has_phone = isinstance(by_pre_auth.phone_number, str) and bool(by_pre_auth.phone_number)
    if has_email == has_phone:
        return None
    return by_pre_auth.email if has_email else ""


def get_passwordless_email_login_methods(login_methods: List[LoginMethod]) -> List[LoginMethod]:
    return [
        method
        for method in login_methods
        if method.recipe_id == "passwordless" and bool(method.email)
    ]


def get_account_tenant_ids(user: User, current_tenant_id: str) -> List[str]:
    return list(
        dict.fromkeys(
            [current_tenant_id]
            + [tenant for method in user.login_methods for tenant in method.tenant_ids]
        )
    )


async def rollback_tenant_associations(
    tenant_ids: List[str], recipe_user_id: RecipeUserId, user_context: UserContext
) -> None:
    await asyncio.gather(
        *(
            multitenancy_asyncio.disassociate_user_from_tenant(
                tenant_id, recipe_user_id, user_context
            )
            for tenant_id in tenant_ids
        )
    )


async def associate_recipe_user_to_tenants(
    tenant_ids: List[str], recipe_user_id: RecipeUserId, user_context: UserContext
) -> List[str]:
    newly_associated: List[str] = []
    unknown_outcome: Optional[str] = None
    try:
        for tenant_id in tenant_ids:
            unknown_outcome = tenant_id
            result = await multitenancy_asyncio.associate_user_to_tenant(
                tenant_id, recipe_user_id, user_context
            )
            unknown_outcome = None
            if getattr(result, "status", None) != "OK":
                raise email_ownership_conflict()
            if not getattr(result, "was_already_associated", False):
                newly_associated.append(tenant_id)
        return newly_associated
    except Exception:
        await rollback_tenant_associations(
            list(dict.fromkeys(newly_associated + ([unknown_outcome] if unknown_outcome else []))),
            recipe_user_id,
            user_context,
        )
        raise


def get_verification_recipe_user_ids(
    user: User, verification: JsonDict, fallback: RecipeUserId
) -> List[RecipeUserId]:
    verification_recipe_user_id = verification.get("verificationRecipeUserId")
    method = next(
        (
            method
            for method in user.login_methods
            if method.recipe_user_id.get_as_string() == verification_recipe_user_id
        ),
        None,
    )
    if method:
        return [method.recipe_user_id]
    return list(
        {
            recipe_user_id.get_as_string(): recipe_user_id
            for recipe_user_id in [
                *(login_method.recipe_user_id for login_method in user.login_methods),
                fallback,
            ]
        }.values()
    )


async def revoke_pending_email_verification_tokens(
    user: User,
    verification: JsonDict,
    fallback: RecipeUserId,
    user_context: UserContext,
) -> None:
    await asyncio.gather(
        *(
            emailverification_asyncio.revoke_email_verification_tokens(
                cast(str, verification.get("tenantId") or PUBLIC_TENANT_ID),
                recipe_user_id,
                cast(str, verification["value"]),
                user_context,
            )
            for recipe_user_id in get_verification_recipe_user_ids(user, verification, fallback)
        )
    )


async def assert_email_available_for_user(
    email: str, allowed_user_ids: Union[str, List[str]], user_context: UserContext
) -> None:
    allowed_ids = {allowed_user_ids} if isinstance(allowed_user_ids, str) else set(allowed_user_ids)
    tenants = await multitenancy_asyncio.list_all_tenants(user_context)
    tenant_ids = list(
        dict.fromkeys([PUBLIC_TENANT_ID] + [tenant.tenant_id for tenant in tenants.tenants])
    )
    owners_by_tenant = await asyncio.gather(
        *(
            list_users_by_account_info(
                tenant_id, AccountInfoInput(email=email), False, user_context
            )
            for tenant_id in tenant_ids
        )
    )
    if any(owner.id not in allowed_ids for owners in owners_by_tenant for owner in owners):
        raise email_ownership_conflict()


def email_ownership_conflict() -> RowndEmailChangeError:
    return RowndEmailChangeError(
        "CONFLICT", 409, "email cannot be used for this account", "EMAIL_CHANGE_EMAIL_UNAVAILABLE"
    )


def find_pending_passwordless_method(
    user: Optional[User], pending_verification: JsonDict, tenant_id: str
) -> Optional[LoginMethod]:
    if user is None:
        return None
    if pending_verification.get("purpose") != "UPDATE_PASSWORDLESS" or not pending_verification.get(
        "verificationRecipeUserId"
    ):
        return None
    pending_recipe_user_id = pending_verification.get("verificationRecipeUserId")
    method = next(
        (
            method
            for method in user.login_methods
            if method.recipe_id == "passwordless"
            and method.recipe_user_id.get_as_string() == pending_recipe_user_id
        ),
        None,
    )
    return (
        method
        if method is not None
        and tenant_id in method.tenant_ids
        and method.recipe_user_id.get_as_string() == pending_recipe_user_id
        else None
    )


def find_canonical_passwordless_method(
    user: User, metadata: JsonDict, tenant_id: str
) -> Optional[LoginMethod]:
    passwordless_methods = [
        method
        for method in user.login_methods
        if method.recipe_id == "passwordless" and tenant_id in method.tenant_ids
    ]
    canonical_recipe_user_id = rownd_compatibility.get_canonical_email_recipe_user_id(
        metadata, tenant_id
    )
    if canonical_recipe_user_id:
        canonical_method = next(
            (
                method
                for method in passwordless_methods
                if method.recipe_user_id.get_as_string() == canonical_recipe_user_id
            ),
            None,
        )
        if canonical_method is None:
            raise RowndEmailChangeError(
                "CONFLICT", 409, "the canonical email sign-in method is invalid"
            )
        return canonical_method
    if len(passwordless_methods) > 1:
        raise RowndEmailChangeError(
            "AMBIGUOUS",
            409,
            "the account has multiple email sign-in methods without a canonical method",
        )
    return passwordless_methods[0] if passwordless_methods else None


async def ensure_stable_primary_user(
    user: Optional[User], anchor: RecipeUserId, user_context: UserContext
) -> str:
    if user is None:
        raise RowndPluginError("User not found in Rownd")
    if user.is_primary_user:
        return user.id
    result = await accountlinking_asyncio.create_primary_user(anchor, user_context)
    if isinstance(result, CreatePrimaryUserOkResult):
        return result.user.id
    if isinstance(result, CreatePrimaryUserRecipeUserIdAlreadyLinkedError):
        return result.primary_user_id
    raise email_ownership_conflict()


async def remove_pending_email_verification(
    user_id: str, pending_id: str, user_context: UserContext
) -> None:
    clear_supertokens_core_call_cache(user_context)
    mapping = await get_primary_user_mapping(user_id, user_context)
    metadata = await get_raw_user_metadata(
        mapping.supertokens_user_id if mapping else user_id, user_context
    )
    existing = get_pending_verifications(metadata)
    if any(item.get("id") == pending_id and item.get("status") == "COMMITTING" for item in existing):
        return
    await update_primary_user_metadata(
        user_id,
        {
            "rownd_pending_verification": [
                item for item in existing if item.get("id") != pending_id
            ]
        },
        user_context,
    )


async def mark_pending_email_verification_status(
    user_id: str, pending_id: str, status: str, user_context: UserContext
) -> None:
    mapping = await get_primary_user_mapping(user_id, user_context)
    metadata = await get_raw_user_metadata(
        mapping.supertokens_user_id if mapping else user_id, user_context
    )
    await update_primary_user_metadata(
        user_id,
        {
            "rownd_pending_verification": [
                {**item, "status": status} if item.get("id") == pending_id else item
                for item in get_pending_verifications(metadata)
            ]
        },
        user_context,
    )


async def cleanup_pending_email_verification(
    user_id: str,
    pending_verification: JsonDict,
    recipe_user_id: RecipeUserId,
    email: str,
    user_context: UserContext,
) -> None:
    await emailverification_asyncio.unverify_email(recipe_user_id, email, user_context)
    await remove_pending_email_verification(
        user_id, cast(str, pending_verification["id"]), user_context
    )


def _log_email_change_completion_failure(
    step: str,
    pending_verification_id: Optional[str],
    sessions_revoked: bool,
    error: Optional[BaseException],
    outcome: str,
) -> None:
    # Only opaque step and verification ids are logged: user ids are treated as
    # sensitive here, and Core and SDK error messages can echo emails back.
    if isinstance(error, RowndEmailChangeError):
        error_type = f"RowndEmailChangeError:{error.code}"
    else:
        error_type = type(error).__name__ if error is not None else "none"
    log_debug(
        get_active_rownd_config(),
        f"email_change_completion_failed step={step} "
        f"pending_verification_id={pending_verification_id or 'none'} "
        f"sessions_revoked={str(sessions_revoked).lower()} outcome={outcome} "
        f"error_type={error_type}",
    )


async def reject_inactive_pending_email_verification(
    user_id: str,
    pending_verification: JsonDict,
    recipe_user_id: RecipeUserId,
    email: str,
    user_context: UserContext,
) -> NoReturn:
    await cleanup_pending_email_verification(
        user_id, pending_verification, recipe_user_id, email, user_context
    )
    raise RowndEmailChangeError(
        "CONFLICT",
        409,
        "email change session is no longer active; start the email change again",
    )


def verified_email_pointer_patch(metadata: JsonDict, recipe_user_id: str, tenant_id: str) -> JsonDict:
    return {
        "rownd_email_recipe_user_id": recipe_user_id,
        "rownd_email_recipe_user_ids": {
            **as_json_dict(metadata.get("rownd_email_recipe_user_ids")), tenant_id: recipe_user_id,
        },
    }


def verified_email_presentation_patch(
    metadata: JsonDict, user_id: str, email: str, recipe_user_id: str, tenant_id: str,
) -> JsonDict:
    if "original_rownd_user" in metadata:
        # Retain Python's malformed-snapshot guard before publishing credential state.
        build_verified_email_metadata(metadata, email, recipe_user_id, tenant_id)
        original = as_json_dict(metadata["original_rownd_user"])
    else:
        original = {"state": "enabled", "auth_level": "verified", "groups": [], "meta": {}}
    data = as_json_dict(original.get("data"))
    return {
        "original_rownd_user": {
            **original,
            "data": {**data, "user_id": user_id if data.get("user_id") is None else data["user_id"], "email": email},
            "verified_data": {**as_json_dict(original.get("verified_data")), "email": email},
        },
        **verified_email_pointer_patch(metadata, recipe_user_id, tenant_id),
        "rownd_email_metadata_version": 1,
    }


async def publish_verified_email_presentation_metadata(
    user_id: str, email: str, recipe_user_id: str, tenant_id: str, user_context: UserContext,
) -> JsonDict:
    clear_supertokens_core_call_cache(user_context)
    user = await get_user(user_id, user_context)
    if user is None:
        raise RowndPluginError("User not found in Rownd")
    if user.id != user_id or not any(
        method.recipe_user_id.get_as_string() == recipe_user_id
        and method.recipe_id == "passwordless" and method.verified
        and tenant_id in method.tenant_ids and normalize_email(method.email) == email
        for method in user.login_methods
    ):
        raise email_ownership_conflict()
    metadata = await get_raw_user_metadata(user.id, user_context)
    patch = verified_email_presentation_patch(metadata, user.id, email, recipe_user_id, tenant_id)
    await usermetadata_asyncio.update_user_metadata(user.id, patch, user_context)
    return {key: metadata.get(key) for key in patch}


def build_verified_email_metadata(
    metadata: JsonDict,
    email: str,
    canonical_email_recipe_user_id: str,
    tenant_id: str,
    fallback_metadata: Optional[JsonDict] = None,
    *,
    mapped_linked_rownd_user_id: Optional[str] = None,
) -> JsonDict:
    fallback_metadata = fallback_metadata or {}
    compatibility_user: Optional[JsonDict] = None
    original_id: Optional[str] = None
    # The inspected fallback carries selected-source authority and merged variants.
    # Only independently resolved mapped-linked authority may supersede a valid raw primary.
    for candidate in (metadata, fallback_metadata):
        if "original_rownd_user" not in candidate:
            continue
        original = candidate["original_rownd_user"]
        validation = validate_migration_metadata({"original_rownd_user": original})
        if not validation.valid or not isinstance(original, dict) or any(
            key in original and not isinstance(original[key], dict)
            for key in ("attributes", "verified_data")
        ):
            raise RowndEmailChangeError("CONFLICT", 409, "the account has malformed Rownd metadata")
        candidate_id = get_original_rownd_user_id(candidate)
        if candidate_id is not None:
            if (
                original_id is not None and candidate_id != original_id
                and candidate_id != mapped_linked_rownd_user_id
            ):
                raise RowndEmailChangeError(
                    "CONFLICT", 409, "the account has conflicting Rownd metadata"
                )
            original_id = candidate_id
            compatibility_user = original

    updated_metadata: JsonDict = {
        **metadata,
        "rownd_email_recipe_user_id": canonical_email_recipe_user_id,
        "rownd_email_recipe_user_ids": {
            **as_json_dict(fallback_metadata.get("rownd_email_recipe_user_ids")),
            **as_json_dict(metadata.get("rownd_email_recipe_user_ids")),
            tenant_id: canonical_email_recipe_user_id,
        },
        "rownd_pending_verification": [
            item for item in get_pending_verifications(metadata) if item.get("field") != "email"
        ],
    }
    if compatibility_user is not None:
        updated_metadata["original_rownd_user"] = {
            **compatibility_user,
            "data": {**as_json_dict(compatibility_user.get("data")), "email": email},
            "verified_data": {
                **as_json_dict(compatibility_user.get("verified_data")), "email": email,
            },
        }
    return updated_metadata
