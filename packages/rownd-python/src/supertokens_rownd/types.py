from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Protocol, Union
from typing_extensions import NotRequired, TypedDict

from .constants import DEFAULT_ROWND_SCHEMA

JsonPrimitive = Union[str, int, float, bool, None]
JsonValue = Union[JsonPrimitive, "JsonDict", "JsonList"]
JsonDict = Dict[str, JsonValue]
JsonList = List[JsonValue]
RowndSchema = Dict[str, JsonDict]
MigrationStage = Literal[
    "configuration",
    "request_parse",
    "token_validate",
    "rownd_profile_fetch",
    "source_normalize",
    "state_inspect",
    "bulk_import",
    "mapping",
    "account_link",
    "tenant_associate",
    "metadata_finalize",
    "canonical_republish",
    "session_create",
]


class RowndTelemetryClient(Protocol):
    async def record_event(self, event: JsonDict) -> None: ...


@dataclass(frozen=True)
class RowndTokenInfo:
    user_id: str
    # Verified JWT issued-at seconds; required for profiles with a token cutoff.
    iat: Optional[float] = None


class RowndClientProtocol(Protocol):
    async def validate_token(self, token: str) -> Union[str, RowndTokenInfo]: ...

    async def fetch_user_info(self, user_id: str) -> JsonDict: ...

    async def fetch_optional_user_info(self, user_id: str) -> Optional[JsonDict]: ...


@dataclass
class RowndTelemetryConfig:
    provider: str
    token: Optional[str] = None
    dataset: Optional[str] = None
    url: Optional[str] = None
    factory: Optional[Callable[[], RowndTelemetryClient]] = None


class RowndPluginKwargs(TypedDict, total=False):
    rownd_app_key: Optional[str]
    rownd_app_secret: Optional[str]
    rownd_app_id: Optional[str]
    disable_rownd_user_migration: bool
    metadata_mode: Literal["compatibility", "canonical", "dual-write"]
    app_variant_storage: Literal["original", "keys"]
    api_base_path: str
    api_domain: str
    website_domain: str
    app_name: str
    rownd_api_base_url: str
    enable_debug_logs: bool
    telemetry: Union[RowndTelemetryConfig, JsonDict, None]
    client_domains: Dict[str, str]
    schema: RowndSchema
    app_config: JsonDict
    sub_brands: Dict[str, JsonDict]
    cross_device_confirmation_bypass: "RowndCrossDeviceConfirmationBypassConfig"
    rownd_client: Optional[RowndClientProtocol]
    email_change: "RowndEmailChangeConfig"
    connected_sign_in_methods: "RowndConnectedSignInMethodsConfig"
    resolve_config: Optional[Callable[[Dict[str, Any]], Awaitable[JsonDict]]]


class RowndCrossDeviceConfirmationBypassConfig(TypedDict):
    allowed_redirect_paths: List[str]


class RowndEmailChangeConfig(TypedDict, total=False):
    max_session_age_seconds: Optional[float]
    retirement_mode: Literal["observe", "guard", "enforce"]


class RowndConnectedSignInMethodsConfig(TypedDict):
    enabled: bool


class RowndEmailChangeRequestContext(TypedDict):
    rowndExpectedUserId: NotRequired[str]
    rowndExpectedTenantId: NotRequired[str]
    rowndDisplayContext: NotRequired[Literal["browser", "mobile_app", "customer_web_view"]]
    rowndClientDomain: NotRequired[str]
    rowndNativeEmailVerification: NotRequired[bool]


class RowndPendingVerification(TypedDict, total=False):
    id: str
    field: str
    value: str
    created_at: str
    tenantId: str
    purpose: Literal["UPDATE_PASSWORDLESS", "ADD_PASSWORDLESS"]
    initiatingSessionHandle: str
    verificationRecipeUserId: str
    status: Literal["PENDING", "COMMITTING"]


