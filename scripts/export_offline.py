"""Offline CLI for MathKB JSONL export, Hub validation, and static HTML views."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_research_template.integrations import (
    IntegrationContractError,
    export_confirmation_mathkb_jsonl,
    export_exploration_mathkb_jsonl,
    export_mathkb_jsonl,
    validate_hub_manifest,
)
from ai_research_template.static_view import render_offline_static_view


def _run_mathkb_export(args: argparse.Namespace) -> int:
    repo_roots: dict[str, Path] = {}
    for item in args.repo:
        name, sep, path_str = item.partition("=")
        if not sep or not name or not path_str:
            print(f"ERROR: invalid --repo mapping: {item!r}", file=sys.stderr)
            return 1
        repo_roots[name] = Path(path_str)
    allowlist = json.loads(args.allowlist.read_text(encoding="utf-8"))
    if args.command == "export-mathkb":
        exporter = export_mathkb_jsonl
    elif args.command == "export-confirmation-mathkb":
        exporter = export_confirmation_mathkb_jsonl
    else:
        exporter = export_exploration_mathkb_jsonl
    try:
        records = exporter(allowlist, args.out, repo_roots=repo_roots)
    except IntegrationContractError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Exported {len(records)} records to {args.out}")
    return 0


def _run_static_view(args: argparse.Namespace) -> int:
    conf_items = json.loads(args.confirmation.read_text(encoding="utf-8"))
    expl_items = (
        json.loads(args.exploration.read_text(encoding="utf-8"))
        if args.exploration is not None
        else []
    )
    try:
        render_offline_static_view(
            title=args.title,
            confirmation_records=conf_items,
            exploration_records=expl_items,
            output_path=args.out,
        )
    except IntegrationContractError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Rendered offline static view to {args.out}")
    return 0


def _run_validate_hub(args: argparse.Namespace) -> int:
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    report = validate_hub_manifest(manifest, mode=args.mode)
    if not report.ok:
        for err in report.errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    print(f"OK: {args.manifest}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline MathKB JSONL exporter and Hub manifest validator."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name, help_text in (
        ("export-mathkb", "Legacy-compatible MathKB Markdown exporter"),
        (
            "export-confirmation-mathkb",
            "Strict Confirmation exporter requiring independent verification receipt",
        ),
        (
            "export-exploration-mathkb",
            "Export approved Exploration Markdown into a separate JSONL channel",
        ),
    ):
        p = sub.add_parser(cmd_name, help=help_text)
        p.add_argument("--allowlist", type=Path, required=True, help="Allowlist JSON")
        p.add_argument("--out", type=Path, required=True, help="Output JSONL path")
        p.add_argument(
            "--repo",
            action="append",
            required=True,
            help="Repository mapping as name=/abs/path (repeatable)",
        )

    view = sub.add_parser(
        "render-static-view",
        help="Render offline read-only static HTML view after admission checks",
    )
    view.add_argument("--title", required=True, help="Page title")
    view.add_argument("--confirmation", type=Path, required=True)
    view.add_argument("--exploration", type=Path, default=None)
    view.add_argument("--out", type=Path, required=True, help="Output HTML path")

    hub = sub.add_parser("validate-hub", help="Validate Research Hub manifest JSON")
    hub.add_argument("--manifest", type=Path, required=True, help="Hub manifest JSON")
    hub.add_argument(
        "--mode",
        default="research",
        help="Validation mode: research (default) or fixture_demo",
    )

    args = parser.parse_args(argv)
    if args.command in {
        "export-mathkb",
        "export-confirmation-mathkb",
        "export-exploration-mathkb",
    }:
        return _run_mathkb_export(args)
    if args.command == "render-static-view":
        return _run_static_view(args)
    return _run_validate_hub(args)


if __name__ == "__main__":
    raise SystemExit(main())
