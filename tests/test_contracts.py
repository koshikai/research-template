"""Tests for P0 document/claim contracts, evidence mapping, and non-promotion."""

from __future__ import annotations

from ai_research_template.contracts import (
    EvidenceClass,
    map_evidence_to_legacy,
    validate_document_contract,
)

SHA_A = "a" * 40
SHA_B = "b" * 40


def _sample_markdown() -> str:
    return (
        "# 有限状態空間の周期遷移確認\n\n"
        "## 要約\n3 ノード写像の全 8 状態を確認した。\n\n"
        "## 問い\n不動点は存在するか。\n\n"
        "## 結果\n全 8 状態中 0 個。\n\n"
        "## 意味\n全状態が周期軌道に乗る。\n\n"
        "## 限界\nn=3 の有限範囲に限定される。\n\n"
        "## 再現方法\n`uv run --locked python scripts/run_cpu_example.py`\n\n"
        "## 出典\n`scripts/run_cpu_example.py`\n"
    )


def _base_contract(
    *, source_sha: str | None = SHA_A, executing_commit: str | None = SHA_A
) -> dict:
    return {
        "schema_version": 1,
        "document_state": "approved",
        "decision_state": "not_applicable",
        "run_state": "completed",
        "layer": "confirmation",
        "record_category": "research",
        "source_sha": source_sha,
        "executing_commit": executing_commit,
        "claims": [
            {
                "local_id": "claim_fixed_points",
                "statement": "n=3 のシフト反転写像に不動点は存在しない（0 / 8 状態）。",
                "evidence_class": "finite_exhaustive",
                "legacy_evidence": "exact",
                "sources": [
                    {
                        "ref": "outputs/cpu_boolean_example/run1/metrics.json",
                        "source_sha": source_sha,
                        "executing_commit": executing_commit,
                    }
                ],
            }
        ],
    }


def test_valid_contract_accepts_both_equal_and_distinct_source_and_executing_sha() -> (
    None
):
    same_commit = _base_contract(source_sha=SHA_A, executing_commit=SHA_A)
    res_same = validate_document_contract(same_commit, _sample_markdown())
    assert res_same.ok, res_same.errors

    distinct_commit = _base_contract(source_sha=SHA_A, executing_commit=SHA_B)
    res_diff = validate_document_contract(distinct_commit, _sample_markdown())
    assert res_diff.ok, res_diff.errors


def test_rejects_mixed_claims_with_blanket_exact() -> None:
    contract = _base_contract()
    contract["blanket_legacy_evidence"] = "exact"
    contract["claims"].append(
        {
            "local_id": "claim_scaling_hypothesis",
            "statement": "一般の n でも同様の傾向が成り立つと推測する。",
            "evidence_class": "hypothesis",
            "legacy_evidence": "exploratory",
            "sources": [{"ref": "docs/notes.md"}],
        }
    )
    res = validate_document_contract(contract)
    assert not res.ok
    assert any("blanket_legacy_evidence ('exact')" in e for e in res.errors)


def test_forbids_evidence_promotion_and_allows_conservative_downgrade() -> None:
    promoted = _base_contract()
    promoted["claims"][0]["evidence_class"] = "empirical"
    promoted["claims"][0]["legacy_evidence"] = "exact"
    res_promoted = validate_document_contract(promoted)
    assert not res_promoted.ok
    assert any("Evidence promotion is forbidden" in e for e in res_promoted.errors)

    downgraded = _base_contract()
    downgraded["claims"][0]["evidence_class"] = "paper_proof"
    downgraded["claims"][0]["legacy_evidence"] = "empirical"
    res_downgraded = validate_document_contract(downgraded)
    assert res_downgraded.ok
    assert any("conservatively downgraded" in w for w in res_downgraded.warnings)


