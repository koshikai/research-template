"""Agent operation contracts: task contracts and owner-lock enforcement."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class OwnerCheckResult:
    """Result of checking ``owner.json`` before writes, commits, or auto-resume."""

    allowed: bool
    reason: str
    owner: str | None = None
    branch: str | None = None
    expires_utc: str | None = None


@dataclass(frozen=True)
class TaskContractReport:
    """Validation result for a task contract."""

    ok: bool
    errors: list[str] = field(default_factory=list)


def verify_owner_lock(
    owner_path: Path,
    *,
    expected_owner: str,
    expected_branch: str,
    now_utc: datetime | None = None,
) -> OwnerCheckResult:
    """Verify owner.json active flag, owner match, branch match, and expiry.

    Returns ``allowed=False`` on revoked, mismatched, expired, or missing claim so
    that writers and auto-resume handlers must stop in read-only mode.
    """
    if not owner_path.is_file():
        return OwnerCheckResult(allowed=False, reason="owner.json missing")
    try:
        payload = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return OwnerCheckResult(allowed=False, reason=f"owner.json unreadable: {exc}")

    if not isinstance(payload, dict):
        return OwnerCheckResult(allowed=False, reason="owner.json is not a JSON object")

    owner = payload.get("owner")
    branch = payload.get("branch")
    expires_raw = payload.get("expires_utc")
    owner_str = str(owner) if owner is not None else None
    branch_str = str(branch) if branch is not None else None
    exp_str = str(expires_raw) if expires_raw is not None else None

    rejection: str | None = None
    if payload.get("active") is not True:
        rejection = "owner claim revoked (active != true); stop read-only"
    elif owner != expected_owner:
        rejection = f"owner mismatch: expected {expected_owner!r}, got {owner!r}"
    elif branch != expected_branch:
        rejection = f"branch mismatch: expected {expected_branch!r}, got {branch!r}"
    elif not isinstance(expires_raw, str):
        rejection = "expires_utc missing or invalid"
    else:
        try:
            expires_at = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
        except ValueError as exc:
            rejection = f"invalid expires_utc format: {exc}"
        else:
            current = now_utc if now_utc is not None else datetime.now(UTC)
            if current >= expires_at:
                rejection = (
                    f"owner claim expired at {expires_at.isoformat()} "
                    f"(now={current.isoformat()}); stop read-only"
                )

    if rejection is not None:
        return OwnerCheckResult(
            allowed=False,
            reason=rejection,
            owner=owner_str,
            branch=branch_str,
            expires_utc=exp_str,
        )

    return OwnerCheckResult(
        allowed=True,
        reason="owner claim active and valid",
        owner=owner_str,
        branch=branch_str,
        expires_utc=exp_str,
    )


def validate_task_contract(contract: dict[str, Any]) -> TaskContractReport:
    """Validate an agent task contract (question, scope, base, owner, budget, stop)."""
    errors: list[str] = []
    if not isinstance(contract, dict):
        return TaskContractReport(ok=False, errors=["Task contract must be an object"])

    for key in ("question", "scope", "owner", "worktree"):
        val = contract.get(key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"Task contract requires non-empty string: {key}")

    base_sha = contract.get("base_sha")
    if not isinstance(base_sha, str) or not HEX40_RE.match(base_sha):
        errors.append("Task contract base_sha must be a 40-char lowercase hex SHA")

    budget = contract.get("budget_minutes")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
        errors.append("Task contract budget_minutes must be a positive integer")

    for list_key in ("stop_conditions", "acceptance_criteria"):
        val = contract.get(list_key)
        if (
            not isinstance(val, list)
            or not val
            or not all(isinstance(x, str) and x.strip() for x in val)
        ):
            errors.append(
                f"Task contract {list_key} must be a non-empty list of strings"
            )

    if contract.get("scientific_decision_owner") != "researcher":
        errors.append(
            "Task contract must assign scientific_decision_owner == 'researcher'"
        )
    if contract.get("max_writers_per_worktree") != 1:
        errors.append("Task contract must enforce max_writers_per_worktree == 1")

    return TaskContractReport(ok=not errors, errors=errors)
