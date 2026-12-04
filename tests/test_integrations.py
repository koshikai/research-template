"""Tests for P1 offline MathKB export, proofGraph spans (CRLF/JP), and Hub contracts."""

from __future__ import annotations

import json
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest

from ai_research_template.integrations import (
    IntegrationContractError,
    OfflineMockMcp,
    build_researcher_hub_view,
    check_evidence_spans,
    export_mathkb_jsonl,
    export_operations_catalog,
    hash_body,
    validate_hub_manifest,
    validate_proof_review,
)


def _init_sample_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True
    )
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True)

    files = {
        "docs/studies/0001_cycle.md": (
            "# 周期写像の有限確認\r\n"
            "\r\n"
            "仮定1: f は有限集合 {0,1}^3 上の全単射である。\r\n"
            "補題1: n=3 では全 8 状態に不動点が存在しない。\r\n"
            "定理1: 仮定1と補題1より全状態は長さ 2 以上の周期軌道に属する。\r\n"
            "証明: 有限全単射では全状態が周期軌道に属し、"
            "補題1により長さ1を除外できる。\r\n"
        ),
        "docs/templates/study.md": "# ひな形\nテンプレート本文\n",
        "docs/studies/0002_secret.md": (
            "# 秘密\nAPI_KEY=sk-1234567890abcdefghijklmnop\n"
        ),
        "raw/run.log": "raw log line\n",
        "docs/studies/rendered.html": "<h1>derived</h1>\n",
    }
    for rel, content in files.items():
        path = repo_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=repo_dir, check=True)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()


