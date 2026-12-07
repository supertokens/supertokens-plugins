from dataclasses import dataclass
from enum import Enum
from typing import Dict, Literal, Optional

from .types import MigrationStage


class MigrationErrorReason(str, Enum):
    ROWND_USER_NOT_FOUND = "ROWND_USER_NOT_FOUND"
    LEGACY_USER_NOT_FOUND = "LEGACY_USER_NOT_FOUND"
    PLUGIN_CONFIGURATION_INVALID = "PLUGIN_CONFIGURATION_INVALID"
    ROWND_USER_DISABLED = "ROWND_USER_DISABLED"
    TOKEN_MISSING = "TOKEN_MISSING"
    TOKEN_MALFORMED = "TOKEN_MALFORMED"
    TOKEN_EXPIRED = "TOKEN_EXPIRED"
    TOKEN_NOT_ACTIVE = "TOKEN_NOT_ACTIVE"
    TOKEN_CLAIMS_INVALID = "TOKEN_CLAIMS_INVALID"
    TOKEN_KID_UNKNOWN = "TOKEN_KID_UNKNOWN"
    TOKEN_SIGNATURE_INVALID = "TOKEN_SIGNATURE_INVALID"
    ROWND_USER_ID_MISMATCH = "ROWND_USER_ID_MISMATCH"
    SOURCE_IDENTITY_INVALID = "SOURCE_IDENTITY_INVALID"
    IDENTITY_AMBIGUOUS = "IDENTITY_AMBIGUOUS"
    IDENTITY_OWNED_BY_ANOTHER_USER = "IDENTITY_OWNED_BY_ANOTHER_USER"
    MAPPING_CONFLICT = "MAPPING_CONFLICT"
    RAW_USER_ID_COLLISION = "RAW_USER_ID_COLLISION"
    PRIMARY_ACCOUNT_MERGE_REQUIRED = "PRIMARY_ACCOUNT_MERGE_REQUIRED"
    MIGRATION_STATE_INVALID = "MIGRATION_STATE_INVALID"
    ROWND_UNAVAILABLE = "ROWND_UNAVAILABLE"
    CORE_UNAVAILABLE = "CORE_UNAVAILABLE"
    CORE_CAPABILITY_REQUIRED = "CORE_CAPABILITY_REQUIRED"
    MIGRATION_INCOMPLETE = "MIGRATION_INCOMPLETE"
    DISCONNECT_RESTORATION_BLOCKED = "DISCONNECT_RESTORATION_BLOCKED"
    SESSION_CREATION_FAILED = "SESSION_CREATION_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True)
class MigrationErrorDetails:
    http_status: int
    retryable: bool
    message: str


MIGRATION_ERROR_DETAILS: Dict[MigrationErrorReason, MigrationErrorDetails] = {
    MigrationErrorReason.DISCONNECT_RESTORATION_BLOCKED: MigrationErrorDetails(
        409, False, "Migration and reconciliation are unavailable for accounts with disconnected sign-in methods"
    ),
    MigrationErrorReason.ROWND_USER_NOT_FOUND: MigrationErrorDetails(
        401, False, "User not found in Rownd"
    ),
    MigrationErrorReason.LEGACY_USER_NOT_FOUND: MigrationErrorDetails(
        410, False, "Your previous session could not be restored. Please sign in again."
    ),
    MigrationErrorReason.PLUGIN_CONFIGURATION_INVALID: MigrationErrorDetails(
        500, False, "The Rownd plugin configuration is invalid"
    ),
    MigrationErrorReason.ROWND_USER_DISABLED: MigrationErrorDetails(
        401, False, "The Rownd user is disabled"
    ),
    MigrationErrorReason.TOKEN_MISSING: MigrationErrorDetails(
        401, False, "Authorization token is required"
    ),
    MigrationErrorReason.TOKEN_MALFORMED: MigrationErrorDetails(
        401, False, "Authorization token is malformed"
    ),
    MigrationErrorReason.TOKEN_EXPIRED: MigrationErrorDetails(
        401, False, "Authorization token has expired"
    ),
    MigrationErrorReason.TOKEN_NOT_ACTIVE: MigrationErrorDetails(
        401, False, "Authorization token is not active"
    ),
    MigrationErrorReason.TOKEN_CLAIMS_INVALID: MigrationErrorDetails(
        401, False, "Authorization token claims are invalid"
    ),
    MigrationErrorReason.TOKEN_KID_UNKNOWN: MigrationErrorDetails(
        401, False, "Authorization token key is unknown"
    ),
    MigrationErrorReason.TOKEN_SIGNATURE_INVALID: MigrationErrorDetails(
        401, False, "Authorization token signature is invalid"
    ),
    MigrationErrorReason.ROWND_USER_ID_MISMATCH: MigrationErrorDetails(
        403, False, "The token does not belong to the Rownd user"
    ),
    MigrationErrorReason.SOURCE_IDENTITY_INVALID: MigrationErrorDetails(
        422, False, "The Rownd identity data is invalid"
    ),
    # Native clients interpret migration HTTP 409 as an existing session, not a failure.
    MigrationErrorReason.IDENTITY_AMBIGUOUS: MigrationErrorDetails(
        422, False, "The Rownd identity resolves to multiple users"
    ),
    MigrationErrorReason.IDENTITY_OWNED_BY_ANOTHER_USER: MigrationErrorDetails(
        422, False, "The Rownd identity belongs to another user"
    ),
    MigrationErrorReason.MAPPING_CONFLICT: MigrationErrorDetails(
        422, False, "The Rownd identity is linked to another user"
    ),
    MigrationErrorReason.RAW_USER_ID_COLLISION: MigrationErrorDetails(
        422, False, "The Rownd user ID conflicts with an existing user"
    ),
    MigrationErrorReason.PRIMARY_ACCOUNT_MERGE_REQUIRED: MigrationErrorDetails(
        422, False, "Migration requires merging primary accounts"
    ),
    MigrationErrorReason.MIGRATION_STATE_INVALID: MigrationErrorDetails(
        422, False, "The persisted migration state is invalid"
    ),
    MigrationErrorReason.ROWND_UNAVAILABLE: MigrationErrorDetails(
        503, True, "Rownd is temporarily unavailable"
    ),
    MigrationErrorReason.CORE_UNAVAILABLE: MigrationErrorDetails(
        503, True, "SuperTokens Core is temporarily unavailable"
    ),
    MigrationErrorReason.CORE_CAPABILITY_REQUIRED: MigrationErrorDetails(
        503, False, "SuperTokens Core does not support the required migration operation"
    ),
    MigrationErrorReason.MIGRATION_INCOMPLETE: MigrationErrorDetails(
        503, True, "Migration could not be completed"
    ),
    MigrationErrorReason.SESSION_CREATION_FAILED: MigrationErrorDetails(
        503, True, "Migration completed but session creation failed"
    ),
    MigrationErrorReason.INTERNAL_ERROR: MigrationErrorDetails(
        500, True, "Migration failed due to an internal error"
    ),
}


