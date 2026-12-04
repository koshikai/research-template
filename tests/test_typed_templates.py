"""Tests for typed Markdown templates under docs/templates/."""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_research_template.contracts import (
    RECOMMENDED_JP_SECTIONS,
    validate_japanese_markdown_structure,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = REPO_ROOT / "docs" / "templates"

TYPED_TEMPLATES = (
    "exploration-note.md",
    "confirmation-prereg.md",
    "synthesis-memo.md",
    "proof-decision.md",
)

DISCOURAGED_WORDS = ("チェックリスト", "コア", "ゲート")


@pytest.mark.parametrize("filename", TYPED_TEMPLATES)
def test_typed_template_passes_markdown_structure_without_warnings(
    filename: str,
) -> None:
    path = TEMPLATES_DIR / filename
    assert path.is_file(), f"Missing template: {path}"
    body = path.read_text(encoding="utf-8")

    result = validate_japanese_markdown_structure(body)
    assert result.ok, f"{filename} errors: {result.errors}"
    assert result.warnings == [], f"{filename} warnings: {result.warnings}"

    for section in RECOMMENDED_JP_SECTIONS:
        assert f"## {section}" in body

    for word in DISCOURAGED_WORDS:
        assert word not in body, f"{filename} contains discouraged word {word!r}"


@pytest.mark.parametrize("filename", TYPED_TEMPLATES)
def test_typed_template_separates_authorization_publication_and_verification(
    filename: str,
) -> None:
    body = (TEMPLATES_DIR / filename).read_text(encoding="utf-8")
    assert "実験実行承認" in body
    assert "外部公開・本番反映" in body
    assert "独立検証" in body
    assert "`source_sha`" in body
    assert "`executing_commit`" in body
    assert "`record_category`" in body
    assert "`layer`" in body
    assert "`evidence_class`" in body
    assert "`run_mode`" in body
    assert "`unknown`" in body


def test_typed_templates_cover_exploration_confirmation_synthesis_and_proof() -> None:
    exploration = (TEMPLATES_DIR / "exploration-note.md").read_text(encoding="utf-8")
    assert "`layer`: `exploration`" in exploration
    assert "`finite_exhaustive`" in exploration
    assert "Exploration チャネル" in exploration
    assert "独立 seed" in exploration
    assert "観測された差" in exploration
    assert "改変・再実行" in exploration

    confirmation = (TEMPLATES_DIR / "confirmation-prereg.md").read_text(
        encoding="utf-8"
    )
    assert "`layer`: `confirmation`" in confirmation
    assert "事前登録" in confirmation
    assert "verify_run" in confirmation
    assert "改変・再実行" in confirmation

    synthesis = (TEMPLATES_DIR / "synthesis-memo.md").read_text(encoding="utf-8")
    assert "aggregation_parents" in synthesis
    assert "blanket_legacy_evidence" in synthesis

    proof = (TEMPLATES_DIR / "proof-decision.md").read_text(encoding="utf-8")
    assert "`lean_checked`" in proof
    assert "toolchain_verified: true" in proof
    assert "unverified_template" in proof
    assert "lake-manifest.json" in proof
