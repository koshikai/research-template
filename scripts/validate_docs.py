"""Validate document/claim JSON contracts and check Japanese prose conventions."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_research_template.contracts import (
    parse_front_matter,
    validate_document_contract,
    validate_record_front_matter,
)

DISCOURAGED_WORDS: dict[str, str] = {
    "チェックリスト": "一覧",
    "コア": "本体",
    "ゲート": "判定条件",
}


def check_japanese_prose(markdown_path: Path) -> list[str]:
    """Flag discouraged loanwords in prose outside fenced code blocks."""
    warnings: list[str] = []
    in_code = False
    for lineno, line in enumerate(
        markdown_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        for word, preferred in DISCOURAGED_WORDS.items():
            if word in line:
                warnings.append(
                    f"{markdown_path}:{lineno}: '{word}' は '{preferred}' の使用を推奨"
                )
    return warnings


RECORD_DIRS = {"docs/decisions": "decision", "docs/lines": "line"}


def check_records(root: Path) -> tuple[list[str], list[str]]:
    """Validate front matter of decision records and line cards under ``root``.

    Local paths in ``supersedes`` / ``superseded_by`` / ``line`` / ``closed_by``
    must exist; ``<repo>/...`` paths (another repository) are not checked.
    """
    errors: list[str] = []
    warnings: list[str] = []
    for rel_dir, record_type in RECORD_DIRS.items():
        for md in sorted((root / rel_dir).glob("*.md")):
            if md.name == "README.md":
                continue
            body = md.read_text(encoding="utf-8")
            res = validate_record_front_matter(body, record_type)
            errors.extend(f"{md}: {e}" for e in res.errors)
            warnings.extend(f"{md}: {w}" for w in res.warnings)
            if not res.ok:
                continue
            meta, _ = parse_front_matter(body)
            assert meta is not None
            refs: list[str] = []
            for key in ("supersedes", "superseded_by", "line", "closed_by"):
                value = meta.get(key)
                refs.extend(
                    value if isinstance(value, list) else [value] if value else []
                )
            for ref in refs:
                path = ref.split("#", 1)[0]
                if path.startswith("docs/") and not (root / path).is_file():
                    errors.append(f"{md}: referenced record not found: {path}")
    return errors, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Validate document contracts and run lightweight Japanese prose check."
        )
    )
    parser.add_argument("--contract", type=Path, help="Path to contract JSON file")
    parser.add_argument("--markdown", type=Path, help="Optional Markdown file")
    parser.add_argument(
        "--prose-dir",
        type=Path,
        help="Check Markdown files under directory for preferred Japanese terms",
    )
    parser.add_argument(
        "--records",
        type=Path,
        help=(
            "Repository root: check front matter of docs/decisions/*.md and "
            "docs/lines/*.md"
        ),
    )
    args = parser.parse_args(argv)

    exit_code = 0
    if args.contract is not None:
        payload = json.loads(args.contract.read_text(encoding="utf-8"))
        md_body = (
            args.markdown.read_text(encoding="utf-8")
            if args.markdown is not None
            else None
        )
        res = validate_document_contract(payload, md_body)
        if not res.ok:
            exit_code = 1
            for err in res.errors:
                print(f"ERROR: {err}", file=sys.stderr)
        for warn in res.warnings:
            print(f"WARN: {warn}")
        if res.ok:
            print(f"OK: {args.contract}")

    if args.prose_dir is not None:
        all_warnings: list[str] = []
        for md in sorted(args.prose_dir.rglob("*.md")):
            all_warnings.extend(check_japanese_prose(md))
        for warn in all_warnings:
            print(f"PROSE: {warn}")
        if not all_warnings:
            print(f"PROSE OK: {args.prose_dir}")

    if args.records is not None:
        rec_errors, rec_warnings = check_records(args.records)
        for err in rec_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        for warn in rec_warnings:
            print(f"WARN: {warn}")
        if rec_errors:
            exit_code = 1
        else:
            print(f"RECORDS OK: {args.records}")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
