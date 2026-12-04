"""Read-only CLI for verifying a completed, incomplete, or failed run directory."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_research_template.run_integrity import verify_run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify run manifest and declared artifacts (read-only)."
    )
    parser.add_argument("run_dir", type=Path, help="Path to outputs/<exp>/<run_id>")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    report = verify_run(args.run_dir)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        status = "OK" if report.ok else "NG"
        print(
            f"[{status}] run_state={report.run_state} "
            f"schema={report.schema_version} mode={report.compatibility_mode} "
            f"artifacts={report.checked_artifacts}"
        )
        for warning in report.warnings:
            print(f"WARN: {warning}")
        for error in report.errors:
            print(f"ERROR: {error}", file=sys.stderr)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
