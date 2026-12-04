"""Minimal inspectable CPU experiment example using the vNext run integrity API.

Computes an exact finite-exhaustive transition table summary for a small
3-node Boolean network (8 states) and publishes an immutable v2 run.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
from pathlib import Path
from typing import Any

from ai_research_template.utils import (
    ProvenanceOptions,
    complete_run,
    prepare_output_dir,
    run_provenance,
    save_artifact,
    save_params,
    save_results,
    setup_logger,
    verify_run,
)


def compute_boolean_cycle_summary(n_nodes: int = 3) -> dict[str, Any]:
    """Exact finite-exhaustive evaluation of a cyclic shift-invert Boolean map.

    For state bits (x_0, ..., x_{n-1}):
      next_0 = 1 - x_{n-1}
      next_i = x_{i-1}  (i >= 1)
    Every state lies on a periodic orbit of length dividing 2*n.
    """
    if n_nodes < 1 or n_nodes > 12:
        raise ValueError("n_nodes must be between 1 and 12 for tiny CPU example")
    total_states = 1 << n_nodes
    rows: list[dict[str, int]] = []
    fixed_points = 0
    hamming_sum = 0

    for state in range(total_states):
        msb = (state >> (n_nodes - 1)) & 1
        next_state = ((state << 1) & (total_states - 1)) | (1 - msb)
        diff = (state ^ next_state).bit_count()
        hamming_sum += diff
        if next_state == state:
            fixed_points += 1
        rows.append(
            {
                "state": state,
                "next_state": next_state,
                "hamming_step": diff,
            }
        )

    return {
        "n_nodes": n_nodes,
        "total_states": total_states,
        "fixed_points": fixed_points,
        "mean_hamming_step": hamming_sum / total_states,
        "hamming_sum": hamming_sum,
        "unit": "states / bits",
        "denominator": total_states,
        "evidence_class": "finite_exhaustive",
        "rows": rows,
    }


def run_example(
    output_root: Path,
    *,
    n_nodes: int = 3,
    experiment_name: str = "cpu_boolean_example",
    repository: Path | None = None,
) -> Path:
    """Execute the tiny CPU example and return the verified run directory."""
    run_dir = prepare_output_dir(experiment_name, output_root=output_root)
    logger = setup_logger(run_dir, name=f"cpu_example_{run_dir.name}")
    provenance = run_provenance(
        repository=repository,
        options=ProvenanceOptions(
            seeds=[],
            backend={"name": "python-stdlib", "mode": "exact_finite_exhaustive"},
            layer="confirmation",
        ),
    )

    logger.info("Starting finite-exhaustive Boolean map calculation (n=%d)", n_nodes)
    summary = compute_boolean_cycle_summary(n_nodes=n_nodes)
    rows = summary.pop("rows")

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["state", "next_state", "hamming_step"])
    writer.writeheader()
    writer.writerows(rows)
    save_artifact(run_dir, "transitions.csv", buf.getvalue())

    save_params({"n_nodes": n_nodes, "experiment_name": experiment_name}, run_dir)
    save_results(summary, run_dir)
    logger.info("Finished calculation: total_states=%d", summary["total_states"])
    complete_run(run_dir, provenance)

    report = verify_run(run_dir)
    if not report.ok:
        raise RuntimeError(f"Self-verification failed: {report.errors}")
    return run_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run tiny inspectable CPU example.")
    parser.add_argument(
        "--output-root", type=Path, default=Path("outputs"), help="Output root dir"
    )
    parser.add_argument(
        "--n-nodes", type=int, default=3, help="Number of Boolean nodes"
    )
    args = parser.parse_args(argv)

    run_dir = run_example(args.output_root, n_nodes=args.n_nodes)
    report = verify_run(run_dir)
    print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
