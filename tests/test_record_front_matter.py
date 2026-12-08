"""Front matter of decision records and line cards (machine-readable state)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ai_research_template.contracts import (
    LineState,
    parse_front_matter,
    validate_record_front_matter,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"


def _decision(**fields: str) -> str:
    base = {
        "decision_state": "accepted",
        "date": "2026-12-09",
        "line": "docs/lines/demo.md",
    }
    base.update(fields)
    lines = [f"{k}: {v}" for k, v in base.items()]
    return "---\n" + "\n".join(lines) + "\n---\n# 判断\n"


def test_parse_front_matter_scalars_and_lists() -> None:
    meta, errors = parse_front_matter(
        '---\nsupersedes: ["docs/decisions/0001-a.md#3. 方針", other/docs/x.md]\n'
        "superseded_by:\nline: 'docs/lines/a.md'\n---\n# T\n"
    )
    assert errors == []
    assert meta == {
        "supersedes": ["docs/decisions/0001-a.md#3. 方針", "other/docs/x.md"],
        "superseded_by": "",
        "line": "docs/lines/a.md",
    }
    assert parse_front_matter("# no front matter\n") == (None, [])


def test_decision_front_matter_rules() -> None:
    assert validate_record_front_matter(_decision(), "decision").ok
    bad = validate_record_front_matter(_decision(decision_state="adopted"), "decision")
    assert not bad.ok and "Invalid decision_state" in bad.errors[0]
    stale = validate_record_front_matter(
        _decision(decision_state="superseded"), "decision"
    )
    assert stale.errors == ["decision_state 'superseded' requires superseded_by"]
    replaced = _decision(
        decision_state="superseded", superseded_by="docs/decisions/0002-b.md"
    )
    assert validate_record_front_matter(replaced, "decision").ok
    not_list = validate_record_front_matter(
        _decision(supersedes="docs/decisions/0001-a.md"), "decision"
    )
    assert any("must be a list" in e for e in not_list.errors)
    missing = validate_record_front_matter("# 判断\n", "decision")
    assert missing.errors == ["missing front matter block (---)"]


def test_line_front_matter_rules() -> None:
    assert {s.value for s in LineState} == {"active", "closed"}
    card = "---\nline_state: closed\nupdated: 2026-12-09\n---\n# ライン\n"
    res = validate_record_front_matter(card, "line")
    assert res.ok and res.warnings == [
        "line_state 'closed' should name the closing record in closed_by"
    ]
    paused = card.replace("closed", "paused")
    assert not validate_record_front_matter(paused, "line").ok


@pytest.mark.parametrize(
    ("filename", "record_type"),
    [("decision.md", "decision"), ("research-line.md", "line")],
)
def test_templates_declare_front_matter_keys(filename: str, record_type: str) -> None:
    body = (REPO_ROOT / "docs" / "templates" / filename).read_text(encoding="utf-8")
    meta, errors = parse_front_matter(body)
    assert errors == [] and meta is not None
    res = validate_record_front_matter(body, record_type)
    # Only the date placeholder fails until the template is copied and filled in.
    date_key = "date" if record_type == "decision" else "updated"
    assert res.errors == [f"front matter {date_key!r} must be YYYY-MM-DD"]
    assert not any("unknown front matter key" in w for w in res.warnings)


def test_validate_docs_records(tmp_path: Path) -> None:
    (tmp_path / "docs" / "decisions").mkdir(parents=True)
    (tmp_path / "docs" / "lines").mkdir(parents=True)
    (tmp_path / "docs" / "lines" / "demo.md").write_text(
        "---\nline_state: active\nupdated: 2026-12-09\n---\n# ライン\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "decisions" / "0001-a.md").write_text(
        _decision(
            decision_state="superseded", superseded_by="docs/decisions/0002-b.md"
        ),
        encoding="utf-8",
    )
    (tmp_path / "docs" / "decisions" / "0002-b.md").write_text(
        _decision(supersedes='["docs/decisions/0001-a.md#2. 方針", other/docs/x.md]'),
        encoding="utf-8",
    )
    cmd = [
        sys.executable,
        str(SCRIPTS / "validate_docs.py"),
        "--records",
        str(tmp_path),
    ]
    ok = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stderr
    (tmp_path / "docs" / "decisions" / "0002-b.md").unlink()
    broken = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert broken.returncode == 1
    assert "referenced record not found: docs/decisions/0002-b.md" in broken.stderr
