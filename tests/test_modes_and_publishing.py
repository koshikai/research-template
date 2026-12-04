"""Tests for Stage 2 run_mode separation, Exploration/Confirmation/Promotion,
common corpus admission, Exploration separation, legacy compatibility, and static view.
"""

from __future__ import annotations

import json
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest

from ai_research_template.contracts import RunMode, validate_document_contract
from ai_research_template.integrations import (
    IntegrationContractError,
    OfflineMockMcp,
    build_researcher_hub_view,
    check_corpus_admission,
    export_confirmation_mathkb_jsonl,
    export_exploration_mathkb_jsonl,
    export_mathkb_jsonl,
    hash_body,
    validate_hub_manifest,
)
from ai_research_template.modes import (
    ConfirmationAuthorization,
    ConfirmationPolicyError,
    ConfirmationPreFreeze,
    ExperimentPolicy,
    ExplorationSpec,
    ModeContractError,
    execute_confirmation_run,
    promote_run_to_plan,
    record_exploration_run,
)
from ai_research_template.run_integrity import (
    MANIFEST_FILENAME,
    ProvenanceOptions,
    load_run,
    verify_run,
)
from ai_research_template.static_view import (
    STATIC_VIEW_CSP,
    render_offline_static_view,
)
from ai_research_template.utils import (
    complete_run,
    prepare_output_dir,
    run_provenance,
    save_params,
    save_results,
)


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True
    )
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True)
    for rel, content in files.items():
        path = repo_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=repo_dir, check=True)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            result[p.relative_to(root).as_posix()] = sha256(p.read_bytes()).hexdigest()
    return result


