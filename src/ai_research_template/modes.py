"""Execution mode workflows: Exploration, Confirmation pre-freeze, and Promotion.

Key invariants:
- ``run_mode`` (``sandbox`` / ``exploration`` / ``confirmation`` / ``unknown``) is kept
  strictly orthogonal to ``run_state``, document ``layer``, ``evidence_class``, and
  technology profiles.
- Old records without ``run_mode`` read as ``unknown``; no automatic relabeling or
  evidence promotion ever occurs.
- Without a trusted external policy authority adapter, ``execute_confirmation_run`` is
  strictly restricted to explicitly labeled synthetic fixture-only runs
  (``execution_scope == "synthetic_fixture_only"``) and never bypasses frozen/denied
  policies or infers authorization from ``run_mode``.
- In-process ``verify_run`` is an integrity check only, not an independent review.
- Promotion creates a fresh plan draft atomically and exclusively (``os.link``),
  referencing immutable run IDs or lightweight Sandbox records by hash without
  mutating the source, exporting raw/command data, executing code, or publishing.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from ai_research_template.contracts import RunMode
from ai_research_template.run_integrity import (
    MANIFEST_FILENAME,
    ProvenanceOptions,
    RunVerificationError,
    RunVerificationReport,
    _file_sha256,
    fail_run,
    load_run,
    save_artifact,
    verify_run,
)
from ai_research_template.utils import (
    complete_run,
    prepare_output_dir,
    run_provenance,
    save_params,
    save_results,
)

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
EXPLORATION_OUTCOMES = frozenset({"success", "failure", "inconclusive"})
POLICY_STATUSES = frozenset({"active", "frozen", "denied", "fixture_only"})
PROMOTION_TARGET_MODES = frozenset({"exploration", "confirmation"})


class ModeContractError(ValueError):
    """Raised when an exploration, confirmation, or promotion contract is violated."""


class ConfirmationPolicyError(PermissionError):
    """Raised when experiment policy is missing, frozen, denied, or unauthorized."""


@dataclass(frozen=True)
class ExplorationSpec:
    """Lightweight exploration run specification recording conditions and failures."""

    question: str
    conditions: dict[str, Any]
    comparator: str
    seeds: list[int]
    input_source: dict[str, Any] | str
    metrics: dict[str, Any]
    outcome: str = "success"
    failure_reason: str | None = None
    notes: str | None = None


def validate_exploration_spec(spec: ExplorationSpec) -> list[str]:
    """Validate lightweight exploration record fields."""
    errors: list[str] = []
    if not isinstance(spec.question, str) or not spec.question.strip():
        errors.append("Exploration record requires non-empty question")
    if not isinstance(spec.conditions, dict) or not spec.conditions:
        errors.append("Exploration record requires non-empty conditions dict")
    if not isinstance(spec.comparator, str) or not spec.comparator.strip():
        errors.append("Exploration record requires non-empty comparator")
    if not isinstance(spec.seeds, list) or not all(
        isinstance(s, int) and not isinstance(s, bool) for s in spec.seeds
    ):
        errors.append("Exploration record requires list of integer seeds")
    if isinstance(spec.input_source, str):
        if not spec.input_source.strip():
            errors.append("Exploration record input_source string must be non-empty")
    elif isinstance(spec.input_source, dict):
        if not spec.input_source:
            errors.append("Exploration record input_source dict must be non-empty")
    else:
        errors.append("Exploration record requires string or dict input_source")
    if not isinstance(spec.metrics, dict):
        errors.append("Exploration record requires dict metrics")
    if spec.outcome not in EXPLORATION_OUTCOMES:
        errors.append(
            f"Invalid exploration outcome {spec.outcome!r} "
            f"(allowed: {sorted(EXPLORATION_OUTCOMES)})"
        )
    if spec.outcome == "failure" and (
        not isinstance(spec.failure_reason, str) or not spec.failure_reason.strip()
    ):
        errors.append("Failed exploration record must record non-empty failure_reason")
    return errors


def record_exploration_run(  # noqa: PLR0913
    experiment_name: str,
    spec: ExplorationSpec,
    *,
    output_root: Path | str = Path("outputs"),
    repository: Path | str | None = None,
    source_sha: str | None = None,
    backend: str | dict[str, Any] | None = None,
    timestamp: str | None = None,
) -> Path:
    """Persist an immutable lightweight exploration run (including failures)."""
    errors = validate_exploration_spec(spec)
    if errors:
        raise ModeContractError("; ".join(errors))

    run_dir = prepare_output_dir(experiment_name, output_root, timestamp=timestamp)
    input_desc = (
        {"description": spec.input_source}
        if isinstance(spec.input_source, str)
        else dict(spec.input_source)
    )
    params_payload: dict[str, Any] = {
        "run_mode": RunMode.EXPLORATION.value,
        "question": spec.question,
        "conditions": dict(spec.conditions),
        "comparator": spec.comparator,
        "seeds": list(spec.seeds),
        "input_source": input_desc,
    }
    if spec.notes is not None:
        params_payload["notes"] = spec.notes

    metrics_payload: dict[str, Any] = {
        "outcome": spec.outcome,
        "metrics": dict(spec.metrics),
        "failure_reason": spec.failure_reason,
    }
    save_params(params_payload, run_dir)
    save_results(metrics_payload, run_dir)

    inputs_opt: list[dict[str, Any] | str | Path] | None = None
    if isinstance(spec.input_source, dict) and spec.input_source.get("path"):
        inputs_opt = [dict(spec.input_source)]

    prov = run_provenance(
        repository=repository,
        source_sha=source_sha,
        options=ProvenanceOptions(
            seeds=list(spec.seeds),
            inputs=inputs_opt,
            backend=backend or "exploration-local",
            layer="exploration",
            run_mode=RunMode.EXPLORATION.value,
        ),
    )

    record_summary = {
        "schema_version": 1,
        "run_mode": RunMode.EXPLORATION.value,
        "question": spec.question,
        "conditions": dict(spec.conditions),
        "comparator": spec.comparator,
        "seeds": list(spec.seeds),
        "input_source": input_desc,
        "outcome": spec.outcome,
        "failure_reason": spec.failure_reason,
        "metrics": dict(spec.metrics),
    }
    save_artifact(
        run_dir,
        "exploration_record.json",
        json.dumps(record_summary, indent=2, ensure_ascii=False) + "\n",
    )

    if spec.outcome == "failure":
        fail_run(
            run_dir,
            prov,
            reason=spec.failure_reason or "exploration failure",
            error_type="ExplorationFailure",
        )
    else:
        complete_run(run_dir, prov, output_root=output_root)
    return run_dir


@dataclass(frozen=True)
class ExperimentPolicy:
    """Caller-supplied experiment policy snapshot (untrusted without authority adapter).

    ``authoritative`` defaults to ``False``. Even if set, this offline framework has
    no trusted external policy authority adapter and keeps execution fixture-only.
    """

    policy_id: str
    status: str  # "active" | "frozen" | "denied" | "fixture_only"
    allowed_commit_shas: tuple[str, ...] = ()
    reason: str = ""
    authoritative: bool = False


@dataclass(frozen=True)
class ConfirmationAuthorization:
    """Distinct authorization record (``approved`` defaults to ``False``)."""

    authorized_by: str
    authorized_utc: str
    policy_id: str
    scope_note: str
    approved: bool = False


@dataclass(frozen=True)
class ConfirmationPreFreeze:
    """Pre-frozen Confirmation protocol contract."""

    question: str
    population: str
    comparison: str
    metrics: list[dict[str, str]]
    decision_rule: str
    executing_commit: str
    input_refs: list[dict[str, str]]
    authorization: ConfirmationAuthorization | None
    seeds: list[int] = field(default_factory=list)
    source_sha: str | None = None
    is_synthetic_fixture: bool = False


def _enforce_confirmation_policy(
    prefreeze: ConfirmationPreFreeze,
    *,
    policy: ExperimentPolicy | None,
    allow_fixture_only: bool,
) -> None:
    if policy is None:
        raise ConfirmationPolicyError(
            "Authoritative experiment policy is missing; Confirmation execution "
            "refused."
        )
    if policy.status not in POLICY_STATUSES:
        raise ConfirmationPolicyError(
            f"Unknown experiment policy status: {policy.status!r}"
        )
    if policy.status in {"frozen", "denied"}:
        raise ConfirmationPolicyError(
            f"Experiment policy {policy.policy_id!r} is {policy.status!r}; "
            f"Confirmation execution refused ({policy.reason or 'policy block'})."
        )
    if not (allow_fixture_only and prefreeze.is_synthetic_fixture):
        raise ConfirmationPolicyError(
            "No trusted external policy authority adapter is configured; "
            "caller-supplied policy objects cannot authorize real research runs. "
            "Execution is restricted to explicitly labeled synthetic fixture-only "
            "runs (allow_fixture_only=True and is_synthetic_fixture=True)."
        )
    if (
        policy.allowed_commit_shas
        and prefreeze.executing_commit not in policy.allowed_commit_shas
    ):
        raise ConfirmationPolicyError(
            f"Commit {prefreeze.executing_commit!r} is not permitted by policy "
            f"{policy.policy_id!r}."
        )

    if prefreeze.authorization is None or prefreeze.authorization.approved is not True:
        raise ConfirmationPolicyError(
            "Confirmation requires explicit distinct authorization "
            "(never inferred from run_mode='confirmation')."
        )
    if (
        not prefreeze.authorization.authorized_by.strip()
        or not prefreeze.authorization.authorized_utc.strip()
        or not prefreeze.authorization.policy_id.strip()
    ):
        raise ConfirmationPolicyError(
            "Confirmation authorization requires authorized_by, authorized_utc, "
            "and policy_id."
        )
    if prefreeze.authorization.policy_id != policy.policy_id:
        raise ConfirmationPolicyError(
            f"Authorization policy_id ({prefreeze.authorization.policy_id!r}) "
            f"does not match policy ({policy.policy_id!r})."
        )


def validate_confirmation_prefreeze(
    prefreeze: ConfirmationPreFreeze,
    *,
    policy: ExperimentPolicy | None,
    actual_git_commit: str | None,
    actual_git_dirty: bool | None,
    allow_fixture_only: bool = False,
) -> list[str]:
    """Validate pre-frozen Confirmation requirements and policy gates."""
    _enforce_confirmation_policy(
        prefreeze, policy=policy, allow_fixture_only=allow_fixture_only
    )
    errors: list[str] = []

    for label, val in (
        ("question", prefreeze.question),
        ("population", prefreeze.population),
        ("comparison", prefreeze.comparison),
        ("decision_rule", prefreeze.decision_rule),
    ):
        if not isinstance(val, str) or not val.strip():
            errors.append(f"Confirmation pre-freeze requires non-empty {label}")

    if not prefreeze.metrics:
        errors.append("Confirmation pre-freeze requires at least one metric definition")
    else:
        for idx, metric in enumerate(prefreeze.metrics):
            if (
                not isinstance(metric, dict)
                or not str(metric.get("name", "")).strip()
                or not str(metric.get("unit", "")).strip()
                or not str(metric.get("denominator", "")).strip()
            ):
                errors.append(
                    f"Confirmation metric[{idx}] requires name, unit, and denominator"
                )

    if not HEX40_RE.match(prefreeze.executing_commit):
        errors.append("Confirmation requires 40-char pinned executing_commit")
    if actual_git_dirty is not False:
        errors.append(
            f"Confirmation requires clean git worktree (git_dirty={actual_git_dirty!r})"
        )
    if actual_git_commit is None or actual_git_commit != prefreeze.executing_commit:
        errors.append(
            f"Executing commit mismatch: expected {prefreeze.executing_commit!r}, "
            f"actual {actual_git_commit!r}"
        )

    if not prefreeze.input_refs:
        errors.append("Confirmation requires at least one fixed input_ref with sha256")
    else:
        for idx, ref in enumerate(prefreeze.input_refs):
            path_str = ref.get("path")
            expected_sha = ref.get("sha256")
            if not isinstance(path_str, str) or not path_str.strip():
                errors.append(f"Confirmation input_refs[{idx}] missing path")
                continue
            if not isinstance(expected_sha, str) or not HEX64_RE.match(expected_sha):
                errors.append(f"Confirmation input_refs[{idx}] requires 64-char sha256")
                continue
            input_path = Path(path_str)
            if not input_path.is_file():
                errors.append(f"Confirmation input file missing: {path_str}")
            else:
                actual_sha = _file_sha256(input_path)
                if actual_sha != expected_sha:
                    errors.append(
                        f"Confirmation input sha256 mismatch for {path_str}: "
                        f"expected {expected_sha}, got {actual_sha}"
                    )

    if prefreeze.source_sha is not None and not HEX40_RE.match(prefreeze.source_sha):
        errors.append("Confirmation source_sha must be 40-char hex or null")

    return errors


@dataclass(frozen=True)
class ConfirmationRunOutcome:
    """Integrity-checked outcome of a fixture-only Confirmation run."""

    run_dir: Path
    integrity_check: RunVerificationReport
    prefreeze_sha256: str
    execution_scope: str = "synthetic_fixture_only"
    verification_scope: str = "in_process_integrity_check_only_not_independent_review"


def execute_confirmation_run(  # noqa: PLR0913
    experiment_name: str,
    prefreeze: ConfirmationPreFreeze,
    runner: Callable[[Path], dict[str, Any]],
    *,
    policy: ExperimentPolicy | None,
    output_root: Path | str = Path("outputs"),
    repository: Path | str | None = None,
    backend: str | dict[str, Any] | None = None,
    allow_fixture_only: bool = False,
    timestamp: str | None = None,
) -> ConfirmationRunOutcome:
    """Validate pre-freeze & policy, run synthetic fixture-only Confirmation, verify."""
    prov = run_provenance(
        repository=repository,
        source_sha=prefreeze.source_sha,
        options=ProvenanceOptions(
            seeds=list(prefreeze.seeds),
            inputs=[dict(ref) for ref in prefreeze.input_refs],
            backend=backend or "confirmation-cpu-fixture",
            layer="confirmation",
            run_mode=RunMode.CONFIRMATION.value,
        ),
    )

    errors = validate_confirmation_prefreeze(
        prefreeze,
        policy=policy,
        actual_git_commit=prov.get("git_commit"),
        actual_git_dirty=prov.get("git_dirty"),
        allow_fixture_only=allow_fixture_only,
    )
    if errors:
        raise ModeContractError("; ".join(errors))

    assert policy is not None
    assert prefreeze.authorization is not None
    prefreeze_doc = {
        "schema_version": 1,
        "run_mode": RunMode.CONFIRMATION.value,
        "execution_scope": "synthetic_fixture_only",
        "authority_status": "no_trusted_authority_adapter_fixture_only",
        "verification_scope": "in_process_integrity_check_only_not_independent_review",
        "question": prefreeze.question,
        "population": prefreeze.population,
        "comparison": prefreeze.comparison,
        "metrics": list(prefreeze.metrics),
        "decision_rule": prefreeze.decision_rule,
        "executing_commit": prefreeze.executing_commit,
        "source_sha": prefreeze.source_sha,
        "seeds": list(prefreeze.seeds),
        "input_refs": list(prefreeze.input_refs),
        "is_synthetic_fixture": True,
        "policy": {
            "policy_id": policy.policy_id,
            "status": policy.status,
            "authoritative": False,
        },
        "authorization": {
            "authorized_by": prefreeze.authorization.authorized_by,
            "authorized_utc": prefreeze.authorization.authorized_utc,
            "policy_id": prefreeze.authorization.policy_id,
            "scope_note": prefreeze.authorization.scope_note,
            "approved": True,
        },
    }
    prefreeze_bytes = (
        json.dumps(prefreeze_doc, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    prefreeze_sha = sha256(prefreeze_bytes).hexdigest()

    run_dir = prepare_output_dir(experiment_name, output_root, timestamp=timestamp)
    try:
        save_params(
            {
                "run_mode": RunMode.CONFIRMATION.value,
                "execution_scope": "synthetic_fixture_only",
                "prefreeze_sha256": prefreeze_sha,
                "question": prefreeze.question,
                "population": prefreeze.population,
                "comparison": prefreeze.comparison,
                "seeds": list(prefreeze.seeds),
            },
            run_dir,
        )
        save_artifact(run_dir, "confirmation_prefreeze.json", prefreeze_bytes)
        results = runner(run_dir)
        if not isinstance(results, dict):
            raise ModeContractError("Confirmation runner must return a metrics dict")
        save_results(results, run_dir)
    except Exception as exc:
        fail_run(run_dir, prov, reason=str(exc), error_type=type(exc).__name__)
        raise

    prov["confirmation_prefreeze_sha256"] = prefreeze_sha
    prov["execution_scope"] = "synthetic_fixture_only"
    prov["authority_status"] = "no_trusted_authority_adapter_fixture_only"
    complete_run(run_dir, prov, output_root=output_root)

    report = verify_run(run_dir)
    if not report.ok or report.run_mode != RunMode.CONFIRMATION.value:
        raise RunVerificationError(
            f"In-process integrity check failed for confirmation run {run_dir}: "
            f"ok={report.ok}, run_mode={report.run_mode!r}, errors={report.errors}"
        )
    return ConfirmationRunOutcome(
        run_dir=run_dir,
        integrity_check=report,
        prefreeze_sha256=prefreeze_sha,
    )


@dataclass(frozen=True)
class PromotionPlanResult:
    """Result of creating a fresh promotion plan without mutating the source."""

    plan_json_path: Path
    plan_markdown_path: Path
    plan: dict[str, Any]


def _atomic_exclusive_write(target: Path, content: str) -> None:
    """Atomically and exclusively create ``target`` using temp + ``os.link``."""
    if target.is_symlink():
        raise ModeContractError(f"Refusing to write plan over symlink: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.parent / f".{target.name}.{uuid4().hex}.tmp"
    try:
        with pending.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(pending, target)
    finally:
        pending.unlink(missing_ok=True)


def _extract_sandbox_promotion_source(record_path: Path) -> dict[str, Any]:
    """Read an immutable Sandbox lightweight record without exporting commands/raw."""
    if record_path.is_symlink():
        raise ModeContractError(f"Sandbox record must not be a symlink: {record_path}")
    raw_bytes = record_path.read_bytes()
    record_sha = sha256(raw_bytes).hexdigest()
    try:
        loaded = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModeContractError(f"Invalid Sandbox record JSON: {exc}") from exc
    if not isinstance(loaded, dict) or loaded.get("run_mode") != RunMode.SANDBOX.value:
        raise ModeContractError(
            f"Expected Sandbox record with run_mode='sandbox': {record_path}"
        )
    sandbox_id = loaded.get("sandbox_id")
    if not isinstance(sandbox_id, str) or not sandbox_id.strip():
        raise ModeContractError("Sandbox record missing sandbox_id")
    git_state = loaded.get("git_state")
    git_commit = (
        git_state.get("git_commit")
        if isinstance(git_state, dict)
        and isinstance(git_state.get("git_commit"), str)
        and HEX40_RE.match(git_state["git_commit"])
        else None
    )
    git_dirty = git_state.get("git_dirty") if isinstance(git_state, dict) else None
    return {
        "source_kind": "sandbox_lightweight_record",
        "run_id": sandbox_id,
        "run_mode": RunMode.SANDBOX.value,
        "record_sha256": record_sha,
        "executing_commit": git_commit,
        "git_dirty": git_dirty,
        "source_sha": None,
        "commands_exported": False,
        "raw_output_exported": False,
    }


def _extract_run_dir_promotion_source(source_run_dir: Path) -> dict[str, Any]:
    loaded = load_run(source_run_dir)
    source_mode = loaded["run_mode"]
    manifest = loaded["manifest"]
    manifest_sha = _file_sha256(source_run_dir.resolve() / MANIFEST_FILENAME)
    artifact_hashes = [
        {
            "path": item["path"],
            "sha256": item["sha256"],
            "size_bytes": item["size_bytes"],
        }
        for item in manifest.get("artifacts", [])
        if isinstance(item, dict) and "path" in item and "sha256" in item
    ]
    return {
        "source_kind": "verified_run_directory",
        "run_id": manifest.get("run_id") or source_run_dir.resolve().name,
        "run_mode": source_mode,
        "schema_version": loaded["schema_version"],
        "compatibility_mode": loaded["compatibility_mode"],
        "manifest_sha256": manifest_sha,
        "executing_commit": manifest.get("git_commit"),
        "git_dirty": manifest.get("git_dirty"),
        "source_sha": manifest.get("source_sha"),
        "artifact_hashes": artifact_hashes,
    }


def promote_run_to_plan(  # noqa: PLR0913
    source_path: Path,
    destination_dir: Path,
    *,
    plan_id: str,
    target_question: str,
    target_population: str,
    target_comparison: str,
    target_decision_rule: str,
    target_metrics: list[dict[str, str]],
    target_mode: str | None = None,
) -> PromotionPlanResult:
    """Create a fresh plan draft referencing an immutable run dir or Sandbox record.

    Guarantees:
    - Original ``source_path`` is read-only and remains byte-identical.
    - Supports Sandbox lightweight record -> Exploration draft (with record SHA-256,
      zero command/raw/metadata export, zero evidence promotion).
    - Uses atomic exclusive creation (``os.link``) to prevent concurrent overwrite.
    - Performs neither execution nor publishing.
    """
    if (
        not plan_id
        or "/" in plan_id
        or "\\" in plan_id
        or ".." in plan_id
        or "\x00" in plan_id
    ):
        raise ModeContractError(f"Invalid plan_id: {plan_id!r}")

    source_canonical = source_path.resolve()
    dest_canonical = destination_dir.resolve()
    if dest_canonical == source_canonical or source_canonical in dest_canonical.parents:
        raise ModeContractError(
            "Promotion destination must be outside the immutable source path"
        )

    if source_path.is_file():
        source_ref = _extract_sandbox_promotion_source(source_path)
        effective_target = target_mode or RunMode.EXPLORATION.value
        if effective_target != RunMode.EXPLORATION.value:
            raise ModeContractError(
                "Sandbox records may only be promoted to an 'exploration' plan draft "
                "(no direct Sandbox -> Confirmation promotion)."
            )
    elif source_path.is_dir():
        source_ref = _extract_run_dir_promotion_source(source_path)
        effective_target = target_mode or RunMode.CONFIRMATION.value
        if source_ref["run_mode"] == RunMode.SANDBOX.value and (
            effective_target != RunMode.EXPLORATION.value
        ):
            raise ModeContractError(
                "Sandbox runs may only be promoted to an 'exploration' plan draft."
            )
    else:
        raise FileNotFoundError(f"Promotion source does not exist: {source_path}")

    if effective_target not in PROMOTION_TARGET_MODES:
        raise ModeContractError(
            f"Invalid target_mode {effective_target!r} "
            f"(allowed: {sorted(PROMOTION_TARGET_MODES)})"
        )

    plan_json_path = destination_dir / f"{plan_id}.plan.json"
    plan_md_path = destination_dir / f"{plan_id}.plan.md"

    plan_payload: dict[str, Any] = {
        "schema_version": 1,
        "plan_id": plan_id,
        "promotion_state": "plan_draft",
        "target_run_mode": effective_target,
        "executed": False,
        "published": False,
        "evidence_promoted": False,
        "requires_distinct_authorization": True,
        "created_utc": datetime.now(UTC).isoformat(),
        "source_run": source_ref,
        "target_protocol": {
            "run_mode": effective_target,
            "question": target_question,
            "population": target_population,
            "comparison": target_comparison,
            "decision_rule": target_decision_rule,
            "metrics": list(target_metrics),
        },
    }

    metrics_lines = "\n".join(
        f"- `{m.get('name', '')}`（単位: {m.get('unit', '')}, "
        f"分母: {m.get('denominator', '')}）"
        for m in target_metrics
    )
    digest_label = (
        f"`record_sha256`: `{source_ref['record_sha256']}`"
        if "record_sha256" in source_ref
        else f"`manifest_sha256`: `{source_ref.get('manifest_sha256')}`"
    )
    md_body = (
        f"# 昇格計画ドラフト: {plan_id}\n\n"
        f"## 要約\n"
        f"元記録 `{source_ref['run_id']}`（`run_mode={source_ref['run_mode']}`）を"
        f"参照する `{effective_target}` 向け新規計画ドラフトである。"
        f"元記録の変更・コマンド/生出力の転載・実行・公開・証拠昇格は行わない。\n\n"
        f"## 問い\n{target_question}\n\n"
        f"## 結果\n未実行（`executed=false`, `published=false`）。\n\n"
        f"## 意味\n"
        f"- 対象集合: {target_population}\n"
        f"- 比較対象: {target_comparison}\n"
        f"- 判定規則: {target_decision_rule}\n"
        f"- 指標:\n{metrics_lines}\n\n"
        f"## 限界\n本計画はドラフトであり、元記録の証拠区分を昇格しない。\n\n"
        f"## 再現方法\n独立承認および必要な事前凍結検証の完了後に実行する。\n\n"
        f"## 出典\n"
        f"- `source_run_id`: `{source_ref['run_id']}`\n"
        f"- `source_run_mode`: `{source_ref['run_mode']}`\n"
        f"- {digest_label}\n"
        f"- `source_executing_commit`: `{source_ref.get('executing_commit')}`\n"
        f"- `source_sha`: `{source_ref.get('source_sha')}`\n"
    )

    json_text = json.dumps(plan_payload, indent=2, ensure_ascii=False) + "\n"
    _atomic_exclusive_write(plan_json_path, json_text)
    try:
        _atomic_exclusive_write(plan_md_path, md_body)
    except Exception:
        plan_json_path.unlink(missing_ok=True)
        raise

    return PromotionPlanResult(
        plan_json_path=plan_json_path,
        plan_markdown_path=plan_md_path,
        plan=plan_payload,
    )
