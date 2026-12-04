"""Local CLI for kernel-isolated Sandbox execution, backend probe, and benchmarking."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_research_template.sandbox import (
    SANDBOX_PROFILES,
    SandboxInputMount,
    SandboxLimits,
    default_record_dir,
    measure_sandbox_overhead,
    probe_sandbox_backend,
    reclaim_sandbox_slots,
    run_sandbox,
)


def _parse_inputs(raw_inputs: list[str]) -> list[SandboxInputMount]:
    mounts: list[SandboxInputMount] = []
    for item in raw_inputs:
        name, sep, path_str = item.partition("=")
        if not sep or not name or not path_str:
            raise ValueError(f"Invalid --input mapping (expected name=path): {item!r}")
        mounts.append(SandboxInputMount(host_path=Path(path_str), mount_name=name))
    return mounts


def _build_limits(args: argparse.Namespace) -> SandboxLimits:
    base = SANDBOX_PROFILES[args.profile]
    return SandboxLimits(
        profile=args.profile,
        cpu_cores=args.cpu_cores if args.cpu_cores is not None else base.cpu_cores,
        memory_mib=args.memory_mib if args.memory_mib is not None else base.memory_mib,
        pids=args.pids if args.pids is not None else base.pids,
        timeout_sec=(
            args.timeout_sec if args.timeout_sec is not None else base.timeout_sec
        ),
        scratch_mib=(
            args.scratch_mib if args.scratch_mib is not None else base.scratch_mib
        ),
        scratch_inodes=(
            args.scratch_inodes
            if args.scratch_inodes is not None
            else base.scratch_inodes
        ),
    )


def _cmd_probe() -> int:
    status = probe_sandbox_backend(verify_live=True)
    print(json.dumps(status.to_dict(), indent=2, ensure_ascii=False))
    return 0 if status.available else 1


def _cmd_benchmark(args: argparse.Namespace) -> int:
    argv = list(args.command)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        argv = ["/usr/bin/true"]
    report = measure_sandbox_overhead(
        argv,
        record_dir=args.record_dir,
        cold_samples=args.cold_samples,
        warm_samples=args.warm_samples,
        target_median_overhead_ms=args.target_ms,
    )
    print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    return 0 if report.ok else 1


def _cmd_reclaim(args: argparse.Namespace) -> int:
    report = reclaim_sandbox_slots(
        admission_dir=args.admission_dir,
        sandbox_id=args.sandbox_id,
        dry_run=args.dry_run,
        stop_first=args.stop_first,
    )
    print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    return 0 if report.ok else 1


def _cmd_run(args: argparse.Namespace) -> int:
    argv = list(args.command)
    if argv and argv[0] == "--":
        argv = argv[1:]
    try:
        mounts = _parse_inputs(args.inputs)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    limits = _build_limits(args)
    record_enabled = not args.no_record
    effective_record_dir = (
        args.record_dir
        if args.record_dir is not None
        else (default_record_dir() if record_enabled else None)
    )
    result = run_sandbox(
        argv,
        limits=limits,
        inputs=mounts,
        record_enabled=record_enabled,
        record_dir=effective_record_dir,
        repo_dir=args.repo_dir,
    )
    if args.as_json:
        print(json.dumps(result.to_metadata_dict(), indent=2, ensure_ascii=False))
    else:
        if result.stdout:
            sys.stdout.write(result.stdout)
        if result.stderr:
            sys.stderr.write(result.stderr)
        if result.refusal_reason:
            print(f"REFUSED: {result.refusal_reason}", file=sys.stderr)
        if result.cleanup_error:
            print(f"CLEANUP_ERROR: {result.cleanup_error}", file=sys.stderr)
        if result.record_warning:
            print(f"WARN: {result.record_warning}", file=sys.stderr)

    if result.ok:
        return 0
    if result.status == "refused":
        return 126
    if result.timed_out:
        return 124
    return result.returncode if result.returncode else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run arbitrary local CLI commands inside a kernel-isolated Sandbox."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)
    sub.add_parser("probe", help="Probe and live-verify kernel isolation backend")

    bench = sub.add_parser(
        "benchmark", help="Measure end-to-end record on/off overhead (same conditions)"
    )
    bench.add_argument("--record-dir", type=Path, required=True)
    bench.add_argument("--cold-samples", type=int, default=1)
    bench.add_argument("--warm-samples", type=int, default=9)
    bench.add_argument("--target-ms", type=float, default=50.0)
    bench.add_argument("command", nargs=argparse.REMAINDER)

    rec_p = sub.add_parser(
        "reclaim",
        help="Explicitly inspect/reclaim retained admission slots after verified stop",
    )
    rec_p.add_argument("--admission-dir", type=Path, default=None)
    rec_p.add_argument("--sandbox-id", type=str, default=None)
    rec_p.add_argument("--dry-run", action="store_true")
    rec_p.add_argument("--stop-first", action="store_true")

    run_p = sub.add_parser("run", help="Run a command in Sandbox mode")
    run_p.add_argument(
        "--profile",
        choices=sorted(SANDBOX_PROFILES),
        default="quick",
    )
    run_p.add_argument("--cpu-cores", type=float, default=None)
    run_p.add_argument("--memory-mib", type=int, default=None)
    run_p.add_argument("--pids", type=int, default=None)
    run_p.add_argument("--timeout-sec", type=float, default=None)
    run_p.add_argument("--scratch-mib", type=int, default=None)
    run_p.add_argument("--scratch-inodes", type=int, default=None)
    run_p.add_argument(
        "--input",
        action="append",
        dest="inputs",
        default=[],
        help="Explicit nonsecret regular file read-only mount as name=/abs/path",
    )
    run_p.add_argument("--record-dir", type=Path, default=None)
    run_p.add_argument("--repo-dir", type=Path, default=None)
    run_p.add_argument("--no-record", action="store_true")
    run_p.add_argument("--json", action="store_true", dest="as_json")
    run_p.add_argument("command", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)
    if args.subcommand == "probe":
        return _cmd_probe()
    if args.subcommand == "benchmark":
        return _cmd_benchmark(args)
    if args.subcommand == "reclaim":
        return _cmd_reclaim(args)
    return _cmd_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
