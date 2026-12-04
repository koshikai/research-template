"""Utility functions for experiment management.

This module preserves the original public call forms while enforcing run
immutability, path confinement, and v2 manifest integrity via ``run_integrity``.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ai_research_template.run_integrity import (
    ProvenanceOptions,
    ResumeDecision,
    RunGuardedFileHandler,
    RunImmutabilityError,
    RunPathError,
    RunVerificationError,
    RunVerificationReport,
    build_provenance,
    complete_run_guarded,
    fail_run,
    initialize_run_state,
    load_run,
    resume_or_branch_run,
    run_lock,
    save_artifact,
    validate_experiment_name,
    validate_run_dir,
    verify_run,
    write_params_guarded,
    write_results_guarded,
)

__all__ = [
    "ProvenanceOptions",
    "ResumeDecision",
    "RunGuardedFileHandler",
    "RunImmutabilityError",
    "RunPathError",
    "RunVerificationError",
    "RunVerificationReport",
    "complete_run",
    "current_timestamp",
    "fail_run",
    "load_run",
    "prepare_output_dir",
    "resume_or_branch_run",
    "run_provenance",
    "save_artifact",
    "save_params",
    "save_results",
    "setup_logger",
    "update_latest_symlink",
    "verify_run",
]


def current_timestamp() -> str:
    """Return a filesystem-safe timestamp for experiment folders."""
    return datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")


def update_latest_symlink(latest_link: Path, target_dir: Path) -> None:
    """Update a symlink to point at the latest experiment output.

    Errors are ignored to keep the experiment flow robust on systems
    that don't support symlinks.
    """
    temporary_link = latest_link.with_name(f".latest-{uuid4().hex}")
    try:
        temporary_link.symlink_to(
            target_dir.relative_to(latest_link.parent), target_is_directory=True
        )
        temporary_link.replace(latest_link)
    except OSError:
        temporary_link.unlink(missing_ok=True)


def prepare_output_dir(
    experiment_name: str,
    output_root: Path | str = Path("outputs"),
    timestamp: str | None = None,
) -> Path:
    """Create a standardized output directory for an experiment.

    Layout:
      outputs/<experiment_name>/<run_id>/
        logs/
        artifacts/
        state.json
        metrics.json
        params.json
        manifest.json
    """
    safe_exp = validate_experiment_name(experiment_name)
    output_root_path = Path(output_root)
    if output_root_path.is_symlink():
        raise RunPathError(f"Output root must not be a symlink: {output_root_path}")
    output_root_path.mkdir(parents=True, exist_ok=True)
    exp_root = output_root_path / safe_exp
    if exp_root.is_symlink():
        raise RunPathError(f"Experiment directory must not be a symlink: {exp_root}")

    ts = timestamp or current_timestamp()
    if "/" in ts or "\\" in ts or ".." in ts or "\x00" in ts:
        raise RunPathError(f"Invalid timestamp: {ts!r}")

    output_dir = exp_root / f"{ts}-{uuid4().hex}"
    output_dir.mkdir(parents=True, exist_ok=False)
    (output_dir / "logs").mkdir(exist_ok=True)
    (output_dir / "artifacts").mkdir(exist_ok=True)
    initialize_run_state(
        output_dir,
        output_root=output_root_path,
        experiment_name=safe_exp,
    )
    return output_dir


def setup_logger(output_dir: Path, name: str = "experiment") -> logging.Logger:
    """Set up a run-locked logger that refuses writes after run finalization."""
    if output_dir.is_symlink():
        raise RunPathError(f"Run directory must not be a symlink: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)

    with run_lock(output_dir) as canonical_dir:
        manifest_path = canonical_dir / "manifest.json"
        if manifest_path.is_symlink():
            raise RunPathError(f"Manifest path must not be a symlink: {manifest_path}")
        if manifest_path.exists():
            raise RunImmutabilityError(
                f"Cannot attach logger to completed run: {canonical_dir}"
            )
        state_path = canonical_dir / "state.json"
        if state_path.exists() and not state_path.is_symlink():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(state, dict) and state.get("run_state") in {
                "completed",
                "failed",
            }:
                raise RunImmutabilityError(
                    f"Cannot attach logger to finalized run ({state.get('run_state')})"
                )

        log_dir = canonical_dir / "logs"
        if log_dir.is_symlink():
            raise RunPathError(f"Log directory must not be a symlink: {log_dir}")
        log_dir.mkdir(exist_ok=True)
        log_file = log_dir / "experiment.log"
        if log_file.is_symlink():
            raise RunPathError(f"Log file must not be a symlink: {log_file}")

        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        for existing in list(logger.handlers):
            logger.removeHandler(existing)
            existing.close()

        fh = RunGuardedFileHandler(canonical_dir, log_file)
        fh.setFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        logger.addHandler(fh)

        ch = logging.StreamHandler()
        ch.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(ch)

    return logger


def run_provenance(
    config_path: str | None = None,
    *,
    repository: Path | str | None = None,
    source_sha: str | None = None,
    options: ProvenanceOptions | None = None,
) -> dict[str, Any]:
    """Capture code and runtime provenance without assuming ``__file__`` is the repo."""
    return build_provenance(
        config_path=config_path,
        repository=repository,
        source_sha=source_sha,
        options=options,
    )


def complete_run(
    output_dir: Path,
    provenance: dict[str, Any],
    *,
    output_root: Path | str | None = None,
) -> None:
    """Publish a run once its parameter and metric files are readable."""
    validate_run_dir(output_dir)
    complete_run_guarded(output_dir, provenance, output_root=output_root)


def save_results(results: dict[str, Any], output_dir: Path) -> None:
    """Save experiment results as ``metrics.json``, refusing finalized runs."""
    write_results_guarded(results, output_dir)


def save_params(params: dict[str, Any], output_dir: Path) -> None:
    """Save experiment parameters as ``params.json``, refusing finalized runs."""
    write_params_guarded(params, output_dir)
