from __future__ import annotations

import hashlib
import json
import logging


_logger = logging.getLogger("supertokens_rownd")


def sha256_node_utf8(value: str) -> str:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        # Node converts UTF-16 to UTF-8, replacing unpaired surrogates with U+FFFD.
        encoded = value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def log_policy_event(
    event: str, code: str, step: str, owner_id: str | None = None, *, count: int | None = None,
    tenant_id: str | None = None, provider_id: str | None = None, level: int | None = None,
    attempt_id: str | None = None,
) -> None:
    fields = {"event": event, "code": code, "step": step}
    if owner_id:
        fields["owner_hash"] = sha256_node_utf8(owner_id)
    if tenant_id is not None:
        fields["tenantId"] = tenant_id
    if provider_id is not None:
        fields["providerId"] = provider_id
    if attempt_id is not None:
        fields["attemptId"] = attempt_id
    level = level if level is not None else (
        logging.INFO if code == "OK" else logging.ERROR if code in {
            "DISCONNECT_OWNER_CHANGED", "DISCONNECT_POLICY_INVALID", "SIGN_IN_METHOD_OPERATION_INCOMPLETE",
            "SIGN_IN_METHOD_RECONNECT_CONFLICT",
        } else logging.WARNING
    )
    _logger.log(level, "%s", json.dumps({**fields, **({"count": count} if count is not None else {})}))
