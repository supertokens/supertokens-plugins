from __future__ import annotations

import re
import time
from hashlib import sha256
from types import SimpleNamespace
from typing import AbstractSet, Any, Dict, List, Literal, Optional, Tuple, Union, cast
from urllib.parse import quote, unquote

from supertokens_python.asyncio import list_users_by_account_info
from supertokens_python.recipe.accountlinking.types import AccountInfoWithRecipeId
from supertokens_python.types import LoginMethod, User
from supertokens_python.types.base import AccountInfoInput, UserContext
from typing_extensions import TypedDict

from .config import as_json_dict, get_metadata_mode
from .constants import (
    DEFAULT_ROWND_SCHEMA,
    GUEST_AUTH_METHOD_ID,
    IDENTITY_USER_DATA_FIELDS,
    INSTANT_AUTH_METHOD_ID,
    INTERNAL_METADATA_FIELDS,
    PRESENTATION_EMAIL_STATE_FIELDS,
    PUBLIC_TENANT_ID,
    RESERVED_SESSION_CLAIMS,
    ROWND_APP_VARIANTS_KEY,
    ROWND_JWT_CLAIMS,
    ROWND_PROFILE_AUTHORITY_PREFIX,
)
from .disconnected_sign_in_identities import is_sign_in_method_operational_metadata_key
from .errors import RowndPluginError
from .identity import core_phone_number, normalize_optional_identities, provider_subject
from .types import JsonDict, JsonValue, RowndPluginConfig


SUPERTOKENS_FAKE_EMAIL_DOMAIN = "stfakeemail.supertokens.com"
ACTIVITY_METADATA_FIELDS = frozenset({"last_sign_in", "last_active", "last_sign_in_method"})


def public_metadata(metadata: JsonDict, *, canonical: bool = False) -> JsonDict:
    return {
        key: value for key, value in metadata.items()
        if not is_internal_metadata_field(key, canonical=canonical)
    }


def is_identity_field(field_name: str) -> bool:
    return field_name in IDENTITY_USER_DATA_FIELDS


ROWND_APP_VARIANT_PREFIX = "rownd_app_variant:"
# Matches JavaScript's encodeURIComponent, so both plugins write the same keys.
_URI_COMPONENT_SAFE = "!~*'()"


def app_variant_key(scope: str, app_variant_id: str) -> str:
    """One top-level key per recorded app variant.

    Core merges top-level keys, so recording a variant this way never rewrites
    ``original_rownd_user`` and cannot lose, or be lost to, a concurrent write of the original.
    """
    return (
        f"{ROWND_APP_VARIANT_PREFIX}{quote(scope, safe=_URI_COMPONENT_SAFE)}:"
        f"{quote(app_variant_id, safe=_URI_COMPONENT_SAFE)}"
    )


def is_app_variant_key(key: str) -> bool:
    return key.startswith(ROWND_APP_VARIANT_PREFIX)


def parse_app_variant_key(key: str) -> Optional[Tuple[str, str]]:
    if not is_app_variant_key(key):
        return None
    parts = key[len(ROWND_APP_VARIANT_PREFIX):].split(":")
    if len(parts) != 2 or not all(parts) or any(re.search(r"%(?![0-9A-Fa-f]{2})", part) for part in parts):
        return None
    try:
        scope, variant = (unquote(part, errors="strict") for part in parts)
    except UnicodeDecodeError:
        return None
    return scope, variant


def get_recorded_app_variants(metadata: JsonDict, scope: str) -> List[str]:
    """Variants recorded with :func:`app_variant_key` for one scope (a tenant ID, or "public")."""
    # JavaScript sorts strings by UTF-16 code unit; match it so both plugins list variants alike.
    return sorted(
        (
            parsed[1] for key, value in metadata.items()
            if value is True and (parsed := parse_app_variant_key(key)) is not None and parsed[0] == scope
        ),
        key=lambda variant: variant.encode("utf-16-be", "surrogatepass"),
    )


def union_app_variants(*lists: object) -> List[JsonValue]:
    return list(dict.fromkeys(variant for values in lists for variant in get_string_list(values)))


def with_recorded_app_variants(attributes: JsonDict, metadata: JsonDict) -> JsonDict:
    """Fold recorded variant keys into ``original_rownd_user`` attributes.

    The result has the legacy writer's shape: public keys join the account-wide list,
    and a tenant's keys form or extend its own list.
    """
    scopes = {
        parsed[0] for key, value in metadata.items()
        if value is True and (parsed := parse_app_variant_key(key)) is not None
    }
    if not scopes:
        return attributes
    folded = dict(attributes)
    if PUBLIC_TENANT_ID in scopes:
        folded["rownd:app_variants"] = union_app_variants(
            attributes.get("rownd:app_variants"), get_recorded_app_variants(metadata, PUBLIC_TENANT_ID),
        )
    tenant_scopes = sorted(scopes - {PUBLIC_TENANT_ID})
    if tenant_scopes:
        by_tenant = dict(as_json_dict(attributes.get("rownd:app_variants_by_tenant")))
        for scope in tenant_scopes:
            # The recorder copies the inherited list into a tenant's first keys, as the
            # legacy writer copies it into the tenant list, so later account-wide changes stay out.
            by_tenant[scope] = union_app_variants(by_tenant.get(scope), get_recorded_app_variants(metadata, scope))
        folded["rownd:app_variants_by_tenant"] = by_tenant
    return folded


