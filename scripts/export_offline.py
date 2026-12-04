"""Offline CLI for MathKB JSONL export and Research Hub manifest validation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_research_template.integrations import (
    IntegrationContractError,
    export_mathkb_jsonl,
    validate_hub_manifest,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline MathKB JSONL exporter and Hub manifest validator."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    exp = sub.add_parser("export-mathkb", help="Export allowlisted approved Markdown")
    exp.add_argument("--allowlist", type=Path, required=True, help="Allowlist JSON")
    exp.add_argument("--out", type=Path, required=True, help="Output JSONL path")
    exp.add_argument(
        "--repo",
        action="append",
        required=True,
        help="Repository mapping as name=/abs/path (repeatable)",
    )

    hub = sub.add_parser("validate-hub", help="Validate Research Hub manifest JSON")
    hub.add_argument("--manifest", type=Path, required=True, help="Hub manifest JSON")
    hub.add_argument(
        "--mode",
        default="research",
        help="Validation mode: research (default) or fixture_demo",
    )

    args = parser.parse_args(argv)
    if args.command == "export-mathkb":
        repo_roots: dict[str, Path] = {}
        for item in args.repo:
            name, sep, path_str = item.partition("=")
            if not sep or not name or not path_str:
                print(f"ERROR: invalid --repo mapping: {item!r}", file=sys.stderr)
                return 1
            repo_roots[name] = Path(path_str)
        allowlist = json.loads(args.allowlist.read_text(encoding="utf-8"))
        try:
            records = export_mathkb_jsonl(allowlist, args.out, repo_roots=repo_roots)
        except IntegrationContractError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(f"Exported {len(records)} approved research records to {args.out}")
        return 0

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    report = validate_hub_manifest(manifest, mode=args.mode)
    if not report.ok:
        for err in report.errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    print(f"OK: {args.manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
