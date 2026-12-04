"""Tests for P0 run integrity, immutability, concurrency, and v1 compat."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ai_research_template.run_integrity import (
    IMMUTABILITY_SCOPE,
    MANIFEST_FILENAME,
    ProvenanceOptions,
    RunGuardedFileHandler,
    RunImmutabilityError,
    RunPathError,
    RunVerificationError,
    fail_run,
    load_run,
    resume_or_branch_run,
    run_lock,
    save_artifact,
    verify_run,
)
from ai_research_template.utils import (
    complete_run,
    prepare_output_dir,
    run_provenance,
    save_params,
    save_results,
    setup_logger,
)


def _complete_sample_run(tmp_path: Path) -> Path:
    run_dir = prepare_output_dir("exp_a", tmp_path, "2026-12-04_120000")
    logger = setup_logger(run_dir, name=f"test_logger_{run_dir.name}")
    logger.info("before completion")
    save_params({"n": 3}, run_dir)
    save_results({"accuracy": 1.0, "unit": "ratio", "denominator": 8}, run_dir)
    save_artifact(run_dir, "tables/summary.csv", "k,v\n1,2\n")
    prov = run_provenance(
        repository=None,
        options=ProvenanceOptions(
            seeds=[42], backend="python-stdlib", layer="confirmation"
        ),
    )
    complete_run(run_dir, prov)
    return run_dir


def test_all_write_paths_refuse_completed_run(tmp_path: Path) -> None:
    run_dir = prepare_output_dir("exp_immut", tmp_path, "2026-12-04_120001")
    logger = setup_logger(run_dir, name=f"retained_{run_dir.name}")
    logger.info("initial line")
    save_params({"lr": 0.1}, run_dir)
    save_results({"loss": 0.2}, run_dir)
    save_artifact(run_dir, "data.txt", "hello")
    complete_run(run_dir, {"git_commit": "0" * 40})

    log_path = run_dir / "logs" / "experiment.log"
    log_before = log_path.read_bytes()
    manifest_before = (run_dir / MANIFEST_FILENAME).read_text(encoding="utf-8")

    # 1. Retained logger handler emit must be refused and leave log intact
    with pytest.raises(RunImmutabilityError):
        logger.info("forbidden write after complete")
    assert log_path.read_bytes() == log_before

    # 2. All other supported write paths must refuse
    with pytest.raises(RunImmutabilityError):
        save_params({"lr": 999}, run_dir)
    with pytest.raises(RunImmutabilityError):
        save_results({"loss": 999}, run_dir)
    with pytest.raises(RunImmutabilityError):
        save_artifact(run_dir, "extra.txt", "forbidden")
    with pytest.raises(RunImmutabilityError):
        setup_logger(run_dir, name=f"new_logger_{run_dir.name}")
    with pytest.raises(FileExistsError):
        complete_run(run_dir, {"git_commit": "1" * 40})
    with pytest.raises(RunImmutabilityError):
        fail_run(run_dir, {"git_commit": "0" * 40}, "too late")

    assert (run_dir / MANIFEST_FILENAME).read_text(encoding="utf-8") == manifest_before
    report = verify_run(run_dir)
    assert report.ok
    assert report.schema_version == 2
    assert report.run_state == "completed"


def test_failed_run_never_updates_latest_and_is_immutable(tmp_path: Path) -> None:
    good = _complete_sample_run(tmp_path)
    failed = prepare_output_dir("exp_a", tmp_path, "2026-12-04_120002")
    logger = setup_logger(failed, name=f"failed_{failed.name}")
    logger.info("about to fail")
    save_params({"n": 99}, failed)
    fail_run(
        failed, {"git_commit": "0" * 40}, "out of budget", error_type="BudgetError"
    )

    assert (tmp_path / "latest").resolve() == good.resolve()
    assert (tmp_path / "exp_a" / "latest").resolve() == good.resolve()

    report = verify_run(failed)
    assert not report.ok
    assert report.run_state == "failed"

    with pytest.raises(RunImmutabilityError):
        save_results({"x": 1}, failed)
    with pytest.raises(RunImmutabilityError):
        complete_run(failed, {"git_commit": "0" * 40})
    with pytest.raises(RunImmutabilityError):
        logger.info("after fail")


def test_path_traversal_and_symlink_rejection(tmp_path: Path) -> None:
    with pytest.raises(RunPathError):
        prepare_output_dir("../escape", tmp_path)
    with pytest.raises(RunPathError):
        prepare_output_dir("a/b", tmp_path)

    real_root = tmp_path / "real_out"
    real_root.mkdir()
    link_root = tmp_path / "link_out"
    link_root.symlink_to(real_root, target_is_directory=True)
    with pytest.raises(RunPathError):
        prepare_output_dir("exp", link_root)

    run_dir = prepare_output_dir("exp_safe", real_root)
    save_params({}, run_dir)
    save_results({}, run_dir)
    with pytest.raises(RunPathError):
        save_artifact(run_dir, "../outside.txt", b"bad")
    with pytest.raises(RunPathError):
        save_artifact(run_dir, "/tmp/abs.txt", b"bad")

    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (run_dir / "artifacts" / "linked.txt").symlink_to(outside)
    with pytest.raises(RunPathError):
        save_artifact(run_dir, "linked.txt", b"overwrite")
    with pytest.raises(RunPathError):
        complete_run(run_dir, {"git_commit": "0" * 40})


def test_latest_never_updates_outside_explicit_output_root(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    direct_run = outer / "standalone_run"
    direct_run.mkdir(parents=True)
    save_params({"x": 1}, direct_run)
    save_results({"y": 2}, direct_run)
    complete_run(direct_run, {"git_commit": "a" * 40})

    # Without prepare_output_dir or output_root, never write outer/latest
    assert not (outer / "latest").exists()
    assert not (tmp_path / "latest").exists()

    # With prepare_output_dir, latest stays strictly inside output_root
    managed_root = outer / "managed_outputs"
    managed_run = prepare_output_dir("exp_b", managed_root)
    save_params({"x": 1}, managed_run)
    save_results({"y": 2}, managed_run)
    complete_run(managed_run, {"git_commit": "a" * 40})

    assert (managed_root / "latest").resolve() == managed_run.resolve()
    assert (managed_root / "exp_b" / "latest").resolve() == managed_run.resolve()
    assert not (outer / "latest").exists()


def test_run_provenance_uses_explicit_repo_or_cwd_never_package_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Non-git cwd must report code.status == "missing", not template SHA
    non_git = tmp_path / "no_repo"
    non_git.mkdir()
    monkeypatch.chdir(non_git)
    prov_no_git = run_provenance()
    assert prov_no_git["git_commit"] is None
    assert prov_no_git["provenance_fields"]["code"]["status"] == "missing"
    assert prov_no_git["provenance_fields"]["source_snapshot"]["status"] == "missing"

    # 2. Separate synthetic git repo returns its own HEAD SHA, distinct from source_sha
    other_repo = tmp_path / "experiment_repo"
    other_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=other_repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=other_repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=other_repo, check=True)
    (other_repo / "file.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=other_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=other_repo, check=True)
    other_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=other_repo, text=True
    ).strip()

    source_sha = "b" * 40
    prov = run_provenance(
        repository=other_repo,
        source_sha=source_sha,
        options=ProvenanceOptions(
            seeds=[1, 2],
            inputs=[other_repo / "file.txt"],
            backend={"name": "python-stdlib"},
            aggregation_parents=["run-parent-1"],
            layer="exploration",
        ),
    )
    assert prov["git_commit"] == other_sha
    assert prov["git_dirty"] is False
    assert prov["source_sha"] == source_sha
    fields = prov["provenance_fields"]
    assert fields["code"]["executing_commit"] == other_sha
    assert fields["source_snapshot"]["value"] == source_sha
    assert fields["seeds"] == {"status": "present", "values": [1, 2]}
    assert fields["inputs"][0]["status"] == "present"
    assert len(fields["inputs"][0]["sha256"]) == 64
    assert fields["aggregation_parents"] == ["run-parent-1"]


def test_manifest_no_self_hash_and_tamper_detection(tmp_path: Path) -> None:
    run_dir = _complete_sample_run(tmp_path)
    manifest = json.loads((run_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["immutability_scope"] == IMMUTABILITY_SCOPE
    artifact_paths = [entry["path"] for entry in manifest["artifacts"]]
    assert MANIFEST_FILENAME not in artifact_paths
    assert "params.json" in artifact_paths
    assert "metrics.json" in artifact_paths
    assert "artifacts/tables/summary.csv" in artifact_paths

    # Simulate out-of-band disk corruption (outside API boundary)
    (run_dir / "artifacts" / "tables" / "summary.csv").write_text(
        "k,v\n1,999\n", encoding="utf-8"
    )
    tampered = verify_run(run_dir)
    assert not tampered.ok
    assert any("SHA-256 mismatch" in err for err in tampered.errors)


def test_v1_readonly_compatibility_never_mutates_or_promotes(tmp_path: Path) -> None:
    v1_dir = tmp_path / "legacy_exp" / "2025-12-01_000000-abcd"
    v1_dir.mkdir(parents=True)
    (v1_dir / "params.json").write_text('{"alpha": 0.5}', encoding="utf-8")
    (v1_dir / "metrics.json").write_text('{"score": 0.9}', encoding="utf-8")
    v1_manifest = {
        "schema_version": 1,
        "run_id": v1_dir.name,
        "git_commit": "c" * 40,
        "finished_utc": "2025-12-01T00:01:00+00:00",
        "params": "params.json",
        "metrics": "metrics.json",
    }
    (v1_dir / MANIFEST_FILENAME).write_text(
        json.dumps(v1_manifest, indent=2), encoding="utf-8"
    )
    before_files = sorted(p.name for p in v1_dir.iterdir())

    report = verify_run(v1_dir)
    assert report.ok
    assert report.schema_version == 1
    assert report.compatibility_mode == "v1_readonly"
    assert any("not promoted to v2" in w for w in report.warnings)

    loaded = load_run(v1_dir)
    assert loaded["schema_version"] == 1
    assert loaded["compatibility_mode"] == "v1_readonly"
    assert loaded["metrics"]["score"] == 0.9

    # Read-only check must not create .run.lock, state.json, or rewrite manifest.json
    after_files = sorted(p.name for p in v1_dir.iterdir())
    assert after_files == before_files
    assert (
        json.loads((v1_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        == v1_manifest
    )


def test_concurrency_writer_vs_completer_preserves_integrity(tmp_path: Path) -> None:
    run_dir = prepare_output_dir("exp_conc", tmp_path)
    save_params({"seed": 7}, run_dir)
    save_results({"val": 1}, run_dir)
    logger = setup_logger(run_dir, name=f"conc_{run_dir.name}")
    barrier = threading.Barrier(4)
    errors: list[Exception] = []
    immut_hits = 0
    hit_lock = threading.Lock()

    def writer(idx: int) -> None:
        nonlocal immut_hits
        barrier.wait()
        for step in range(15):
            try:
                save_artifact(run_dir, f"w{idx}_{step}.txt", f"payload-{idx}-{step}")
                logger.info("writer %d step %d", idx, step)
            except RunImmutabilityError:
                with hit_lock:
                    immut_hits += 1
            except Exception as exc:  # pragma: no cover - should not happen
                errors.append(exc)

    def completer() -> None:
        barrier.wait()
        try:
            complete_run(run_dir, {"git_commit": "d" * 40})
        except Exception as exc:  # pragma: no cover - should not happen
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(1,)),
        threading.Thread(target=writer, args=(2,)),
        threading.Thread(target=writer, args=(3,)),
        threading.Thread(target=completer),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    report = verify_run(run_dir)
    assert report.ok, f"Concurrent completion broke integrity: {report.errors}"
    assert immut_hits >= 0


def test_resume_or_branch_run_semantics(tmp_path: Path) -> None:
    completed = _complete_sample_run(tmp_path)
    decision_completed = resume_or_branch_run(completed, allow_resume_incomplete=True)
    assert decision_completed.action == "branched"
    assert decision_completed.run_dir != completed
    assert decision_completed.parent_run_id == completed.name

    incomplete = prepare_output_dir("exp_a", tmp_path)
    decision_resumed = resume_or_branch_run(incomplete, allow_resume_incomplete=True)
    assert decision_resumed.action == "resumed"
    assert decision_resumed.run_dir == incomplete

    decision_branched = resume_or_branch_run(incomplete, allow_resume_incomplete=False)
    assert decision_branched.action == "branched"
    assert decision_branched.parent_run_id == incomplete.name


def test_cpu_example_and_verify_cli(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    example_run = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "run_cpu_example.py"),
            "--output-root",
            str(tmp_path),
            "--n-nodes",
            "3",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(example_run.stdout)
    assert payload["ok"] is True
    run_dir = Path(payload["run_dir"])

    verify_proc = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "verify_run.py"), str(run_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[OK]" in verify_proc.stdout
    loaded = load_run(run_dir)
    assert loaded["metrics"]["total_states"] == 8
    assert loaded["metrics"]["fixed_points"] == 0
    assert loaded["metrics"]["mean_hamming_step"] == 1.5
    assert loaded["metrics"]["denominator"] == 8

    # Missing directory fails load_run
    with pytest.raises(RunVerificationError):
        load_run(tmp_path / "does_not_exist")


def test_logging_completion_no_abba_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: handle() and complete_run() share run_lock->handler.lock."""
    run_dir = prepare_output_dir("exp_deadlock", tmp_path, "2026-12-04_121500")
    save_params({}, run_dir)
    save_results({}, run_dir)
    logger = setup_logger(run_dir, name=f"deadlock_{run_dir.name}")
    handler = next(h for h in logger.handlers if isinstance(h, RunGuardedFileHandler))
    entered_emit = threading.Event()
    errors: list[str] = []
    original_emit = handler.emit

    def traced_emit(record: logging.LogRecord) -> None:
        entered_emit.set()
        original_emit(record)

    monkeypatch.setattr(handler, "emit", traced_emit)
    before_bytes = (run_dir / "logs" / "experiment.log").read_bytes()

    def logger_worker() -> None:
        try:
            handler.handle(
                logging.LogRecord("probe", logging.INFO, "", 0, "blocked", (), None)
            )
        except RunImmutabilityError as exc:
            errors.append(type(exc).__name__)

    with run_lock(run_dir):
        worker = threading.Thread(target=logger_worker, daemon=True)
        worker.start()
        assert not entered_emit.wait(0.2)
        complete_run(run_dir, {"git_commit": "e" * 40})

    worker.join(timeout=2.0)
    assert not worker.is_alive(), "Logger thread deadlocked against complete_run"
    assert errors == ["RunImmutabilityError"]
    assert (run_dir / "logs" / "experiment.log").read_bytes() == before_bytes
    assert verify_run(run_dir).ok