def is_canonical_reserved_metadata_key(key: str) -> bool:
    return key == ROWND_APP_VARIANTS_KEY or key.startswith(ROWND_PROFILE_AUTHORITY_PREFIX)


def is_internal_metadata_field(field_name: str, *, canonical: bool = False) -> bool:
    return (
        field_name in INTERNAL_METADATA_FIELDS or is_sign_in_method_operational_metadata_key(field_name)
        or is_app_variant_key(field_name) or (canonical and is_canonical_reserved_metadata_key(field_name))
    )


def is_internal_write_field(field: str, mode: str) -> bool:
    return (
        is_internal_metadata_field(field)
        or (mode != "compatibility" and is_canonical_reserved_metadata_key(field))
    )


def is_dual_write_identity_deletion(field: str, value: object, mode: str) -> bool:
    return mode == "dual-write" and value is None and is_identity_field(field)


def can_update_meta_field(field: str, value: object, mode: str) -> bool:
    return not (
        is_internal_write_field(field, mode) or is_dual_write_identity_deletion(field, value, mode)
    )


def can_update_user_data_field(config: RowndPluginConfig, field_name: str) -> bool:
    if is_internal_write_field(field_name, config.metadata_mode):
        return False
    schema_field = config.schema.get(field_name)
    if schema_field is None:
        return field_name == "email"
    owned_by = (
        "app" if field_name in {"google_id", "apple_id"} else schema_field.get("owned_by", "user")
    )
    return owned_by != "app" and schema_field.get("read_only") is not True


def validate_writable_fields(config: RowndPluginConfig, fields: JsonDict) -> Optional[JsonDict]:
    for field_name, value in fields.items():
        if not can_update_user_data_field(config, field_name) or is_dual_write_identity_deletion(
            field_name, value, config.metadata_mode,
        ):
            return {
                "status": "ERROR",
                "code": 403,
                "message": "field is not writable: %s" % field_name,
            }
    return None


def missing_field_response() -> JsonDict:
    return {"status": "ERROR", "code": 400, "message": "field is required"}


def get_third_party_info(method: LoginMethod) -> Tuple[Optional[str], Optional[str]]:
    third_party = getattr(method, "third_party", None)
    return getattr(third_party, "id", None), getattr(third_party, "user_id", None)


def is_guest_login_method(method: LoginMethod) -> bool:
    third_party_id, _ = get_third_party_info(method)
    return method.recipe_id == "thirdparty" and third_party_id in {
        GUEST_AUTH_METHOD_ID,
        INSTANT_AUTH_METHOD_ID,
    }


def is_real_third_party_method(method: LoginMethod) -> bool:
    third_party_id, _ = get_third_party_info(method)
    return method.recipe_id == "thirdparty" and third_party_id not in {
        GUEST_AUTH_METHOD_ID,
        INSTANT_AUTH_METHOD_ID,
    }


def has_only_guest_login_methods(user: Optional[User]) -> bool:
    if not user or not user.login_methods:
        return False
    return all(is_guest_login_method(method) for method in user.login_methods)


def is_verified_provider_method(method: LoginMethod, original: Optional[JsonDict] = None) -> bool:
    provider, subject = get_third_party_info(method)
    if method.recipe_id != "thirdparty" or not subject or is_guest_login_method(method):
        return False
    if method.email and not is_supertokens_fake_email(method.email):
        return True
    field = "%s_id" % provider
    evidence = as_json_dict((original or {}).get("verified_data")).get(field)
    # A synthetic method needs Rownd's subject-specific evidence, not Core email EV.
    return provider_subject(original or {}, provider or "") == subject and (
        evidence is True or (isinstance(evidence, str) and evidence.strip() == subject)
    )


def has_verified_real_login_method(user: Optional[User], original: Optional[JsonDict] = None) -> bool:
    if not user:
        return False
    for method in user.login_methods:
        if is_guest_login_method(method):
            continue
        if method.recipe_id == "passwordless" and method.verified and (method.email or method.phone_number):
            return True
        if is_verified_provider_method(method, original):
            return True
        if method.recipe_id == "emailpassword" and method.email and method.verified:
            return True
    return False


def get_guest_auth_level(user: Optional[User]) -> Optional[str]:
    if user:
        for method in user.login_methods:
            third_party_id, _ = get_third_party_info(method)
            if method.recipe_id == "thirdparty" and third_party_id == GUEST_AUTH_METHOD_ID:
                return GUEST_AUTH_METHOD_ID
        for method in user.login_methods:
            third_party_id, _ = get_third_party_info(method)
            if method.recipe_id == "thirdparty" and third_party_id == INSTANT_AUTH_METHOD_ID:
                return INSTANT_AUTH_METHOD_ID
    return None


