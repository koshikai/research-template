"""CLI for composable project profile scaffolding."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_research_template.profiles import (
    VALID_PROFILES,
    ProfileScaffoldError,
    generate_project,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scaffold a new research project from composable profiles."
    )
    parser.add_argument("destination", type=Path, help="New target directory path")
    parser.add_argument("project_name", help="Project name (snake_case)")
    parser.add_argument(
        "--profile",
        action="append",
        required=True,
        choices=sorted(VALID_PROFILES),
        help="Profile to include (repeatable).",
    )
    args = parser.parse_args(argv)

    try:
        result = generate_project(args.destination, args.project_name, args.profile)
    except ProfileScaffoldError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "destination": str(result.destination),
                "project_name": result.project_name,
                "profiles": list(result.profiles),
                "file_count": len(result.files),
                "common_rules_sha256": result.common_rules_sha256,
                "python_lock": result.toolchain_report.get("python_lock"),
                "rust_lock": result.toolchain_report.get("rust_lock"),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