def test_rejects_unverified_lean_checked_and_self_sha_embedding() -> None:
    lean_claim = _base_contract()
    lean_claim["claims"][0]["evidence_class"] = "lean_checked"
    lean_claim["claims"][0]["legacy_evidence"] = "exact"
    res = validate_document_contract(lean_claim)
    assert not res.ok
    assert any("toolchain_verified=true" in e for e in res.errors)

    self_sha_meta = _base_contract()
    self_sha_meta["self_sha"] = "0" * 64
    res_meta = validate_document_contract(self_sha_meta)
    assert not res_meta.ok
    assert any("self-SHA" in e for e in res_meta.errors)

    body_with_self_sha = _sample_markdown() + f"\nblob_sha256: {'0' * 64}\n"
    res_body = validate_document_contract(_base_contract(), body_with_self_sha)
    assert not res_body.ok
    assert any("self-SHA" in e for e in res_body.errors)

    # Audit #5: prose mentioning 'self-SHA' or citing another source SHA is valid
    prose_mention = (
        _sample_markdown()
        + f"\n注意: 本文に self-SHA を埋め込まない。参照 source_sha: {SHA_B}\n"
    )
    res_prose = validate_document_contract(_base_contract(), prose_mention)
    assert res_prose.ok, res_prose.errors


def test_blanket_legacy_evidence_rejects_promotion_at_all_levels() -> None:
    """Audit #5: hypothesis-only claims cannot claim document blanket 'empirical'."""
    hyp_contract = _base_contract()
    hyp_contract["blanket_legacy_evidence"] = "empirical"
    hyp_contract["claims"] = [
        {
            "local_id": "hyp_only",
            "statement": "探索的仮説のみ。",
            "evidence_class": "hypothesis",
            "legacy_evidence": "exploratory",
            "sources": [{"ref": "docs/notes.md"}],
        }
    ]
    res = validate_document_contract(hyp_contract)
    assert not res.ok
    assert any("cannot exceed the weakest claim evidence" in e for e in res.errors)

    # Conservative blanket 'exploratory' over hypothesis-only is allowed
    hyp_contract["blanket_legacy_evidence"] = "exploratory"
    assert validate_document_contract(hyp_contract).ok


def test_blanket_legacy_evidence_respects_conservatively_downgraded_claim() -> None:
    """paper_proof explicitly downgraded to exploratory cannot get blanket exact."""
    downgraded_doc = _base_contract()
    downgraded_doc["claims"] = [
        {
            "local_id": "conservative_proof",
            "statement": "紙上証明の草稿だが探索扱いとして記録する。",
            "evidence_class": "paper_proof",
            "legacy_evidence": "exploratory",
            "sources": [{"ref": "docs/notes.md"}],
        }
    ]

    for stronger in ("exact", "empirical"):
        downgraded_doc["blanket_legacy_evidence"] = stronger
        res = validate_document_contract(downgraded_doc)
        assert not res.ok
        assert any("cannot exceed the weakest claim evidence" in e for e in res.errors)

    # Matching conservative blanket 'exploratory' is accepted
    downgraded_doc["blanket_legacy_evidence"] = "exploratory"
    res_ok = validate_document_contract(downgraded_doc)
    assert res_ok.ok, res_ok.errors


def test_separates_layer_and_record_category_and_maps_evidence() -> None:
    bad = _base_contract()
    bad["layer"] = "operations"  # record_category value must not be accepted as layer
    res = validate_document_contract(bad)
    assert not res.ok
    assert any("Invalid layer" in e for e in res.errors)

    mapped_lean = map_evidence_to_legacy(EvidenceClass.LEAN_CHECKED)
    assert mapped_lean["legacy_evidence"] == "exact"
    assert mapped_lean["machine_checked"] is True

    mapped_paper = map_evidence_to_legacy(EvidenceClass.PAPER_PROOF)
    assert mapped_paper["legacy_evidence"] == "exact"
    assert mapped_paper["machine_checked"] is False

    mapped_hyp = map_evidence_to_legacy(EvidenceClass.HYPOTHESIS)
    assert mapped_hyp["legacy_evidence"] == "exploratory"