def get_effective_auth_level(
    user: Optional[User],
    original_auth_level: Optional[str] = None,
    verified_data: Optional[JsonDict] = None,
    original: Optional[JsonDict] = None,
) -> str:
    if has_verified_real_login_method(user, original):
        return "verified"
    if original_auth_level in {INSTANT_AUTH_METHOD_ID, "verified"}:
        return original_auth_level
    return (
        get_guest_auth_level(user)
        or original_auth_level
        or "unverified"
    )


def get_anonymous_id(
    user_id: str,
    user: Optional[User],
    metadata: JsonDict,
    current_payload: Optional[JsonDict] = None,
) -> Optional[str]:
    original = as_json_dict(metadata.get("original_rownd_user"))
    original_data = as_json_dict(original.get("data"))
    if isinstance(original_data.get("anonymous_id"), str):
        return cast(str, original_data["anonymous_id"])
    guest_method = user and any(
        method.recipe_id == "thirdparty"
        and get_third_party_info(method)[0] == GUEST_AUTH_METHOD_ID
        for method in user.login_methods
    )
    if not guest_method:
        return None
    if current_payload and isinstance(current_payload.get("anonymous_id"), str):
        return cast(str, current_payload["anonymous_id"])
    return "anon_%s" % (getattr(user, "id", None) or user_id)


def map_login_method(method: Optional[LoginMethod]) -> str:
    if method is None:
        return "email"
    if method.recipe_id == "thirdparty":
        third_party_id, _ = get_third_party_info(method)
        if third_party_id in {"google", "apple"}:
            return third_party_id
    if method.recipe_id == "passwordless":
        return "email" if method.email else "phone"
    return "email"


def iso_from_ms(value: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value / 1000))


def get_canonical_email_recipe_user_id(metadata: JsonDict, tenant_id: str) -> Optional[str]:
    if "rownd_email_recipe_user_ids" in metadata:
        canonical_by_tenant = metadata.get("rownd_email_recipe_user_ids")
        if not isinstance(canonical_by_tenant, dict):
            return None
        canonical = canonical_by_tenant.get(tenant_id)
        return canonical if isinstance(canonical, str) else None
    canonical = metadata.get("rownd_email_recipe_user_id")
    return canonical if isinstance(canonical, str) else None


class SelectedCanonicalEmail(TypedDict):
    status: Literal["SELECTED"]
    source: Literal["EXPLICIT", "INFERRED"]
    email: str
    recipe_user_ids: list[str]


class UnselectedCanonicalEmail(TypedDict):
    status: Literal["NO_EMAIL", "AMBIGUOUS", "INVALID_CANONICAL"]


def resolve_canonical_email_for_tenant(
    user: User, metadata: JsonDict, tenant_id: str, *, passwordless_only: bool = False,
) -> Union[SelectedCanonicalEmail, UnselectedCanonicalEmail]:
    pointer = None
    scoped = "rownd_email_recipe_user_ids" in metadata
    if scoped:
        pointers = metadata["rownd_email_recipe_user_ids"]
        if not isinstance(pointers, dict):
            return {"status": "INVALID_CANONICAL"}
        if tenant_id in pointers:
            pointer = pointers[tenant_id]
            if not isinstance(pointer, str) or not pointer:
                return {"status": "INVALID_CANONICAL"}
    elif "rownd_email_recipe_user_id" in metadata:
        pointer = metadata["rownd_email_recipe_user_id"]
        if not isinstance(pointer, str) or not pointer:
            return {"status": "INVALID_CANONICAL"}

    def contact_email(method: LoginMethod) -> Optional[str]:
        if (not method.email or is_supertokens_fake_email(method.email) or is_guest_login_method(method)
                or (passwordless_only and method.recipe_id != "passwordless")):
            return None
        return method.email.strip().lower()

    if pointer is not None:
        method = next((method for method in user.login_methods
                       if method.recipe_user_id.get_as_string() == pointer), None)
        if method is not None and tenant_id in method.tenant_ids:
            email = contact_email(method)
            if email is not None:
                return {"status": "SELECTED", "source": "EXPLICIT", "email": email, "recipe_user_ids": [pointer]}
            return {"status": "INVALID_CANONICAL"}
        # A legacy global pointer can belong to a different tenant.
        if scoped or method is None:
            return {"status": "INVALID_CANONICAL"}

    contacts = [
        (method, email) for method in user.login_methods
        if tenant_id in method.tenant_ids and (passwordless_only or method.verified)
        and (email := contact_email(method)) is not None
    ]
    first_party = [(method, email) for method, email in contacts if method.recipe_id in {"passwordless", "emailpassword"}]
    candidates = first_party or contacts
    emails = {email for _, email in candidates}
    if not emails:
        return {"status": "NO_EMAIL"}
    original = as_json_dict(as_json_dict(metadata.get("original_rownd_user")).get("data")).get("email")
    if first_party and len(emails) == 1:
        selected = next(iter(emails))
    elif isinstance(original, str):
        selected = original.strip().lower()
    elif len(emails) == 1:
        selected = next(iter(emails))
    else:
        return {"status": "AMBIGUOUS"}
    if selected not in emails:
        return {"status": "AMBIGUOUS"}
    return {
        "status": "SELECTED", "source": "INFERRED", "email": selected,
        "recipe_user_ids": [method.recipe_user_id.get_as_string() for method, email in candidates if email == selected],
    }


