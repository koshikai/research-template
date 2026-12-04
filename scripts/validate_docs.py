"""Validate document/claim JSON contracts and check Japanese prose conventions."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_research_template.contracts import validate_document_contract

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

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