class EmailCredentialState(str, Enum):
    ALLOW = "ALLOW"
    TARGET_COMMITTING = "TARGET_COMMITTING"
    RETIRED = "RETIRED"
    AMBIGUOUS = "AMBIGUOUS"
    MALFORMED = "MALFORMED"


class EmailCredentialReason(str, Enum):
    NO_OWNER = "no_owner"
    CANONICAL = "canonical"
    COMMITTING_TARGET = "committing_target"
    NONCANONICAL = "noncanonical"
    MULTIPLE_OWNERS = "multiple_owners"
    OWNER_CHANGED = "owner_changed"
    METHOD_MISMATCH = "method_mismatch"
    CANONICAL_TOPOLOGY = "canonical_topology"
    SECURITY_METADATA = "security_metadata"


@dataclass(frozen=True)
class ParsedPendingEmailVerification:
    operation_id: str
    tenant_id: str
    normalized_email: str
    purpose: Literal["UPDATE_PASSWORDLESS", "ADD_PASSWORDLESS"]
    verification_recipe_user_id: str


@dataclass(frozen=True)
class ParsedCommittingEmailVerification(ParsedPendingEmailVerification):
    initiating_recipe_user_id: str
    initiating_session_handle: str
    target_canonical_recipe_user_id: str
    retired_methods: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class EmailCredentialAuthorization:
    state: EmailCredentialState
    reason: EmailCredentialReason
    owner_user_id: Optional[str] = None
    recipe_user_id: Optional[str] = None

    @property
    def allowed(self) -> bool:
        return self.state in {
            EmailCredentialState.ALLOW,
            EmailCredentialState.TARGET_COMMITTING,
        }


@dataclass
class RowndPluginConfig:
    rownd_app_key: Optional[str] = None
    rownd_app_secret: Optional[str] = None
    disable_rownd_user_migration: bool = False
    # Must match InputAppInfo.api_base_path. The Python plugin API does not expose app_info.
    api_base_path: str = "/auth"
    # Should match InputAppInfo.api_domain so rewritten Rownd hub links can call the right API host.
    api_domain: str = ""
    # Should match InputAppInfo.website_domain when using passwordless confirmation bypass.
    website_domain: str = ""
    app_name: str = "Application"
    rownd_api_base_url: str = "https://api.rownd.io"
    enable_debug_logs: bool = False
    telemetry: Optional[Union[RowndTelemetryConfig, JsonDict]] = None
    client_domains: Dict[str, str] = field(default_factory=dict)
    schema: RowndSchema = field(default_factory=lambda: dict(DEFAULT_ROWND_SCHEMA))
    app_config: JsonDict = field(default_factory=dict)
    sub_brands: Dict[str, JsonDict] = field(default_factory=dict)
    cross_device_confirmation_bypass: Optional[RowndCrossDeviceConfirmationBypassConfig] = None
    rownd_client: Optional[RowndClientProtocol] = None
    email_change: RowndEmailChangeConfig = field(
        default_factory=lambda: {"max_session_age_seconds": 600, "retirement_mode": "enforce"}
    )
    rownd_app_id: Optional[str] = None
    resolve_config: Optional[Callable[[Dict[str, Any]], Awaitable[JsonDict]]] = None
    # Publish existing owners before enabling canonical. New migrations publish before session issuance.
    metadata_mode: Literal["compatibility", "canonical", "dual-write"] = "compatibility"
    # Where compatibility and dual-write record a newly seen app variant. "original" rewrites
    # original_rownd_user, which a concurrent writer of that object can overwrite (or be
    # overwritten by); "keys" stores one top-level key per variant, which this version reads
    # in every mode. Switch to "keys" only after every instance runs such a version.
    app_variant_storage: Literal["original", "keys"] = "original"
    connected_sign_in_methods: RowndConnectedSignInMethodsConfig = field(
        default_factory=lambda: {"enabled": False}
    )