def get_authoritative_profile_fields(metadata: JsonDict, *, canonical: bool = False) -> List[str]:
    fields = get_string_list(metadata.get("rownd_profile_authoritative_fields"))
    if canonical:
        fields = list(dict.fromkeys([
            *fields,
            *(
                key[len(ROWND_PROFILE_AUTHORITY_PREFIX):] for key, value in metadata.items()
                if key.startswith(ROWND_PROFILE_AUTHORITY_PREFIX) and value is True
            ),
        ]))
    return [
        field
        for field in fields
        if not is_internal_metadata_field(field, canonical=canonical)
        and not is_identity_field(field)
    ]


def get_rownd_profile_data(metadata: JsonDict, *, canonical: bool = False) -> JsonDict:
    data = dict(as_json_dict(as_json_dict(metadata.get("original_rownd_user")).get("data")))
    for field in get_authoritative_profile_fields(metadata, canonical=canonical):
        if field not in data:
            continue
        if canonical and field not in metadata:
            data.pop(field, None)
            continue
        try:
            data[field] = metadata[field]
        except KeyError:
            data.pop(field, None)
    return data


def canonical_original_rownd_user(original: JsonDict) -> JsonDict:
    return {
        key: value for key, value in original.items()
        if key in {"data", "state", "auth_level", "verified_data", "groups", "attributes"}
    }


def get_canonical_presentation_metadata(metadata: JsonDict) -> JsonDict:
    presentation = {
        key: value for key, value in metadata.items()
        if not is_internal_metadata_field(key)
        or key in (*PRESENTATION_EMAIL_STATE_FIELDS, "rownd_profile_authoritative_fields")
        or is_app_variant_key(key)
    }
    if "original_rownd_user" in metadata:
        original = metadata["original_rownd_user"]
        presentation["original_rownd_user"] = (
            canonical_original_rownd_user(original) if isinstance(original, dict) else original
        )
    return presentation