def test_v2_manifest_structural_contradictions_are_rejected(tmp_path: Path) -> None:
    """Negative regression test for manifest.run_state, run_id, and field types."""
    run_dir = _complete_sample_run(tmp_path)
    manifest_path = run_dir / MANIFEST_FILENAME
    original = json.loads(manifest_path.read_text(encoding="utf-8"))

    # 1. Contradictory run_state in v2 manifest
    bad_state = {**original, "run_state": "failed"}
    manifest_path.write_text(json.dumps(bad_state), encoding="utf-8")
    r_state = verify_run(run_dir)
    assert not r_state.ok
    assert r_state.compatibility_mode == "v2_invalid"
    assert r_state.run_state != "completed"
    assert any("run_state" in err for err in r_state.errors)

    # 2. Mismatched run_id in v2 manifest
    bad_id = {**original, "run_id": "other_run_id"}
    manifest_path.write_text(json.dumps(bad_id), encoding="utf-8")
    r_id = verify_run(run_dir)
    assert not r_id.ok
    assert r_id.compatibility_mode == "v2_invalid"
    assert any("run_id" in err for err in r_id.errors)

    # 3. Malformed artifact entry types (negative size_bytes, bool size_bytes, bad sha)
    bad_art = json.loads(json.dumps(original))
    bad_art["artifacts"][0]["size_bytes"] = -5
    manifest_path.write_text(json.dumps(bad_art), encoding="utf-8")
    r_neg = verify_run(run_dir)
    assert not r_neg.ok
    assert r_neg.compatibility_mode == "v2_invalid"

    bad_bool = json.loads(json.dumps(original))
    bad_bool["artifacts"][0]["size_bytes"] = True
    manifest_path.write_text(json.dumps(bad_bool), encoding="utf-8")
    r_bool = verify_run(run_dir)
    assert not r_bool.ok
    assert r_bool.compatibility_mode == "v2_invalid"

    bad_sha = json.loads(json.dumps(original))
    bad_sha["artifacts"][0]["sha256"] = "not-a-sha"
    manifest_path.write_text(json.dumps(bad_sha), encoding="utf-8")
    r_sha = verify_run(run_dir)
    assert not r_sha.ok
    assert r_sha.compatibility_mode == "v2_invalid"