class RowndSignInMethodError(Exception):
    def __init__(
        self, error_code: str, http_status: Literal[403, 409, 404], message: str,
        reauthentication: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.http_status = http_status
        self.reauthentication = reauthentication


class DisconnectedSignInMethodError(Exception):
    def __init__(
        self,
        code: Literal[
            "SIGN_IN_METHOD_DISCONNECTED", "DISCONNECT_POLICY_INVALID",
            "DISCONNECT_OWNER_CHANGED", "DISCONNECT_RESTORATION_BLOCKED",
        ],
        owner_id: Optional[str] = None,
    ) -> None:
        super().__init__({
            "SIGN_IN_METHOD_DISCONNECTED": "This sign-in method is disconnected from this account",
            "DISCONNECT_POLICY_INVALID": "Sign-in method policy requires account review",
            "DISCONNECT_OWNER_CHANGED": "Sign-in method ownership changed; retry after account review",
            "DISCONNECT_RESTORATION_BLOCKED": "Migration and reconciliation are unavailable for accounts with disconnected sign-in methods",
        }[code])
        self.code = code
        self.owner_id = owner_id


class MigrationError(Exception):
    reason: MigrationErrorReason
    http_status: int
    retryable: bool
    public_message: str
    stage: MigrationStage

    def __init__(
        self,
        reason: MigrationErrorReason,
        stage: MigrationStage,
        internal_cause: Optional[BaseException] = None,
    ):
        details = MIGRATION_ERROR_DETAILS[reason]
        super().__init__(details.message)
        self.reason = reason
        self.http_status = details.http_status
        self.retryable = details.retryable
        self.public_message = details.message
        self.stage = stage
        self._internal_cause = internal_cause

    @property
    def internal_cause(self) -> Optional[BaseException]:
        return self._internal_cause


class RowndPluginError(Exception):
    pass


EmailChangeErrorCode = Literal["CONFLICT", "AMBIGUOUS", "INVALID_EMAIL", "EMAIL_CHANGE_DISABLED"]
EmailChangePublicErrorCode = Literal["EMAIL_CHANGE_EMAIL_UNAVAILABLE"]


class RowndEmailChangeError(Exception):
    def __init__(
        self,
        code: EmailChangeErrorCode,
        http_status: int,
        message: str,
        error_code: Optional[EmailChangePublicErrorCode] = None,
    ):
        super().__init__(message)
        self.code: EmailChangeErrorCode = code
        self.http_status = http_status
        self.error_code: Optional[EmailChangePublicErrorCode] = error_code


EMAIL_CHANGE_COMPLETION_FAILED_MESSAGE = "email change could not be completed; try again"
EMAIL_CHANGE_CLEANUP_INCOMPLETE_MESSAGE = (
    "email change cleanup incomplete; account reconciliation is required"
)
EMAIL_CHANGE_REPLACEMENT_SESSION_FAILED_MESSAGE = (
    "email change completed; sign in again with the verified email"
)


class RowndEmailChangeSessionsRevokedError(RowndEmailChangeError):
    """Email change completion failed after it revoked every session for the user.

    Callers must not assume the client still holds a usable session.
    ``recoverable_recipe_user_id`` is set only when the identity graph was restored,
    so a session for it grants exactly what the revoked initiating session granted.
    """

    sessions_revoked = True

    def __init__(
        self,
        code: EmailChangeErrorCode,
        http_status: int,
        message: str,
        *,
        user_id: str,
        step: str,
        recoverable_recipe_user_id: Optional[str],
        error_code: Optional[EmailChangePublicErrorCode] = None,
    ):
        super().__init__(code, http_status, message, error_code)
        self.user_id = user_id
        self.step = step
        self.recoverable_recipe_user_id = recoverable_recipe_user_id