def get_string_list(value: object) -> List[str]:
    if isinstance(value, str):
        return [value]
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def project_rownd_compat_user(
    user_id: str,
    st_user: User,
    metadata: JsonDict,
    config: Optional[RowndPluginConfig],
    tenant_id: str,
    latest_session_info: Optional[Any],
    *,
    include_activity: bool = False,
) -> JsonDict:
    canonical = get_metadata_mode(config) == "canonical"
    original = as_json_dict(metadata.get("original_rownd_user"))
    original_data = get_rownd_profile_data(metadata, canonical=canonical)
    authoritative_fields = set(get_authoritative_profile_fields(metadata, canonical=canonical))
    verified_data = {
        key: value
        for key, value in as_json_dict(original.get("verified_data")).items()
        if key not in {"email", "google_id", "apple_id"}
        and not is_internal_metadata_field(key, canonical=canonical)
    }
    data: JsonDict = {"user_id": user_id}
    data_field_keys = set()

    for key, value in original_data.items():
        if not is_identity_field(key) and not is_internal_metadata_field(key, canonical=canonical):
            data[key] = value
            data_field_keys.add(key)

    schema = config.schema if config is not None else DEFAULT_ROWND_SCHEMA
    for key in schema.keys():
        data_field_keys.add(key)
        if (
            not is_identity_field(key)
            and not is_internal_metadata_field(key, canonical=canonical)
            and key in metadata
        ):
            data[key] = metadata[key]

    tenant_login_methods = sorted(
        [
            method
            for method in st_user.login_methods
            if tenant_id in (getattr(method, "tenant_ids", None) or [])
        ],
        key=lambda method: (method.time_joined, method.recipe_user_id.get_as_string()),
    )
    canonical_recipe_user_id = get_canonical_email_recipe_user_id(metadata, tenant_id)
    canonical_email_method = next(
        (
            method
            for method in tenant_login_methods
            if method.recipe_user_id.get_as_string() == canonical_recipe_user_id
            and method.email
            and not is_supertokens_fake_email(method.email)
        ),
        None,
    )
    if canonical_email_method is not None:
        data["email"] = canonical_email_method.email
        if canonical_email_method.verified:
            verified_data["email"] = canonical_email_method.email
    for method in tenant_login_methods:
        if method.recipe_id == "passwordless":
            if method.email and not is_supertokens_fake_email(method.email):
                if "email" not in verified_data and getattr(method, "verified", False):
                    verified_data["email"] = method.email
                data.setdefault("email", method.email)
            if method.phone_number:
                verified_data["phone_number"] = method.phone_number
                data.setdefault("phone_number", method.phone_number)
        elif method.recipe_id == "thirdparty":
            third_party_id, third_party_user_id = get_third_party_info(method)
            if (
                method.verified
                and method.email
                and not is_supertokens_fake_email(method.email)
                and "email" not in verified_data
            ):
                verified_data["email"] = method.email
            if method.email and not is_supertokens_fake_email(method.email):
                data.setdefault("email", method.email)
            if third_party_id == "google" and third_party_user_id:
                data["google_id"] = third_party_user_id
                if is_verified_provider_method(method, original):
                    verified_data["google_id"] = third_party_user_id
            if third_party_id == "apple" and third_party_user_id:
                data["apple_id"] = third_party_user_id
                if is_verified_provider_method(method, original):
                    verified_data["apple_id"] = third_party_user_id

    email = data.get("email")
    if isinstance(email, str):
        verified_data.pop("email", None)
        if any(
            method.verified and method.email
            and method.email.strip().lower() == email.strip().lower()
            for method in tenant_login_methods
        ):
            verified_data["email"] = email
    if verified_data.get("phone_number") is True and isinstance(data.get("phone_number"), str):
        verified_data["phone_number"] = data["phone_number"]

    tenant_user = cast(User, SimpleNamespace(login_methods=tenant_login_methods))
    anonymous_id = get_anonymous_id(st_user.id, tenant_user, metadata)
    if anonymous_id:
        data.setdefault("anonymous_id", anonymous_id)

    for key, schema_field in schema.items():
        if (
            not is_internal_metadata_field(key, canonical=canonical)
            and key not in authoritative_fields
            and data.get(key) is None
            and schema_field.get("type") == "string"
        ):
            data[key] = ""

    sorted_by_joined = sorted(tenant_login_methods, key=lambda method: method.time_joined)
    first_method = sorted_by_joined[0] if sorted_by_joined else None
    latest_recipe_user_id = None
    if latest_session_info is not None:
        recipe_user_id = getattr(latest_session_info, "recipe_user_id", None)
        if recipe_user_id is not None:
            latest_recipe_user_id = recipe_user_id.get_as_string()
    last_method = (
        next(
            (
                method
                for method in st_user.login_methods
                if method.recipe_user_id.get_as_string() == latest_recipe_user_id
            ),
            None,
        )
        if latest_recipe_user_id
        else None
    )
    if latest_recipe_user_id is None:
        last_method = (
            max(tenant_login_methods, key=lambda method: method.time_joined)
            if tenant_login_methods
            else None
        )
    last_sign_in_at = getattr(latest_session_info, "time_created", st_user.time_joined)
    metadata_meta = {
        key: value
        for key, value in metadata.items()
        if not is_internal_metadata_field(key, canonical=canonical) and key not in data_field_keys
    }

    original_auth_level = original.get("auth_level")
    attributes = with_recorded_app_variants(dict(as_json_dict(original.get("attributes"))), metadata)
    scoped = as_json_dict(attributes.pop("rownd:app_variants_by_tenant", None))
    overlay = as_json_dict(metadata.get(ROWND_APP_VARIANTS_KEY)) if canonical else {}
    dynamic = config is not None and config.resolve_config is not None
    configured = config.sub_brands if config is not None else {}
    has_overlay = tenant_id in overlay
    if has_overlay and tenant_id == PUBLIC_TENANT_ID:
        attributes["rownd:app_variants"] = [*get_string_list(overlay[tenant_id])]
    if tenant_id != PUBLIC_TENANT_ID:
        if has_overlay or tenant_id in scoped or dynamic:
            scoped_variants = overlay[tenant_id] if has_overlay else scoped.get(tenant_id)
            attributes["rownd:app_variants"] = [
                variant for variant in get_string_list(scoped_variants) if variant in configured
            ]
    elif dynamic:
        attributes["rownd:app_variants"] = [
            variant for variant in get_string_list(attributes.get("rownd:app_variants"))
            if variant in configured
        ]
    return {
        "rownd_user": original_data.get("user_id", user_id),
        "data": data,
        "meta": {
            **metadata_meta,
            "created": iso_from_ms(st_user.time_joined),
            "first_sign_in": iso_from_ms(st_user.time_joined),
            "last_sign_in": iso_from_ms(last_sign_in_at) if include_activity else None,
            "last_active": iso_from_ms(last_sign_in_at) if include_activity else None,
            "first_sign_in_method": map_login_method(first_method),
            "last_sign_in_method": map_login_method(last_method) if include_activity else None,
        },
        "verified_data": verified_data,
        "state": original.get("state", "enabled"),
        "auth_level": get_effective_auth_level(
            tenant_user,
            original_auth_level if isinstance(original_auth_level, str) else None,
            verified_data,
            original,
        ),
        "redacted": [],
        "groups": original.get("groups", []),
        "attributes": attributes,
    }


