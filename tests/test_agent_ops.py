"""Tests for P1 agent operations: owner lock stop-on-revoke and task contracts."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from ai_research_template.agent_ops import validate_task_contract, verify_owner_lock


def test_owner_lock_stops_on_revoked_expired_or_mismatched_claim(
    tmp_path: Path,
) -> None:
    owner_file = tmp_path / "owner.json"
    now = datetime(2026, 12, 4, 12, 30, 0, tzinfo=UTC)

    valid = {
        "active": True,
        "owner": "mcp:launch:writer-1",
        "branch": "vnext/neon-mvp-20261204",
        "expires_utc": "2026-12-04T14:30:00Z",
    }
    owner_file.write_text(json.dumps(valid), encoding="utf-8")
    ok = verify_owner_lock(
        owner_file,
        expected_owner="mcp:launch:writer-1",
        expected_branch="vnext/neon-mvp-20261204",
        now_utc=now,
    )
    assert ok.allowed

    # Revoked claim (auto-resume MUST stop read-only)
    revoked = {**valid, "active": False}
    owner_file.write_text(json.dumps(revoked), encoding="utf-8")
    res_revoked = verify_owner_lock(
        owner_file,
        expected_owner="mcp:launch:writer-1",
        expected_branch="vnext/neon-mvp-20261204",
        now_utc=now,
    )
    assert not res_revoked.allowed
    assert "revoked" in res_revoked.reason

    # Expired claim
    expired = {**valid, "expires_utc": "2026-12-04T12:00:00Z"}
    owner_file.write_text(json.dumps(expired), encoding="utf-8")
    res_expired = verify_owner_lock(
        owner_file,
        expected_owner="mcp:launch:writer-1",
        expected_branch="vnext/neon-mvp-20261204",
        now_utc=now,
    )
    assert not res_expired.allowed
    assert "expired" in res_expired.reason

    # Owner mismatch
    owner_file.write_text(json.dumps(valid), encoding="utf-8")
    res_mismatch = verify_owner_lock(
        owner_file,
        expected_owner="mcp:launch:other-writer",
        expected_branch="vnext/neon-mvp-20261204",
        now_utc=now,
    )
    assert not res_mismatch.allowed


def test_task_contract_validation() -> None:
    good = {
        "question": "vNext 縦断 MVP の run 不変性とオフライン連携を成立させるか",
        "scope": "isolated research-template worktree only",
        "base_sha": "1e59eed68ff4932ad03b12ef6230a36837c94bef",
        "owner": "mcp:launch:writer-1",
        "worktree": "/tmp/worktree",
        "budget_minutes": 35,
        "stop_conditions": ["owner revoked", "quota exhausted"],
        "acceptance_criteria": ["pytest passes", "no push"],
        "scientific_decision_owner": "researcher",
        "max_writers_per_worktree": 1,
    }
    assert validate_task_contract(good).ok

    bad = {**good, "scientific_decision_owner": "agent", "max_writers_per_worktree": 2}
    res = validate_task_contract(bad)
    assert not res.ok
    assert len(res.errors) == 2
