"""Host-Managed Connector Credential Vault for Digital Employees (DE-4).

Provides host-side secret encryption, deterministic SHA-256 digests, safe
redacted hints (e.g. ``whsec_ab…89``), and fail-closed per-manager action
authorization (``("allow" | "ask" | "deny", reason)``).

Security invariants:
- Raw secrets and ``secret_ciphertext`` are NEVER exposed in API responses,
  public credential views, or log output.
- Access is fail-closed: unknown policy, ``off`` policy, empty
  ``allowed_managers``, or unlisted ``manager_id`` always yields ``"deny"``.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from ..db import employee_collab_and_connectors as db_collab

_CIPHERTEXT_PREFIX = "fernet:v1:"
_PROCESS_FALLBACK_KEY: bytes = Fernet.generate_key()

_PUBLIC_CREDENTIAL_FIELDS: tuple[str, ...] = (
    "credential_id",
    "connector_kind",
    "display_name",
    "secret_digest",
    "secret_hint",
    "allowed_managers",
    "action_policy",
    "rotated_at",
    "created_at",
)


class ActionPolicy(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    OFF = "off"


class AuthDecision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class ConnectorVaultError(ValueError):
    """Typed validation or cryptographic error for connector credentials."""


def parse_action_policy(value: ActionPolicy | str) -> ActionPolicy:
    if isinstance(value, ActionPolicy):
        return value
    try:
        return ActionPolicy(str(value).strip().lower())
    except ValueError:
        allowed = ", ".join(item.value for item in ActionPolicy)
        raise ConnectorVaultError(f"unsupported action_policy {value!r}; expected one of: {allowed}") from None


def _derive_fernet(host_key: str | bytes | None = None) -> Fernet:
    if host_key is None:
        env_key = os.environ.get("LOOPER_CONNECTOR_VAULT_KEY", "").strip()
        if env_key:
            material = env_key.encode("utf-8")
        else:
            return Fernet(_PROCESS_FALLBACK_KEY)
    elif isinstance(host_key, bytes):
        material = host_key
    else:
        material = str(host_key).encode("utf-8")
    if not material:
        return Fernet(_PROCESS_FALLBACK_KEY)
    digest = hashlib.sha256(b"looper-connector-vault-v1:" + material).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def compute_secret_digest(raw_secret: str) -> str:
    """Return a non-reversible SHA-256 fingerprint for rotation tracking."""
    if not isinstance(raw_secret, str) or not raw_secret.strip():
        raise ConnectorVaultError("secret must be a non-empty string")
    return "sha256:" + hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()


def make_secret_hint(raw_secret: str) -> str:
    """Build a redacted hint such as ``whsec_ab…89`` without leaking the secret."""
    if not isinstance(raw_secret, str) or not raw_secret.strip():
        raise ConnectorVaultError("secret must be a non-empty string")
    cleaned = raw_secret.strip()
    if len(cleaned) <= 4:
        return "****"
    if "_" in cleaned:
        prefix, _, rest = cleaned.partition("_")
        if 1 <= len(prefix) <= 8 and len(rest) >= 6:
            return f"{prefix}_{rest[:2]}…{rest[-2:]}"
    if len(cleaned) <= 10:
        return f"{cleaned[:2]}…{cleaned[-2:]}"
    return f"{cleaned[:4]}…{cleaned[-2:]}"


def encrypt_secret(raw_secret: str, *, host_key: str | bytes | None = None) -> str:
    """Encrypt ``raw_secret`` on the host using domain-separated Fernet."""
    if not isinstance(raw_secret, str) or not raw_secret.strip():
        raise ConnectorVaultError("secret must be a non-empty string")
    token = _derive_fernet(host_key).encrypt(raw_secret.encode("utf-8")).decode("ascii")
    return f"{_CIPHERTEXT_PREFIX}{token}"


def decrypt_secret(ciphertext: str, *, host_key: str | bytes | None = None) -> str:
    """Host-internal decryption helper (never exposed via API)."""
    if not isinstance(ciphertext, str) or not ciphertext.startswith(_CIPHERTEXT_PREFIX):
        raise ConnectorVaultError("invalid connector credential ciphertext format")
    token = ciphertext[len(_CIPHERTEXT_PREFIX):].encode("ascii")
    try:
        return _derive_fernet(host_key).decrypt(token).decode("utf-8")
    except (InvalidToken, UnicodeError):
        raise ConnectorVaultError("unable to decrypt connector credential with current host key") from None


def sanitize_credential_view(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return strictly public credential metadata, stripping any secret material."""
    raw_managers = record.get("allowed_managers")
    if raw_managers is None and "allowed_managers_json" in record:
        loaded = record.get("allowed_managers_json")
        if isinstance(loaded, str):
            try:
                raw_managers = json.loads(loaded)
            except ValueError:
                raw_managers = []
        else:
            raw_managers = loaded
    allowed_managers = (
        [str(item) for item in raw_managers if str(item).strip()]
        if isinstance(raw_managers, Sequence) and not isinstance(raw_managers, (str, bytes))
        else []
    )
    return {
        "credential_id": str(record.get("credential_id") or ""),
        "connector_kind": str(record.get("connector_kind") or ""),
        "display_name": str(record.get("display_name") or ""),
        "secret_digest": str(record.get("secret_digest") or ""),
        "secret_hint": str(record.get("secret_hint") or ""),
        "allowed_managers": allowed_managers,
        "action_policy": str(record.get("action_policy") or ActionPolicy.ASK.value),
        "rotated_at": record.get("rotated_at"),
        "created_at": record.get("created_at"),
    }