def build_rownd_session_claim_payload(
    config: RowndPluginConfig,
    user_id: str,
    user: Optional[User],
    metadata: JsonDict,
    current_payload: JsonDict,
    app_variant_id: Optional[str],
    reserved_claims: AbstractSet[str] = RESERVED_SESSION_CLAIMS,
    authentication_origin: Optional[str] = None,
) -> JsonDict:
    original = as_json_dict(metadata.get("original_rownd_user"))
    verified_data = as_json_dict(original.get("verified_data"))
    original_auth_level_value = original.get("auth_level")
    original_auth_level = (
        original_auth_level_value if isinstance(original_auth_level_value, str) else None
    )
    auth_level = get_effective_auth_level(user, original_auth_level, verified_data, original)
    origin = authentication_origin or current_payload.get("rownd_session_authentication")
    if origin == "instant" or (origin is None and current_payload.get("auth_level") == "instant"):
        auth_level = "instant"
    app_user_id = as_json_dict(original.get("data")).get("user_id")
    app_user_id = (
        app_user_id or current_payload.get("app_user_id") or (user.id if user else user_id)
    )
    is_anonymous = auth_level in {GUEST_AUTH_METHOD_ID, INSTANT_AUTH_METHOD_ID}
    anonymous_id = get_anonymous_id(user_id, user, metadata, current_payload) if user else None
    claims = {
        **build_rownd_audience(current_payload, config, app_variant_id),
        **build_configured_session_claims(config, metadata, reserved_claims),
        "app_user_id": app_user_id,
        "auth_level": auth_level,
        "is_verified_user": auth_level not in {"instant", "unverified"},
        ROWND_JWT_CLAIMS["app_user_id"]: app_user_id,
        ROWND_JWT_CLAIMS["auth_level"]: auth_level,
        ROWND_JWT_CLAIMS["is_verified_user"]: auth_level not in {"instant", "unverified"},
    }
    if authentication_origin:
        claims["rownd_session_authentication"] = authentication_origin
    if is_anonymous:
        claims[ROWND_JWT_CLAIMS["is_anonymous"]] = True
    if anonymous_id:
        claims["anonymous_id"] = anonymous_id
    return claims


def resolve_session_claim_name(key: str, field_config: JsonDict) -> str:
    configured_name = field_config.get("session_claim_name")
    if configured_name is None or configured_name == "":
        return key
    if not isinstance(configured_name, str):
        raise ValueError("schema.%s.session_claim_name must be a string" % key)
    return configured_name


def build_configured_session_claims(
    config: RowndPluginConfig,
    metadata: JsonDict,
    reserved_claims: AbstractSet[str] = RESERVED_SESSION_CLAIMS,
) -> JsonDict:
    canonical = config.metadata_mode == "canonical"
    original_data = get_rownd_profile_data(metadata, canonical=canonical)
    claims = {}
    for key, field_config in config.schema.items():
        if field_config.get("include_in_session_claims") is not True or is_internal_metadata_field(
            key, canonical=canonical,
        ):
            continue
        claim_name = resolve_session_claim_name(key, field_config)
        if claim_name in reserved_claims or is_internal_metadata_field(claim_name, canonical=canonical):
            continue
        value = original_data.get(key, metadata.get(key))
        if value is not None:
            claims[claim_name] = value
    return claims


def build_rownd_audience(
    current_payload: JsonDict, config: RowndPluginConfig, app_variant_id: Optional[str]
) -> JsonDict:
    _ = current_payload, config, app_variant_id
    # PyJWT rejects tokens containing `aud` unless an audience is passed during decode.
    # SuperTokens Python validates access tokens internally without an audience, so adding
    # Rownd's standard JWT audience claim makes later session verification fail with 401.
    return {}


def normalize_rownd_oauth_scopes(scopes: List[str]) -> List[str]:
    normalized = []
    for scope in scopes:
        if scope and scope not in normalized:
            normalized.append(scope)
    return normalized


def first_string(value: object) -> Optional[str]:
    if isinstance(value, list):
        return next((item for item in value if isinstance(item, str) and item), None)
    return value if isinstance(value, str) and value else None