def test_mathkb_jsonl_export_enforces_pinned_sha_and_excludes_contamination(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "sample_repo"
    sha = _init_sample_git_repo(repo_dir)
    repos = {"sample_repo": repo_dir}
    out_jsonl = tmp_path / "corpus.jsonl"

    study_bytes = (repo_dir / "docs" / "studies" / "0001_cycle.md").read_bytes()
    study_hash = sha256(study_bytes).hexdigest()

    records = export_mathkb_jsonl(
        [
            {
                "repo": "sample_repo",
                "commit_sha": sha,
                "path": "docs/studies/0001_cycle.md",
                "record_category": "research",
                "approved": True,
                "expected_blob_sha256": study_hash,
            }
        ],
        out_jsonl,
        repo_roots=repos,
    )
    assert len(records) == 1
    parsed = json.loads(out_jsonl.read_text("utf-8").strip())
    assert parsed["doc_key"] == "sample_repo:docs/studies/0001_cycle.md"
    assert parsed["commit_sha"] == sha
    assert parsed["blob_sha256"] == study_hash
    assert parsed["title"] == "周期写像の有限確認"
    assert parsed["kind"] == "study"

    # Separate operations/template catalog succeeds on its own channel
    ops_out = tmp_path / "ops_catalog.json"
    catalog = export_operations_catalog(
        [
            {
                "repo": "sample_repo",
                "commit_sha": sha,
                "path": "docs/templates/study.md",
                "record_category": "template",
            }
        ],
        ops_out,
        repo_roots=repos,
    )
    assert catalog["catalog_kind"] == "operations_and_templates"
    assert len(catalog["items"]) == 1

    # Negative cases: bad SHA/hash, unapproved, template/raw/secret/html
    bad_cases = [
        {
            "repo": "sample_repo",
            "commit_sha": "0" * 40,
            "path": "docs/studies/0001_cycle.md",
            "record_category": "research",
            "approved": True,
        },
        {
            "repo": "sample_repo",
            "commit_sha": sha,
            "path": "docs/studies/0001_cycle.md",
            "record_category": "research",
            "approved": True,
            "expected_blob_sha256": "f" * 64,
        },
        {
            "repo": "sample_repo",
            "commit_sha": sha,
            "path": "docs/studies/0001_cycle.md",
            "record_category": "research",
            "approved": False,
        },
        {
            "repo": "sample_repo",
            "commit_sha": sha,
            "path": "docs/templates/study.md",
            "record_category": "research",
            "approved": True,
        },
        {
            "repo": "sample_repo",
            "commit_sha": sha,
            "path": "docs/templates/study.md",
            "record_category": "template",
            "approved": True,
        },
        {
            "repo": "sample_repo",
            "commit_sha": sha,
            "path": "docs/studies/0002_secret.md",
            "record_category": "research",
            "approved": True,
        },
        {
            "repo": "sample_repo",
            "commit_sha": sha,
            "path": "raw/run.log",
            "record_category": "research",
            "approved": True,
        },
        {
            "repo": "sample_repo",
            "commit_sha": sha,
            "path": "docs/studies/rendered.html",
            "record_category": "research",
            "approved": True,
        },
    ]
    for bad in bad_cases:
        with pytest.raises(IntegrationContractError):
            export_mathkb_jsonl([bad], tmp_path / "bad.jsonl", repo_roots=repos)


def test_proof_graph_crlf_japanese_line_spans_and_mock_mcp(tmp_path: Path) -> None:
    repo_dir = tmp_path / "proof_repo"
    sha = _init_sample_git_repo(repo_dir)
    doc_path = "docs/studies/0001_cycle.md"
    body = (repo_dir / doc_path).read_bytes().decode("utf-8")
    assert "\r\n" in body
    body_hash = hash_body(body)
    doc_key = f"proof_repo:{doc_path}"

    # 1-based inclusive line numbers on CRLF Japanese document
    check_evidence_spans(
        body,
        [
            {"start": 3, "end": 3, "quote": "全単射である"},
            {"start": 4, "end": 4, "quote": "不動点が存在しない"},
            {
                "start": 4,
                "end": 5,
                "quote": "不動点が存在しない。\n定理1: 仮定1と補題1より",
            },
        ],
    )

    review = {
        "docKey": doc_key,
        "bodyHash": body_hash,
        "approved": True,
        "statements": [
            {
                "id": "lem_no_fixed",
                "kind": "lemma",
                "label": "補題1",
                "claim": {"start": 4, "end": 4, "quote": "不動点が存在しない"},
                "assumptions": [],
            },
            {
                "id": "thm_periodic",
                "kind": "theorem",
                "label": "定理1",
                "claim": {"start": 5, "end": 5, "quote": "周期軌道に属する"},
                "assumptions": [
                    {"start": 3, "end": 3, "quote": "有限集合 {0,1}^3 上の全単射"}
                ],
            },
        ],
        "proofs": [
            {
                "id": "prf_periodic",
                "proves": "thm_periodic",
                "evidence": {
                    "start": 6,
                    "end": 6,
                    "quote": (
                        "証明: 有限全単射では全状態が周期軌道に属し、"
                        "補題1により長さ1を除外できる。"
                    ),
                },
                "uses": [
                    {
                        "target": {
                            "docKey": doc_key,
                            "bodyHash": body_hash,
                            "localId": "lem_no_fixed",
                        },
                        "reference": "補題1",
                        "evidence": {
                            "start": 6,
                            "end": 6,
                            "quote": "補題1により長さ1を除外",
                        },
                    }
                ],
            }
        ],
    }
    validate_proof_review(body, review)

    doc_record = {
        "doc_key": doc_key,
        "repo": "proof_repo",
        "path": doc_path,
        "commit_sha": sha,
        "blob_sha256": body_hash,
        "title": "周期写像の有限確認",
        "kind": "study",
        "body": body,
    }
    mcp = OfflineMockMcp([doc_record], [review])
    hits = mcp.search_documents("周期軌道", kind="study")
    assert len(hits) == 1
    assert hits[0]["doc_key"] == doc_key
    assert mcp.get_document(doc_key) is not None

    stmts = mcp.list_proof_statements(doc_key)
    assert len(stmts) == 2
    deps = mcp.get_proof_dependencies(doc_key, "thm_periodic")
    assert len(deps) == 1
    assert deps[0]["target"]["id"] == "lem_no_fixed"
    assert deps[0]["application"]["start"] == 6

    # Reject wrong bodyHash, bad span, out-of-proof use, and evidence_class
    bad_hash = {**review, "bodyHash": "0" * 64}
    with pytest.raises(IntegrationContractError, match="bodyHash"):
        validate_proof_review(body, bad_hash)

    with pytest.raises(IntegrationContractError, match="Quote does not match"):
        check_evidence_spans(
            body, [{"start": 1, "end": 1, "quote": "不動点が存在しない"}]
        )

    with pytest.raises(IntegrationContractError, match="Quote does not match"):
        check_evidence_spans(body, [{"start": 1, "end": 99, "quote": "補題1"}])

    outside_use = json.loads(json.dumps(review))
    outside_use["proofs"][0]["uses"][0]["evidence"] = {
        "start": 4,
        "end": 4,
        "quote": "補題1",
    }
    with pytest.raises(IntegrationContractError, match="outside its proof"):
        validate_proof_review(body, outside_use)

    mixed_ev = {**review, "evidence_class": "paper_proof"}
    with pytest.raises(IntegrationContractError, match="evidence_class"):
        validate_proof_review(body, mixed_ev)


def test_hub_manifest_and_researcher_view_contract() -> None:
    valid_manifest = {
        "schema_version": 1,
        "derived_html_policy": "derived_never_authoritative",
        "entry": "docs/studies/finite_map.md",
        "recent_changes": [
            {"date": "2026-12-04", "summary": "vNext 契約と最小 CPU 実行例を追加"}
        ],
        "sources": [
            {
                "repo": "sample-research-repo",
                "path": "docs/studies/finite_map.md",
                "source_sha": "a" * 40,
                "blob_sha256": "1" * 64,
            },
            {
                "repo": "sample-research-repo",
                "path": "results/selected_summary.csv",
                "source_sha": "a" * 40,
                "blob_sha256": "2" * 64,
            },
        ],
        "selected_aggregates": [
            {"path": "results/selected_summary.csv", "kind": "table"}
        ],
    }
    assert validate_hub_manifest(valid_manifest, mode="research").ok

    view = build_researcher_hub_view(
        valid_manifest,
        proof_states=[
            {"id": "n3_zero_fixed_points", "evidence_class": "finite_exhaustive"}
        ],
        experiments=[
            {"run_id": "r1", "layer": "exploration", "metric": 1.4},
            {"run_id": "r2", "layer": "confirmation", "metric": 1.5},
        ],
        filter_layer="confirmation",
    )
    assert view["mode"] == "offline_data_contract_demo_no_prod_ui"
    assert [e["run_id"] for e in view["experiments"]] == ["r2"]

    # Reject HTML, examples, templates, raw logs in research mode, and unknown mode
    bad_html = json.loads(json.dumps(valid_manifest))
    bad_html["sources"][0]["path"] = "portal/index.html"
    assert not validate_hub_manifest(bad_html).ok

    bad_example = json.loads(json.dumps(valid_manifest))
    bad_example["sources"][0]["path"] = "docs/examples/contracts/sample_study.md"
    assert not validate_hub_manifest(bad_example, mode="research").ok
    assert validate_hub_manifest(bad_example, mode="fixture_demo").ok

    bad_template = json.loads(json.dumps(valid_manifest))
    bad_template["sources"][0]["path"] = "docs/templates/study.md"
    assert not validate_hub_manifest(bad_template, mode="research").ok

    bad_raw = json.loads(json.dumps(valid_manifest))
    bad_raw["selected_aggregates"].append({"path": "raw/full_trace.csv"})
    assert not validate_hub_manifest(bad_raw).ok

    assert not validate_hub_manifest(valid_manifest, mode="unknown_mode").ok