def _extract_allowed_managers(credential: Mapping[str, Any]) -> frozenset[str]:
    raw = credential.get("allowed_managers")
    if raw is None and "allowed_managers_json" in credential:
        loaded = credential.get("allowed_managers_json")
        if isinstance(loaded, str):
            try:
                raw = json.loads(loaded)
            except ValueError:
                raw = []
        else:
            raw = loaded
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return frozenset()
    return frozenset(str(item).strip() for item in raw if str(item).strip() and str(item).strip() != "*")


def authorize_connector_action(
    credential: Mapping[str, Any],
    manager_id: str,
) -> tuple[str, str]:
    """Evaluate per-manager access gate for a host-managed connector credential.

    Returns ``(decision, reason)`` where ``decision`` is ``"allow"``, ``"ask"``,
    or ``"deny"``. Always fails closed when policy is ``"off"``, unknown, or
    when ``manager_id`` is not explicitly listed in ``allowed_managers``.
    """
    cleaned_mgr = (manager_id or "").strip()
    if not cleaned_mgr:
        return AuthDecision.DENY.value, "manager_id is required"

    policy_raw = str(credential.get("action_policy") or "").strip().lower()
    if policy_raw == ActionPolicy.OFF.value:
        return AuthDecision.DENY.value, "connector action_policy is off"
    if policy_raw not in (ActionPolicy.ALLOW.value, ActionPolicy.ASK.value):
        return AuthDecision.DENY.value, f"unsupported action_policy {policy_raw!r}"

    allowed = _extract_allowed_managers(credential)
    if not allowed:
        return AuthDecision.DENY.value, "no managers are authorized for this credential"
    if cleaned_mgr not in allowed:
        return AuthDecision.DENY.value, f"manager {cleaned_mgr!r} is not in allowed_managers"

    if policy_raw == ActionPolicy.ALLOW.value:
        return AuthDecision.ALLOW.value, f"manager {cleaned_mgr!r} authorized under allow policy"
    return AuthDecision.ASK.value, f"manager {cleaned_mgr!r} requires operator confirmation (ask policy)"


async def upsert_credential(
    *,
    connector_kind: str,
    display_name: str,
    secret: str,
    allowed_managers: Sequence[str] = (),
    action_policy: ActionPolicy | str = ActionPolicy.ASK,
    credential_id: str | None = None,
    host_key: str | bytes | None = None,
    pool=None,
) -> dict[str, Any]:
    """Encrypt and store/rotate a connector credential, returning safe metadata only."""
    kind = (connector_kind or "").strip().lower()
    name = (display_name or "").strip()
    if not kind:
        raise ConnectorVaultError("connector_kind must be non-empty")
    if not name:
        raise ConnectorVaultError("display_name must be non-empty")
    policy = parse_action_policy(action_policy)

    digest = compute_secret_digest(secret)
    hint = make_secret_hint(secret)
    ciphertext = encrypt_secret(secret, host_key=host_key)

    persisted = await db_collab.upsert_connector_credential(
        connector_kind=kind,
        display_name=name,
        secret_digest=digest,
        secret_ciphertext=ciphertext,
        secret_hint=hint,
        allowed_managers=allowed_managers,
        action_policy=policy.value,
        credential_id=credential_id,
        pool=pool,
    )
    return sanitize_credential_view(persisted)


async def list_credentials(
    *,
    connector_kind: str | None = None,
    manager_id: str | None = None,
    limit: int = 100,
    pool=None,
) -> list[dict[str, Any]]:
    rows = await db_collab.list_connector_credentials(
        connector_kind=connector_kind.strip().lower() if isinstance(connector_kind, str) and connector_kind.strip() else None,
        manager_id=manager_id.strip() if isinstance(manager_id, str) and manager_id.strip() else None,
        limit=limit,
        pool=pool,
    )
    return [sanitize_credential_view(row) for row in rows]


async def delete_credential(
    credential_id: str,
    *,
    pool=None,
) -> dict[str, Any]:
    cid = (credential_id or "").strip()
    if not cid:
        raise ConnectorVaultError("credential_id must be non-empty")
    deleted = await db_collab.delete_connector_credential(cid, pool=pool)
    if deleted is None:
        raise LookupError(f"connector credential {cid!r} not found")
    return sanitize_credential_view(deleted)


async def authorize_credential(
    credential_id: str,
    manager_id: str,
    *,
    pool=None,
) -> dict[str, Any]:
    cid = (credential_id or "").strip()
    if not cid:
        raise ConnectorVaultError("credential_id must be non-empty")
    cred = await db_collab.get_connector_credential(cid, include_secret=False, pool=pool)
    if cred is None:
        raise LookupError(f"connector credential {cid!r} not found")
    decision, reason = authorize_connector_action(cred, manager_id)
    return {
        "credential_id": cred["credential_id"],
        "manager_id": (manager_id or "").strip(),
        "decision": decision,
        "reason": reason,
        "credential": sanitize_credential_view(cred),
    }
