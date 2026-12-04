"""CLI for promoting an immutable completed run into a fresh Confirmation plan draft."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_research_template.modes import ModeContractError, promote_run_to_plan
from ai_research_template.run_integrity import RunVerificationError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Create a fresh Confirmation plan draft referencing an immutable "
            "source run (no source mutation, no execution, no publishing)."
        )
    )
    parser.add_argument("--source-run", type=Path, required=True)
    parser.add_argument("--dest-dir", type=Path, required=True)
    parser.add_argument("--plan-id", required=True)
    parser.add_argument("--question", required=True)
    parser.add_argument("--population", required=True)
    parser.add_argument("--comparison", required=True)
    parser.add_argument("--decision-rule", required=True)
    parser.add_argument(
        "--metrics-json",
        required=True,
        help="JSON list of {name, unit, denominator} metric definitions",
    )
    parser.add_argument(
        "--target-mode",
        choices=("exploration", "confirmation"),
        default=None,
        help="Target run_mode (defaults to exploration for Sandbox, else confirmation)",
    )
    args = parser.parse_args(argv)

    try:
        metrics = json.loads(args.metrics_json)
        if not isinstance(metrics, list):
            raise ModeContractError("--metrics-json must decode to a JSON list")
        result = promote_run_to_plan(
            args.source_run,
            args.dest_dir,
            plan_id=args.plan_id,
            target_question=args.question,
            target_population=args.population,
            target_comparison=args.comparison,
            target_decision_rule=args.decision_rule,
            target_metrics=metrics,
            target_mode=args.target_mode,
        )
    except (ModeContractError, RunVerificationError, FileExistsError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Created promotion plan JSON: {result.plan_json_path}")
    print(f"Created promotion plan Markdown: {result.plan_markdown_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