def test_legacy_v1_and_missing_mode_read_as_unknown_and_reject_malformed_marker(
    tmp_path: Path,
) -> None:
    # 1. Legacy v1 manifest without run_mode reads as unknown (no layer inference)
    v1_dir = tmp_path / "exp_legacy" / "2026-01-01_000000-v1"
    v1_dir.mkdir(parents=True)
    (v1_dir / "params.json").write_text('{"n": 3}\n', encoding="utf-8")
    (v1_dir / "metrics.json").write_text('{"ok": true}\n', encoding="utf-8")
    (v1_dir / MANIFEST_FILENAME).write_text(
        json.dumps(
            {
                "run_id": v1_dir.name,
                "layer": "confirmation",
                "params": "params.json",
                "metrics": "metrics.json",
                "finished_utc": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    v1_report = verify_run(v1_dir)
    assert v1_report.ok
    assert v1_report.schema_version == 1
    assert v1_report.run_mode == "unknown"
    v1_loaded = load_run(v1_dir)
    assert v1_loaded["run_mode"] == "unknown"

    # 2. Legacy v2 manifest with layer="confirmation" and no run_mode -> still "unknown"
    v2_dir = prepare_output_dir("exp_v2_nomode", tmp_path, "2026-12-04_120000")
    save_params({"n": 3}, v2_dir)
    save_results({"count": 8}, v2_dir)
    prov = run_provenance(
        repository=None,
        options=ProvenanceOptions(layer="confirmation"),
    )
    complete_run(v2_dir, prov, output_root=tmp_path)
    v2_report = verify_run(v2_dir)
    assert v2_report.ok
    assert v2_report.run_mode == "unknown"

    # 3. Malformed run_mode marker in manifest.json is rejected by verify_run
    bad_dir = prepare_output_dir("exp_bad_mode", tmp_path, "2026-12-04_120001")
    save_params({"n": 3}, bad_dir)
    save_results({"count": 8}, bad_dir)
    complete_run(bad_dir, {"git_commit": "0" * 40}, output_root=tmp_path)
    manifest_path = bad_dir / MANIFEST_FILENAME
    corrupted = json.loads(manifest_path.read_text(encoding="utf-8"))
    corrupted["run_mode"] = "forged_mode"
    manifest_path.write_text(json.dumps(corrupted), encoding="utf-8")
    bad_report = verify_run(bad_dir)
    assert not bad_report.ok
    assert any("Malformed run_mode" in e for e in bad_report.errors)

    # 4. Tampered artifact hash in v2 manifest still fails verification
    tamper_dir = prepare_output_dir("exp_tamper", tmp_path, "2026-12-04_120002")
    save_params({"n": 3}, tamper_dir)
    save_results({"count": 8}, tamper_dir)
    complete_run(
        tamper_dir,
        run_provenance(options=ProvenanceOptions(run_mode="exploration")),
        output_root=tmp_path,
    )
    (tamper_dir / "metrics.json").write_text('{"count": 999}\n', encoding="utf-8")
    tamper_report = verify_run(tamper_dir)
    assert not tamper_report.ok
    assert any("SHA-256 mismatch" in e for e in tamper_report.errors)


def test_exploration_record_captures_success_and_failure_and_promotion_is_immutable(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    sha = _init_git_repo(repo, {"README.md": "# Test\n"})
    input_file = repo / "data.csv"
    input_file.write_text("x,y\n1,2\n", encoding="utf-8")

    # Successful exploration run
    ok_run = record_exploration_run(
        "explore_demo",
        ExplorationSpec(
            question="Does condition B reduce cycle length vs baseline A?",
            conditions={"alpha": 0.2, "variant": "B"},
            comparator="baseline_A",
            seeds=[1, 2, 3],
            input_source={"name": "synthetic_csv", "path": str(input_file)},
            metrics={"observed_mean_cycle": 3.5, "unit": "steps", "denominator": 12},
            outcome="success",
        ),
        output_root=tmp_path / "outputs",
        repository=repo,
        source_sha=sha,
    )
    report = verify_run(ok_run)
    assert report.ok
    assert report.run_mode == RunMode.EXPLORATION.value

    # Failed exploration run is preserved as immutable failed record
    failed_run = record_exploration_run(
        "explore_demo",
        ExplorationSpec(
            question="Does condition C diverge?",
            conditions={"alpha": 9.9, "variant": "C"},
            comparator="baseline_A",
            seeds=[1],
            input_source="synthetic_in_memory",
            metrics={"diverged_steps": 100},
            outcome="failure",
            failure_reason="numerical overflow observed on seed 1",
        ),
        output_root=tmp_path / "outputs",
        repository=repo,
    )
    failed_report = verify_run(failed_run)
    assert not failed_report.ok
    assert failed_report.run_state == "failed"
    assert failed_report.run_mode == RunMode.EXPLORATION.value

    # Promote ok_run to a fresh plan; original run must remain byte-identical
    before_hashes = _snapshot_tree_hashes(ok_run)
    plans_dir = tmp_path / "plans"
    promo = promote_run_to_plan(
        ok_run,
        plans_dir,
        plan_id="confirm_plan_001",
        target_question="Confirm whether B beats A on fixed benchmark",
        target_population="n=4 synthetic boolean networks (N=16)",
        target_comparison="variant B vs baseline A",
        target_decision_rule="mean cycle diff >= 1.0 over all 16 networks",
        target_metrics=[
            {"name": "mean_cycle", "unit": "steps", "denominator": "16 networks"}
        ],
    )
    after_hashes = _snapshot_tree_hashes(ok_run)
    assert before_hashes == after_hashes
    assert promo.plan_json_path.is_file()
    assert promo.plan_markdown_path.is_file()
    assert promo.plan["executed"] is False
    assert promo.plan["published"] is False
    assert promo.plan["evidence_promoted"] is False
    assert promo.plan["requires_distinct_authorization"] is True
    assert promo.plan["source_run"]["run_id"] == ok_run.name
    assert promo.plan["source_run"]["run_mode"] == "exploration"
    assert promo.plan["source_run"]["executing_commit"] == sha

    # Promoting duplicate plan_id fails atomically via exclusive os.link
    with pytest.raises(FileExistsError):
        promote_run_to_plan(
            ok_run,
            plans_dir,
            plan_id="confirm_plan_001",
            target_question="q",
            target_population="p",
            target_comparison="c",
            target_decision_rule="r",
            target_metrics=[{"name": "m", "unit": "u", "denominator": "d"}],
        )

    # Promoting a lightweight Sandbox record -> Exploration draft preserves hash,
    # leaves source byte-identical, and NEVER exports command/raw output
    sbox_rec_path = tmp_path / "sbx-demo.sandbox.json"
    sbox_payload = {
        "schema_version": 1,
        "sandbox_id": "sbx-20261204-demo",
        "run_mode": "sandbox",
        "status": "completed",
        "command": {
            "executable_basename": "python3",
            "argc": 3,
            "argv_redacted": ["python3", "<redacted>", "<redacted>"],
        },
        "git_state": {"status": "present", "git_commit": sha, "git_dirty": True},
    }
    sbox_rec_path.write_text(json.dumps(sbox_payload), encoding="utf-8")
    sbox_before = sbox_rec_path.read_bytes()
    sbox_sha = sha256(sbox_before).hexdigest()

    sbox_promo = promote_run_to_plan(
        sbox_rec_path,
        plans_dir,
        plan_id="explore_from_sandbox_001",
        target_question="Explore synthetic behavior observed in sandbox",
        target_population="synthetic small fixture",
        target_comparison="variant vs baseline",
        target_decision_rule="record exploratory metric only",
        target_metrics=[{"name": "latency", "unit": "ms", "denominator": "1 run"}],
    )
    assert sbox_rec_path.read_bytes() == sbox_before
    assert sbox_promo.plan["target_run_mode"] == "exploration"
    assert sbox_promo.plan["evidence_promoted"] is False
    assert sbox_promo.plan["source_run"]["record_sha256"] == sbox_sha
    assert sbox_promo.plan["source_run"]["commands_exported"] is False
    assert sbox_promo.plan["source_run"]["raw_output_exported"] is False
    assert "python3" not in sbox_promo.plan_json_path.read_text(encoding="utf-8")

    # Direct Sandbox -> Confirmation promotion is refused
    with pytest.raises(ModeContractError):
        promote_run_to_plan(
            sbox_rec_path,
            plans_dir,
            plan_id="bad_sandbox_confirm",
            target_question="q",
            target_population="p",
            target_comparison="c",
            target_decision_rule="r",
            target_metrics=[{"name": "m", "unit": "u", "denominator": "d"}],
            target_mode="confirmation",
        )

    # Promoting into source_run dir itself is refused
    with pytest.raises(ModeContractError):
        promote_run_to_plan(
            ok_run,
            ok_run / "nested",
            plan_id="bad_dest",
            target_question="q",
            target_population="p",
            target_comparison="c",
            target_decision_rule="r",
            target_metrics=[{"name": "m", "unit": "u", "denominator": "d"}],
        )


def test_confirmation_prefreeze_enforces_policy_and_distinct_authorization(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "clean_repo"
    input_content = "id,val\n1,10\n"
    sha = _init_git_repo(repo, {"inputs/fixed.csv": input_content})
    input_path = repo / "inputs" / "fixed.csv"
    input_sha = sha256(input_path.read_bytes()).hexdigest()

    auth = ConfirmationAuthorization(
        authorized_by="researcher-lead",
        authorized_utc="2026-12-04T13:00:00+00:00",
        policy_id="pol-confirm-01",
        scope_note="synthetic CPU confirmation fixture",
        approved=True,
    )
    prefreeze = ConfirmationPreFreeze(
        question="Verify fixed synthetic count",
        population="2 rows",
        comparison="observed vs expected 10",
        metrics=[{"name": "sum_val", "unit": "points", "denominator": "1 row"}],
        decision_rule="sum_val == 10",
        executing_commit=sha,
        input_refs=[{"path": str(input_path), "sha256": input_sha}],
        authorization=auth,
        seeds=[42],
        source_sha=sha,
        is_synthetic_fixture=True,
    )

    called = {"count": 0}

    def runner(_run_dir: Path) -> dict[str, object]:
        called["count"] += 1
        return {"sum_val": 10, "unit": "points", "denominator": "1 row"}

    # Defaults on ExperimentPolicy and ConfirmationAuthorization are untrusted/false
    default_pol = ExperimentPolicy(policy_id="pol-default", status="active")
    assert default_pol.authoritative is False
    default_auth = ConfirmationAuthorization(
        authorized_by="user",
        authorized_utc="2026-12-04T13:00:00+00:00",
        policy_id="pol-default",
        scope_note="note",
    )
    assert default_auth.approved is False

    # 1. Missing policy -> refused before runner
    with pytest.raises(ConfirmationPolicyError):
        execute_confirmation_run(
            "conf_test",
            prefreeze,
            runner,
            policy=None,
            output_root=tmp_path / "out",
            repository=repo,
        )
    assert called["count"] == 0

    # 1b. Non-fixture call refused even with active policy (no authority adapter)
    with pytest.raises(ConfirmationPolicyError, match="fixture-only"):
        execute_confirmation_run(
            "conf_test",
            prefreeze,
            runner,
            policy=ExperimentPolicy(policy_id="pol-confirm-01", status="active"),
            output_root=tmp_path / "out",
            repository=repo,
            allow_fixture_only=False,
        )
    assert called["count"] == 0

    # 2. Frozen or denied policy -> ALWAYS refused even with allow_fixture_only=True
    for blocked_status in ("frozen", "denied"):
        with pytest.raises(ConfirmationPolicyError):
            execute_confirmation_run(
                "conf_test",
                prefreeze,
                runner,
                policy=ExperimentPolicy(
                    policy_id="pol-confirm-01",
                    status=blocked_status,
                    reason="experiment freeze active",
                ),
                output_root=tmp_path / "out",
                repository=repo,
                allow_fixture_only=True,
            )
    assert called["count"] == 0

    # 3. Missing distinct authorization -> refused (never inferred from run_mode)
    unauth = ConfirmationPreFreeze(
        question=prefreeze.question,
        population=prefreeze.population,
        comparison=prefreeze.comparison,
        metrics=prefreeze.metrics,
        decision_rule=prefreeze.decision_rule,
        executing_commit=sha,
        input_refs=prefreeze.input_refs,
        authorization=None,
        seeds=[42],
        source_sha=sha,
        is_synthetic_fixture=True,
    )
    with pytest.raises(ConfirmationPolicyError):
        execute_confirmation_run(
            "conf_test",
            unauth,
            runner,
            policy=ExperimentPolicy(policy_id="pol-confirm-01", status="fixture_only"),
            output_root=tmp_path / "out",
            repository=repo,
            allow_fixture_only=True,
        )
    assert called["count"] == 0

    # 4. Fixture-only active policy + distinct auth + clean commit + fixed input -> ok
    outcome = execute_confirmation_run(
        "conf_test",
        prefreeze,
        runner,
        policy=ExperimentPolicy(
            policy_id="pol-confirm-01",
            status="fixture_only",
            allowed_commit_shas=(sha,),
        ),
        output_root=tmp_path / "out",
        repository=repo,
        allow_fixture_only=True,
    )
    assert called["count"] == 1
    assert outcome.integrity_check.ok
    assert outcome.integrity_check.run_mode == "confirmation"
    assert outcome.execution_scope == "synthetic_fixture_only"
    assert (
        outcome.verification_scope
        == "in_process_integrity_check_only_not_independent_review"
    )

    # 5. Dirty worktree is refused for Confirmation
    (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    with pytest.raises(ModeContractError, match="clean git worktree"):
        execute_confirmation_run(
            "conf_test",
            prefreeze,
            runner,
            policy=ExperimentPolicy(policy_id="pol-confirm-01", status="fixture_only"),
            output_root=tmp_path / "out",
            repository=repo,
            allow_fixture_only=True,
        )


def test_sandbox_blocked_and_exploration_separated_in_mathkb_and_mcp(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "research_repo"
    conf_md = "# 確認研究記録\n\n確認済みの有限結果。\n"
    expl_md = "# 探索研究記録\n\n探索段階の承認済み観察。\n"
    sbox_md = "# Sandbox メモ\n\nこれは決して公開されてはならない。\n"
    sha = _init_git_repo(
        repo,
        {
            "docs/studies/confirm_01.md": conf_md,
            "docs/studies/explore_01.md": expl_md,
            "docs/studies/sandbox_forged.md": sbox_md,
            "sandbox/scratch_note.md": sbox_md,
        },
    )
    conf_sha = hash_body(conf_md)
    expl_sha = hash_body(expl_md)
    sbox_sha = hash_body(sbox_md)
    repos = {"r": repo}

    # Pre-read admission check blocks sandbox BEFORE reading blob
    assert not check_corpus_admission(
        {
            "repo": "r",
            "commit_sha": sha,
            "path": "docs/studies/sandbox_forged.md",
            "record_category": "research",
            "approved": True,
            "run_mode": "sandbox",
            "expected_blob_sha256": sbox_sha,
        },
        target_corpus="confirmation",
    ).admitted

    # Forged sandbox path rejected even if run_mode omitted
    assert not check_corpus_admission(
        {
            "repo": "r",
            "commit_sha": sha,
            "path": "sandbox/scratch_note.md",
            "record_category": "research",
            "approved": True,
        },
        target_corpus="confirmation",
    ).admitted

    # Strict Confirmation requires explicit approval, pinned SHA, content hash,
    # and a separate independent verification receipt (rejects legacy unknown)
    strict_records = export_confirmation_mathkb_jsonl(
        [
            {
                "repo": "r",
                "commit_sha": sha,
                "path": "docs/studies/confirm_01.md",
                "record_category": "research",
                "approved": True,
                "run_mode": "confirmation",
                "expected_blob_sha256": conf_sha,
                "verification_receipt": {
                    "status": "verified",
                    "independent_process": True,
                    "verifier_id": "independent-reviewer-01",
                    "verified_utc": "2026-12-04T13:15:00+00:00",
                    "verified_commit_sha": sha,
                    "verified_blob_sha256": conf_sha,
                },
            }
        ],
        tmp_path / "confirm_strict.jsonl",
        repo_roots=repos,
    )
    assert len(strict_records) == 1
    assert strict_records[0]["corpus_tier"] == "confirmation"

    # Strict Confirmation rejects missing receipt, missing digest, and legacy unknown
    for bad_strict in (
        {
            "repo": "r",
            "commit_sha": sha,
            "path": "docs/studies/confirm_01.md",
            "record_category": "research",
            "approved": True,
            "run_mode": "confirmation",
            "expected_blob_sha256": conf_sha,
        },
        {
            "repo": "r",
            "commit_sha": sha,
            "path": "docs/studies/confirm_01.md",
            "record_category": "research",
            "approved": True,
            "verification_receipt": {
                "status": "verified",
                "independent_process": True,
                "verifier_id": "v",
                "verified_utc": "2026-12-04T13:15:00+00:00",
                "verified_commit_sha": sha,
                "verified_blob_sha256": conf_sha,
            },
        },
    ):
        with pytest.raises(IntegrationContractError):
            export_confirmation_mathkb_jsonl(
                [bad_strict], tmp_path / "fail_strict.jsonl", repo_roots=repos
            )

    # Legacy compat export preserves unknown as legacy_compat (never reclassifies)
    legacy_records = export_mathkb_jsonl(
        [
            {
                "repo": "r",
                "commit_sha": sha,
                "path": "docs/studies/confirm_01.md",
                "record_category": "research",
                "approved": True,
            }
        ],
        tmp_path / "legacy_compat.jsonl",
        repo_roots=repos,
    )
    assert legacy_records[0]["run_mode"] == "unknown"
    assert legacy_records[0]["corpus_tier"] == "legacy_compat"

    # MathKB confirmation export accepts confirmation, rejects sandbox & exploration
    conf_records = export_mathkb_jsonl(
        [
            {
                "repo": "r",
                "commit_sha": sha,
                "path": "docs/studies/confirm_01.md",
                "record_category": "research",
                "approved": True,
                "run_mode": "confirmation",
                "expected_blob_sha256": conf_sha,
            }
        ],
        tmp_path / "confirm.jsonl",
        repo_roots=repos,
    )
    assert len(conf_records) == 1
    assert conf_records[0]["run_mode"] == "confirmation"
    assert conf_records[0]["corpus_tier"] == "confirmation"

    for bad_mode, bad_path, bad_sha in (
        ("sandbox", "docs/studies/sandbox_forged.md", sbox_sha),
        ("exploration", "docs/studies/explore_01.md", expl_sha),
        ("bogus", "docs/studies/confirm_01.md", conf_sha),
    ):
        with pytest.raises(IntegrationContractError):
            export_mathkb_jsonl(
                [
                    {
                        "repo": "r",
                        "commit_sha": sha,
                        "path": bad_path,
                        "record_category": "research",
                        "approved": True,
                        "run_mode": bad_mode,
                        "expected_blob_sha256": bad_sha,
                    }
                ],
                tmp_path / "should_fail.jsonl",
                repo_roots=repos,
            )

    # Approved Exploration exports on its own dedicated channel (commit+hash+approval)
    expl_records = export_exploration_mathkb_jsonl(
        [
            {
                "repo": "r",
                "commit_sha": sha,
                "path": "docs/studies/explore_01.md",
                "record_category": "research",
                "approved": True,
                "run_mode": "exploration",
                "expected_blob_sha256": expl_sha,
            }
        ],
        tmp_path / "explore.jsonl",
        repo_roots=repos,
    )
    assert len(expl_records) == 1
    assert expl_records[0]["corpus_tier"] == "exploration"

    with pytest.raises(IntegrationContractError):
        export_exploration_mathkb_jsonl(
            [
                {
                    "repo": "r",
                    "commit_sha": sha,
                    "path": "docs/studies/explore_01.md",
                    "record_category": "research",
                    "approved": True,
                    "run_mode": "exploration",
                }
            ],
            tmp_path / "fail_nohash.jsonl",
            repo_roots=repos,
        )

    # OfflineMockMcp separates confirmation search from exploration & blocks sandbox
    mcp = OfflineMockMcp(conf_records, exploration_documents=expl_records)
    assert len(mcp.search_documents("確認")) == 1
    assert mcp.search_documents("探索段階") == []
    assert len(mcp.search_exploration_documents("探索段階")) == 1
    assert mcp.search_exploration_documents("確認済み") == []

    with pytest.raises(IntegrationContractError):
        OfflineMockMcp(
            [
                {
                    "doc_key": "r:docs/studies/sandbox_forged.md",
                    "repo": "r",
                    "path": "docs/studies/sandbox_forged.md",
                    "commit_sha": sha,
                    "blob_sha256": sbox_sha,
                    "run_mode": "sandbox",
                    "body": sbox_md,
                }
            ]
        )


def test_hub_contract_and_static_view_exclude_sandbox_and_separate_exploration(
    tmp_path: Path,
) -> None:
    sha = "a" * 40
    conf_sha = "1" * 64
    expl_sha = "2" * 64
    sbox_sha = "3" * 64

    hub_manifest = {
        "schema_version": 1,
        "derived_html_policy": "derived_never_authoritative",
        "entry": "docs/studies/confirm_01.md",
        "sources": [
            {
                "path": "docs/studies/confirm_01.md",
                "source_sha": sha,
                "blob_sha256": conf_sha,
                "run_mode": "confirmation",
            }
        ],
        "exploration_sources": [
            {
                "path": "docs/studies/explore_01.md",
                "source_sha": sha,
                "blob_sha256": expl_sha,
                "run_mode": "exploration",
                "approved": True,
            }
        ],
        "selected_aggregates": [
            {"path": "docs/studies/summary.csv", "run_mode": "confirmation"}
        ],
    }
    assert validate_hub_manifest(hub_manifest).ok

    hub_view = build_researcher_hub_view(
        hub_manifest,
        proof_states=[],
        experiments=[{"id": "e_legacy", "layer": "confirmation"}],
        exploration_experiments=[
            {
                "id": "e_expl",
                "path": "docs/studies/explore_01.md",
                "source_sha": sha,
                "blob_sha256": expl_sha,
                "run_mode": "exploration",
                "approved": True,
            }
        ],
    )
    # Legacy experiment without run_mode -> "unknown", NOT inferred from layer
    assert hub_view["experiments"][0]["run_mode"] == "unknown"
    assert len(hub_view["exploration_views"]) == 1

    bad_hub = {
        **hub_manifest,
        "selected_aggregates": [
            {"path": "docs/studies/summary.csv", "run_mode": "sandbox"}
        ],
    }
    assert not validate_hub_manifest(bad_hub).ok

    # Hub rejects synthetic tagged nested sandbox/exploration records in
    # entry, recent_changes, and proof_states BEFORE returning view
    bad_nested_recent = {
        **hub_manifest,
        "recent_changes": [
            {"summary": "update", "nested": {"meta": {"run_mode": "sandbox"}}}
        ],
    }
    assert not validate_hub_manifest(bad_nested_recent).ok

    bad_entry_manifest = {**hub_manifest, "entry": "sandbox/leak.md"}
    assert not validate_hub_manifest(bad_entry_manifest).ok

    with pytest.raises(IntegrationContractError):
        build_researcher_hub_view(
            hub_manifest,
            proof_states=[
                {"id": "p1", "provenance": {"origin": {"run_mode": "sandbox"}}}
            ],
            experiments=[],
        )

    with pytest.raises(IntegrationContractError):
        build_researcher_hub_view(
            hub_manifest,
            proof_states=[],
            experiments=[{"id": "s1", "run_mode": "sandbox"}],
        )

    doc_contract = {
        "schema_version": 1,
        "document_state": "approved",
        "decision_state": "not_applicable",
        "run_state": "completed",
        "run_mode": "sandbox",
        "layer": "exploration",
        "record_category": "research",
        "source_sha": sha,
        "executing_commit": sha,
        "claims": [
            {
                "local_id": "c1",
                "statement": "test",
                "evidence_class": "hypothesis",
                "legacy_evidence": "exploratory",
                "sources": [{"ref": "x"}],
            }
        ],
    }
    assert not validate_document_contract(doc_contract).ok

    html_out = tmp_path / "view.html"
    rendered = render_offline_static_view(
        title="研究ビュー <script>alert(1)</script>",
        confirmation_records=[
            {
                "path": "docs/studies/confirm_01.md",
                "title": "確認 <img src=x onerror=alert(1)>",
                "commit_sha": sha,
                "blob_sha256": conf_sha,
                "run_mode": "confirmation",
                "approved": True,
            }
        ],
        exploration_records=[
            {
                "path": "docs/studies/explore_01.md",
                "title": "探索記録",
                "commit_sha": sha,
                "blob_sha256": expl_sha,
                "run_mode": "exploration",
                "approved": True,
            }
        ],
        output_path=html_out,
    )
    assert STATIC_VIEW_CSP in rendered
    assert "<script>alert(1)</script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "http://" not in rendered
    assert "https://" not in rendered
    assert "<form" not in rendered.lower()
    assert 'data-tier="confirmation"' in rendered
    assert 'data-tier="exploration"' in rendered

    with pytest.raises(IntegrationContractError):
        render_offline_static_view(
            title="Leak check",
            confirmation_records=[
                {
                    "path": "docs/studies/sandbox_forged.md",
                    "commit_sha": sha,
                    "blob_sha256": sbox_sha,
                    "run_mode": "sandbox",
                    "approved": True,
                }
            ],
        )