def is_supertokens_fake_email(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower().endswith("@%s" % SUPERTOKENS_FAKE_EMAIL_DOMAIN)


def build_supertokens_fake_email(provider_user_id: str, provider_id: str) -> str:
    digest = sha256(("%s:%s" % (provider_id, provider_user_id)).encode("utf-8")).hexdigest()[:32]
    return "st-%s-%s@%s" % (provider_id, digest, SUPERTOKENS_FAKE_EMAIL_DOMAIN)


def first_real_email(*values: object) -> Optional[str]:
    return next(
        (
            value
            for value in values
            if isinstance(value, str) and value and not is_supertokens_fake_email(value)
        ),
        None,
    )


def get_rownd_oauth_audience(
    requested_audience: Optional[str] = None,
    requested_resource: Optional[str] = None,
) -> Optional[str]:
    requested = requested_resource or requested_audience
    return requested if requested and requested.startswith("app:") else None


def apply_rownd_oauth_resource_params(params: Dict[str, object]) -> Optional[str]:
    rownd_audience = get_rownd_oauth_audience(
        requested_audience=first_string(params.get("audience")),
        requested_resource=first_string(params.get("resource")),
    )
    if not rownd_audience:
        return None
    params["audience"] = first_string(params.get("audience")) or rownd_audience
    params.pop("resource", None)
    return rownd_audience


def build_standard_oauth_claims(
    user: User, scopes: List[str], metadata: JsonDict, tenant_id: Optional[str],
    *, canonical: bool = False,
) -> JsonDict:
    claims: JsonDict = {}
    original = as_json_dict(metadata.get("original_rownd_user"))
    rownd_data = get_rownd_profile_data(metadata, canonical=canonical)
    verified_data = as_json_dict(original.get("verified_data"))
    tenant_methods = [method for method in user.login_methods if tenant_id in method.tenant_ids]

    if "email" in scopes:
        email = first_real_email(first_string(rownd_data.get("email")), *(user.emails or []))
        migrated = isinstance(rownd_data.get("user_id"), str)
        if migrated:
            canonical_id = (
                get_canonical_email_recipe_user_id(metadata, tenant_id) if tenant_id is not None else None
            )
            if "rownd_email_recipe_user_ids" in metadata:
                scoped = metadata["rownd_email_recipe_user_ids"]
                canonical_present = not isinstance(scoped, dict) or tenant_id in scoped
            else:
                canonical_present = "rownd_email_recipe_user_id" in metadata
            methods = [
                method for method in tenant_methods
                if first_real_email(method.email) is not None
                and (
                    not canonical_present or (
                        method.recipe_id == "passwordless"
                        and method.recipe_user_id.get_as_string() == canonical_id
                    )
                )
            ]
            emails = sorted({cast(str, method.email).strip().lower() for method in methods})
            # Only the active tenant's pointer and methods establish email evidence.
            email = (
                emails[0] if canonical_present and len(emails) == 1
                else None if canonical_present
                else email.strip().lower() if email and email.strip().lower() in emails
                else emails[0] if len(emails) == 1 else None
            )
        if email:
            claims["email"] = email
            matching_methods = [
                method for method in tenant_methods
                if method.email and method.email.strip().lower() == email.strip().lower()
            ]
            # Imported Core state supersedes historical (possibly merged) profile evidence.
            claims["email_verified"] = (
                any(method.verified for method in matching_methods)
                if matching_methods
                else not migrated and is_rownd_email_verified(verified_data.get("email"), email)
            )

    if "phone" in scopes:
        phone_number = first_string(rownd_data.get("phone_number")) or (
            user.phone_numbers[0] if user.phone_numbers else None
        )
        if phone_number:
            claims["phone_number"] = phone_number
            claims["phone_number_verified"] = is_oauth_claim_verified(
                verified_data.get("phone_number"),
                phone_number,
                any(
                    method.phone_number == phone_number and method.verified
                    for method in tenant_methods
                ),
            )

    if "profile" in scopes:
        given_name = first_string(rownd_data.get("first_name"))
        family_name = first_string(rownd_data.get("last_name"))
        name = " ".join(item for item in [given_name, family_name] if item)
        if name:
            claims["name"] = name
        if given_name:
            claims["given_name"] = given_name
        if family_name:
            claims["family_name"] = family_name
        if isinstance(rownd_data.get("updated_at"), str):
            claims["updated_at"] = rownd_data["updated_at"]
    return claims


def pick_oauth_user_info_rownd_claims(payload: JsonDict) -> JsonDict:
    return {
        key: payload[key]
        for key in [
            "app_user_id",
            "auth_level",
            "is_verified_user",
            "is_anonymous",
            "anonymous_id",
            ROWND_JWT_CLAIMS["app_user_id"],
            ROWND_JWT_CLAIMS["auth_level"],
            ROWND_JWT_CLAIMS["is_verified_user"],
            ROWND_JWT_CLAIMS["is_anonymous"],
        ]
        if key in payload
    }


def is_oauth_claim_verified(value: object, expected_value: str, fallback: bool) -> bool:
    return value is True or value == expected_value or fallback


def is_rownd_email_verified(value: object, email: str) -> bool:
    return not is_supertokens_fake_email(email) and (
        value is True or (isinstance(value, str) and value.strip().lower() == email.strip().lower())
    )


def map_rownd_user_to_supertokens(
    rownd_user: JsonDict,
    tenant_id: Optional[str] = None,
    migration_complete: bool = False,
) -> JsonDict:
    rownd_user = normalize_optional_identities(rownd_user)
    login_methods = []
    data = as_json_dict(rownd_user.get("data"))
    verified_data = as_json_dict(rownd_user.get("verified_data"))
    if not data.get("user_id"):
        raise RowndPluginError("Rownd user has no user_id")

    google_id = provider_subject(rownd_user, "google")
    if isinstance(google_id, str) and google_id:
        login_methods.append(
            {
                "recipeId": "thirdparty",
                "thirdPartyId": "google",
                "thirdPartyUserId": google_id,
                "email": build_supertokens_fake_email(google_id, "google"),
                "isVerified": False,
                **({"tenantIds": [tenant_id]} if tenant_id else {}),
            }
        )
    apple_id = provider_subject(rownd_user, "apple")
    if isinstance(apple_id, str) and apple_id:
        login_methods.append(
            {
                "recipeId": "thirdparty",
                "thirdPartyId": "apple",
                "thirdPartyUserId": apple_id,
                "email": build_supertokens_fake_email(apple_id, "apple"),
                "isVerified": False,
                **({"tenantIds": [tenant_id]} if tenant_id else {}),
            }
        )
    if data.get("phone_number"):
        login_methods.append(
            {
                "recipeId": "passwordless",
                "phoneNumber": core_phone_number(cast(str, data["phone_number"])),
                "isVerified": verified_data.get("phone_number") is True or (
                    isinstance(verified_data.get("phone_number"), str)
                    and cast(str, verified_data["phone_number"]).strip()
                    == cast(str, data["phone_number"]).strip()
                ),
                **({"tenantIds": [tenant_id]} if tenant_id else {}),
            }
        )
    email = data.get("email")
    if isinstance(email, str) and email:
        login_methods.append(
            {
                "recipeId": "passwordless",
                "email": email,
                "isVerified": is_rownd_email_verified(verified_data.get("email"), email),
                **({"tenantIds": [tenant_id]} if tenant_id else {}),
            }
        )
    if not login_methods:
        auth_level = rownd_user.get("auth_level")
        third_party_id = (
            GUEST_AUTH_METHOD_ID if auth_level == GUEST_AUTH_METHOD_ID else INSTANT_AUTH_METHOD_ID
        )
        login_methods.append(
            {
                "recipeId": "thirdparty",
                "thirdPartyId": third_party_id,
                "thirdPartyUserId": data["user_id"],
                "email": "%s@anonymous.local" % data["user_id"],
                "isVerified": False,
                **({"tenantIds": [tenant_id]} if tenant_id else {}),
            }
        )
    login_methods[0]["isPrimary"] = True
    return {
        "externalUserId": data["user_id"],
        "loginMethods": login_methods,
        "userMetadata": build_rownd_user_metadata(rownd_user, migration_complete),
    }


def build_rownd_user_metadata(rownd_user: JsonDict, migration_complete: bool = False) -> JsonDict:
    def without_policy(fields: JsonDict) -> JsonDict:
        return {key: value for key, value in fields.items() if not is_sign_in_method_operational_metadata_key(key)}

    metadata = without_policy(as_json_dict(rownd_user.get("meta")))
    metadata["original_rownd_user"] = {
        **rownd_user,
        **{key: without_policy(value) for key in ("meta", "data") if isinstance(value := rownd_user.get(key), dict)},
    }
    if migration_complete:
        metadata["rownd_migration_complete"] = True
    data = as_json_dict(rownd_user.get("data"))
    for key, value in data.items():
        if not is_identity_field(key) and not is_sign_in_method_operational_metadata_key(key) and value is not None:
            metadata[key] = value
    return metadata


def is_guest_account_info(account_info: AccountInfoWithRecipeId) -> bool:
    third_party = getattr(account_info, "third_party", None)
    return getattr(account_info, "recipe_id", None) == "thirdparty" and getattr(
        third_party, "id", None
    ) in {GUEST_AUTH_METHOD_ID, INSTANT_AUTH_METHOD_ID}


def does_account_info_match_auth_method(
    user: User, account_info: AccountInfoWithRecipeId, tenant_id: str
) -> bool:
    normalized_email = account_info.email.lower() if account_info.email else None
    if normalized_email:
        return any(
            not is_guest_login_method(method)
            and tenant_id in method.tenant_ids
            and method.verified
            and method.email
            and method.email.lower() == normalized_email
            for method in user.login_methods
        )
    if getattr(account_info, "phone_number", None):
        return any(
            not is_guest_login_method(method)
            and tenant_id in method.tenant_ids
            and method.verified
            and method.phone_number == account_info.phone_number
            for method in user.login_methods
        )
    return False


def has_verified_matching_email_login_method(
    user: User, account_info: AccountInfoWithRecipeId, tenant_id: str
) -> bool:
    if not account_info.email:
        return False
    incoming_third_party = getattr(account_info, "third_party", None)
    if account_info.recipe_id == "thirdparty" and incoming_third_party is not None:
        for method in user.login_methods:
            existing_third_party = method.third_party
            if (
                method.recipe_id == "thirdparty"
                and tenant_id in method.tenant_ids
                and existing_third_party is not None
                and existing_third_party.id == incoming_third_party.id
                and existing_third_party.user_id != incoming_third_party.user_id
            ):
                return False
    normalized_email = account_info.email.lower()
    for method in user.login_methods:
        if (
            is_guest_login_method(method)
            or tenant_id not in method.tenant_ids
            or not method.verified
            or not method.email
            or method.email.lower() != normalized_email
        ):
            continue
        if method.recipe_id != account_info.recipe_id:
            return True
        if method.recipe_id == "thirdparty":
            existing_third_party = method.third_party
            if (
                existing_third_party is not None
                and incoming_third_party is not None
                and existing_third_party.id != incoming_third_party.id
            ):
                return True
    return False


async def list_email_account_link_candidates(
    account_info: AccountInfoWithRecipeId, tenant_id: str, user_context: UserContext, *, canonical: bool,
) -> List[User]:
    third_party = account_info.third_party if canonical else None
    users = await list_users_by_account_info(
        tenant_id,
        AccountInfoInput(
            email=account_info.email,
            third_party=third_party,
        ),
        True,
        user_context,
    )
    if third_party is None or account_info.email is None:
        return users
    # Match the SDK union query to reuse its request cache, then keep the email-only candidates.
    email = account_info.email.strip().lower()
    return [
        user for user in users if any(
            tenant_id in method.tenant_ids and method.email and method.email.strip().lower() == email
            for method in user.login_methods
        )
    ]
