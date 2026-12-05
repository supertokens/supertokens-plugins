from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, TypeVar

from supertokens_python.recipe.session import SessionContainer
from supertokens_python.types import RecipeUserId, User
from supertokens_python.types.base import UserContext

from .disconnected_sign_in_identities import PolicyGate, PolicyPresence
from .session_authentication import PasswordlessAuthentication

THIRD_PARTY_AUTHENTICATION = "_rowndThirdPartyAuthentication"
PASSWORDLESS_ISSUANCE = "_rowndPasswordlessIssuance"
PASSWORDLESS_LINK_CANDIDATE = "_rowndPasswordlessLinkCandidate"
MIGRATION_REQUEST_ID = "rowndMigrationRequestId"
_Operation = TypeVar("_Operation")


def get_operation(context: UserContext, key: str, kind: type[_Operation]) -> Optional[_Operation]:
    operation = context.get(key)
    return operation if isinstance(operation, kind) else None


@dataclass(frozen=True)
class ThirdPartyAuthentication:
    user: User
    recipe_user_id: RecipeUserId
    tenant_id: str
    provider_id: str
    provider_user_id: str


@dataclass
class ThirdPartyOperation:
    actual: Optional[ThirdPartyAuthentication] = None
    sessions: list[SessionContainer] = field(default_factory=list)
    policy_gate: Optional[PolicyGate] = None
    checked_identity: Optional[tuple[str, str, str]] = None
    automatic_link: Optional[tuple[str, str]] = None
    standalone_candidate: Optional[str] = None


@dataclass
class PasswordlessIssuance:
    linking_session: Optional[SessionContainer] = None
    consumed: Optional[PasswordlessAuthentication] = None
    session: Optional[SessionContainer] = None
    policy_gate: Optional[PolicyGate] = None
    inspections: Optional[dict[str, PolicyPresence]] = None

    def remember_inspection(self, user_id: str, presence: PolicyPresence) -> None:
        if self.inspections is None:
            self.inspections = {}
        self.inspections[user_id] = presence
