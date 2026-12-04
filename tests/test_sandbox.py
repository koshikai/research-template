"""Kernel-backed and fail-closed refusal tests for Sandbox isolation & overhead.

Refusal contract tests run unconditionally (never requiring live kernel isolation).
Kernel-enforced isolation, network, descendant cleanup (verified via named systemd
unit state, never broad /proc scanning), budget exhaustion, bounded supervisor drain,
and end-to-end timing tests run against the real ``systemd-run --user`` + ``bwrap``
backend when available.
"""

from __future__ import annotations

import errno
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import ai_research_template.sandbox as sbx_mod
from ai_research_template.sandbox import (
    ALLOWED_RW_MOUNTPOINTS,
    EXCLUDED_DEVICE_PATHS,
    MAX_OUTPUT_CAPTURE_BYTES,
    SandboxAdmissionLedger,
    SandboxAggregateCeilings,
    SandboxBackendConfig,
    SandboxInputMount,
    SandboxLimits,
    SandboxRefusalError,
    StopEvidence,
    _classify_execution_outcome,
    _ExecutionOutcome,
    _write_best_effort_record,
    default_record_dir,
    inspect_unit_state,
    is_unit_confirmed_inactive,
    measure_sandbox_overhead,
    probe_sandbox_backend,
    reclaim_sandbox_slots,
    redact_command,
    run_sandbox,
    validate_sandbox_limits,
)

BACKEND_STATUS = probe_sandbox_backend(verify_live=True)
requires_kernel_sandbox = pytest.mark.skipif(
    not BACKEND_STATUS.available,
    reason=f"Kernel sandbox backend unavailable: {BACKEND_STATUS.reasons}",
)


def _fast_limits(**overrides: object) -> SandboxLimits:
    base: dict[str, object] = {
        "profile": "quick",
        "cpu_cores": 1.0,
        "memory_mib": 128,
        "pids": 32,
        "timeout_sec": 10.0,
        "scratch_mib": 16,
        "scratch_inodes": 256,
    }
    base.update(overrides)
    return SandboxLimits(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Fail-closed refusal tests (unconditional; verify payload NEVER executes)
# ---------------------------------------------------------------------------


def test_refusal_when_backend_or_limits_or_inputs_or_admission_fail(
    tmp_path: Path,
) -> None:
    sentinel = tmp_path / "must_never_exist.txt"
    payload = [
        "/usr/bin/python3",
        "-c",
        f"open({str(sentinel)!r}, 'w').write('RAN')",
    ]

    # 1. Unavailable backend -> refused BEFORE exec (no naked subprocess fallback)
    res_unavail = run_sandbox(
        payload,
        limits=_fast_limits(),
        admission_dir=tmp_path / "adm",
        backend_config=SandboxBackendConfig(
            force_unavailable_reason="simulated missing cgroup v2"
        ),
    )
    assert res_unavail.status == "refused"
    assert not res_unavail.ok
    assert not res_unavail.command_executed
    assert not sentinel.exists()

    # 2. Missing binaries -> refused with raise_on_refusal=True
    with pytest.raises(SandboxRefusalError):
        run_sandbox(
            payload,
            limits=_fast_limits(),
            admission_dir=tmp_path / "adm",
            backend_config=SandboxBackendConfig(
                bwrap_path="/nonexistent/bwrap",
                systemd_run_path="/nonexistent/systemd-run",
                systemctl_path="/nonexistent/systemctl",
            ),
            raise_on_refusal=True,
        )
    assert not sentinel.exists()

    # 3. Excessive resource limits -> refused BEFORE exec
    res_limits = run_sandbox(
        payload,
        limits=SandboxLimits(cpu_cores=99.0, memory_mib=999999),
        admission_dir=tmp_path / "adm",
    )
    assert res_limits.status == "refused"
    assert not res_limits.command_executed
    assert not sentinel.exists()

    # 4. Sensitive file AND directory mounts refused (regular non-symlink files only)
    env_file = tmp_path / ".env"
    env_file.write_text("DUMMY=1\n", encoding="utf-8")
    some_dir = tmp_path / "subdir"
    some_dir.mkdir()
    for bad_host, mname in ((env_file, "envfile"), (some_dir, "dirmount")):
        res_bad = run_sandbox(
            payload,
            limits=_fast_limits(),
            inputs=[SandboxInputMount(host_path=bad_host, mount_name=mname)],
            admission_dir=tmp_path / "adm",
        )
        assert res_bad.status == "refused"
        assert not res_bad.command_executed
        assert not sentinel.exists()

    # 5. Aggregate concurrency ceiling exhausted -> refused BEFORE exec
    adm_dir = tmp_path / "adm_full"
    ceilings = SandboxAggregateCeilings(
        max_concurrent_runs=1,
        max_cpu_cores=2.0,
        max_memory_mib=512,
        max_scratch_mib=64,
    )
    ledger = SandboxAdmissionLedger(adm_dir, ceilings=ceilings)
    admitted, err = ledger.acquire("held-slot-1", _fast_limits())
    assert admitted and err is None
    try:
        res_full = run_sandbox(
            payload,
            limits=_fast_limits(),
            admission_dir=adm_dir,
            aggregate_ceilings=ceilings,
        )
        assert res_full.status == "refused"
        assert not res_full.command_executed
        # Without a reachable backend, the backend refusal comes first; the
        # command is still refused before exec, which the asserts above cover.
        if BACKEND_STATUS.available:
            assert "Aggregate" in (res_full.refusal_reason or "")
        assert not sentinel.exists()
    finally:
        ok_abort, abort_err = ledger.abort_pre_launch("held-slot-1")
        assert ok_abort and abort_err is None


def test_overhead_measurement_reports_refusal_when_backend_unavailable(
    tmp_path: Path,
) -> None:
    report = measure_sandbox_overhead(
        ["/usr/bin/true"],
        record_dir=tmp_path / "rec",
        admission_dir=tmp_path / "adm",
        backend_config=SandboxBackendConfig(
            force_unavailable_reason="no sandbox backend"
        ),
    )
    assert not report.ok
    assert report.refused
    assert report.refusal_reason == "no sandbox backend"
    assert report.median_overhead_ms is None


def test_command_redaction_is_deny_by_default() -> None:
    redacted = redact_command(
        ["/usr/bin/python3", "-c", "print('TOP_SECRET_42')", "--token=abc123"]
    )
    assert redacted["executable_basename"] == "python3"
    assert redacted["argc"] == 4
    serialized = json.dumps(redacted)
    assert "TOP_SECRET_42" not in serialized
    assert "abc123" not in serialized
    assert "--token" not in serialized


# ---------------------------------------------------------------------------
# Real kernel-backed Sandbox tests (bwrap + systemd-run --user cgroup v2)
# ---------------------------------------------------------------------------


@requires_kernel_sandbox
def test_planless_launch_tmp_input_env_no_expand_and_allowlisted_rootfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dirty git repo: sandbox runs without plan/review/test and does NOT auto-mount it
    repo = tmp_path / "dirty_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "README.md").write_text("# dirty\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    (repo / "uncommitted.txt").write_text("dirty state\n", encoding="utf-8")

    # 1. Regression: systemd-run --expand-environment=no keeps literal $HOME intact
    res_lit = run_sandbox(
        ["/usr/bin/echo", "$HOME", "${USER}"],
        limits=_fast_limits(),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert res_lit.ok, res_lit.stderr
    assert res_lit.stdout == "$HOME ${USER}\n"

    # 2. Regression: regular input under host /tmp binds cleanly (scratch at /dev/shm)
    protected_unmounted = tmp_path / "protected_host_file.txt"
    protected_unmounted.write_text("DO_NOT_TOUCH", encoding="utf-8")
    with tempfile.NamedTemporaryFile(
        mode="w", dir="/tmp", prefix="sbx_ro_input_", suffix=".txt", delete=False
    ) as tf:
        tf.write("TMP_INPUT_OK\n")
        tmp_ro_input = Path(tf.name)

    monkeypatch.setenv("SYNTHETIC_HOST_SECRET", "SHOULD_NOT_LEAK_ENV")
    extra_r, extra_w = os.pipe()
    os.write(extra_w, b"HOST_FD_DATA")
    os.close(extra_w)

    probe_script = (
        "import os, pathlib, json\n"
        f"unmounted_exists = pathlib.Path({str(protected_unmounted)!r}).exists()\n"
        f"repo_exists = pathlib.Path({str(repo)!r}).exists()\n"
        "ro_content = pathlib.Path('/inputs/sample').read_text().strip()\n"
        "ro_write_blocked = False\n"
        "try:\n"
        "    pathlib.Path('/inputs/sample').write_text('hack')\n"
        "except OSError:\n"
        "    ro_write_blocked = True\n"
        "root_ro_blocked = False\n"
        "try:\n"
        "    pathlib.Path('/root_write_test').write_text('hack')\n"
        "except OSError:\n"
        "    root_ro_blocked = True\n"
        "pathlib.Path('/work/scratch.txt').write_text('ok')\n"
        "fd_blocked = False\n"
        "try:\n"
        f"    os.read({extra_r}, 16)\n"
        "except OSError:\n"
        "    fd_blocked = True\n"
        "out = {\n"
        "  'secret_present': 'SYNTHETIC_HOST_SECRET' in os.environ,\n"
        "  'dbus_present': 'DBUS_SESSION_BUS_ADDRESS' in os.environ,\n"
        "  'wsl_present': 'WSL_INTEROP' in os.environ,\n"
        "  'home_mounted': pathlib.Path('/home').exists(),\n"
        "  'mnt_mounted': pathlib.Path('/mnt').exists(),\n"
        "  'run_mounted': pathlib.Path('/run').exists(),\n"
        "  'usr_local_mounted': pathlib.Path('/usr/local').exists(),\n"
        "  'root_ro_blocked': root_ro_blocked,\n"
        "  'unmounted_exists': unmounted_exists,\n"
        "  'repo_exists': repo_exists,\n"
        "  'ro_content': ro_content,\n"
        "  'ro_write_blocked': ro_write_blocked,\n"
        "  'fd_blocked': fd_blocked,\n"
        "}\n"
        "print(json.dumps(out))\n"
    )
    try:
        res = run_sandbox(
            ["/usr/bin/python3", "-c", probe_script],
            limits=_fast_limits(),
            inputs=[SandboxInputMount(host_path=tmp_ro_input, mount_name="sample")],
            record_enabled=True,
            record_dir=tmp_path / "records",
            repo_dir=repo,
            admission_dir=tmp_path / "adm",
        )
    finally:
        os.close(extra_r)
        tmp_ro_input.unlink(missing_ok=True)

    assert res.ok, f"stderr={res.stderr} refusal={res.refusal_reason}"
    assert res.command_executed
    assert res.git_state["status"] == "present"
    assert res.git_state["git_dirty"] is True
    data = json.loads(res.stdout)
    assert data["secret_present"] is False
    assert data["dbus_present"] is False
    assert data["wsl_present"] is False
    assert data["home_mounted"] is False
    assert data["mnt_mounted"] is False
    assert data["run_mounted"] is False
    assert data["usr_local_mounted"] is False
    assert data["root_ro_blocked"] is True
    assert data["unmounted_exists"] is False
    assert data["repo_exists"] is False
    assert data["ro_content"] == "TMP_INPUT_OK"
    assert data["ro_write_blocked"] is True
    assert data["fd_blocked"] is True
    assert protected_unmounted.read_text(encoding="utf-8") == "DO_NOT_TOUCH"


@requires_kernel_sandbox
def test_network_isolation_loopback_control_routes_and_vsock_filter(
    tmp_path: Path,
) -> None:
    # Controlled synthetic local TCP server on host 127.0.0.1:<ephemeral>
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    port = server.getsockname()[1]
    stop_event = threading.Event()

    def _serve() -> None:
        server.settimeout(0.2)
        while not stop_event.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.sendall(b"LOCAL_PONG")

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    try:
        # 1. Positive control from host succeeds
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as cli:
            assert cli.recv(32) == b"LOCAL_PONG"

        # 2. Sandbox cannot reach host loopback, has only lo interface, has 0 routes,
        #    and AF_VSOCK (40) socket creation is blocked with EAFNOSUPPORT
        net_script = (
            "import json, pathlib, socket\n"
            "res = {}\n"
            "try:\n"
            f"    s = socket.create_connection(('127.0.0.1', {port}), timeout=1.0)\n"
            "    s.close()\n"
            "    res['host_loopback'] = 'REACHED'\n"
            "except OSError as e:\n"
            "    res['host_loopback'] = e.errno\n"
            "ifaces = [\n"
            "    ln.split(':', 1)[0].strip()\n"
            "    for ln in pathlib.Path('/proc/net/dev').read_text().splitlines()[2:]\n"
            "    if ':' in ln\n"
            "]\n"
            "route_raw = pathlib.Path('/proc/net/route').read_text().splitlines()[1:]\n"
            "routes = [ln.strip() for ln in route_raw if ln.strip()]\n"
            "res['ifaces'] = ifaces\n"
            "res['route_count'] = len(routes)\n"
            "try:\n"
            "    s3 = socket.socket(40, socket.SOCK_STREAM)\n"
            "    s3.close()\n"
            "    res['af_vsock'] = 'OPEN'\n"
            "except OSError as e:\n"
            "    res['af_vsock'] = e.errno\n"
            "print(json.dumps(res))\n"
        )
        res = run_sandbox(
            ["/usr/bin/python3", "-c", net_script],
            limits=_fast_limits(),
            record_enabled=False,
            admission_dir=tmp_path / "adm",
        )
    finally:
        stop_event.set()
        server.close()
        thread.join(timeout=2.0)

    assert res.ok, res.stderr
    parsed = json.loads(res.stdout)
    assert parsed["host_loopback"] == errno.ECONNREFUSED
    assert parsed["ifaces"] == ["lo"]
    assert parsed["route_count"] == 0
    assert parsed["af_vsock"] == errno.EAFNOSUPPORT


@requires_kernel_sandbox
def test_descendant_cleanup_verified_via_named_unit_and_bounded_output_drain(
    tmp_path: Path,
) -> None:
    assert BACKEND_STATUS.systemctl_path is not None

    # 1. Timeout kills both leader and background descendant; verify named unit empty
    res_to = run_sandbox(
        [
            "/usr/bin/sh",
            "-c",
            "/usr/bin/python3 -c 'import time; time.sleep(30)' & wait",
        ],
        limits=_fast_limits(timeout_sec=1.5),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert not res_to.ok
    assert res_to.timed_out
    assert res_to.command_executed
    assert res_to.status == "timed_out"
    assert res_to.cleanup_status == "confirmed_inactive"
    assert res_to.cleanup_error is None
    assert res_to.unit_name is not None
    state_to = inspect_unit_state(BACKEND_STATUS.systemctl_path, res_to.unit_name)
    assert state_to.get("ActiveState") in {"inactive", "failed"}
    inactive_to, _ = is_unit_confirmed_inactive(
        BACKEND_STATUS.systemctl_path, res_to.unit_name
    )
    assert inactive_to is True

    # 2. Normal leader exit kills lingering background descendant; verify unit empty
    res_exit = run_sandbox(
        [
            "/usr/bin/sh",
            "-c",
            "/usr/bin/python3 -c 'import time; time.sleep(30)' & exit 0",
        ],
        limits=_fast_limits(timeout_sec=5.0),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert res_exit.ok
    assert res_exit.command_executed
    assert res_exit.cleanup_status == "confirmed_inactive"
    assert res_exit.unit_name is not None
    state_exit = inspect_unit_state(BACKEND_STATUS.systemctl_path, res_exit.unit_name)
    assert state_exit.get("ActiveState") in {"inactive", "failed"}

    # 3. Bounded concurrent stdout drain caps host capture at MAX_OUTPUT_CAPTURE_BYTES
    res_big = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "import sys; sys.stdout.buffer.write(b'A' * (512 * 1024))",
        ],
        limits=_fast_limits(),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert res_big.ok
    assert res_big.stdout_truncated is True
    assert len(res_big.stdout.encode("utf-8")) == MAX_OUTPUT_CAPTURE_BYTES


@requires_kernel_sandbox
def test_kernel_enforced_budget_exhaustion_bytes_inodes_pids_and_ram(
    tmp_path: Path,
) -> None:
    # 1. Scratch bytes limit (1 MiB tmpfs) rejects 2 MiB write with ENOSPC
    res_bytes = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "open('/work/big.bin', 'wb').write(b'x' * (2 * 1024 * 1024))",
        ],
        limits=_fast_limits(scratch_mib=1, scratch_inodes=128),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert not res_bytes.ok
    assert "No space left on device" in res_bytes.stderr

    # 2. Scratch inodes limit (32 inodes) rejects creating 64 files with ENOSPC
    res_inodes = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "for i in range(64): open(f'/work/f{i}', 'w').close()",
        ],
        limits=_fast_limits(scratch_mib=4, scratch_inodes=32),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert not res_inodes.ok
    assert "No space left on device" in res_inodes.stderr

    # 3. TasksMax (pids=8) rejects spawning 24 children
    pid_script = (
        "import subprocess\n"
        "procs = [subprocess.Popen(['/usr/bin/sleep', '5']) for _ in range(24)]\n"
        "for p in procs: p.wait()\n"
    )
    res_pids = run_sandbox(
        ["/usr/bin/python3", "-c", pid_script],
        limits=_fast_limits(pids=8, timeout_sec=6.0),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert not res_pids.ok

    # 4. MemoryMax=32 MiB (MemorySwapMax=0) kills 96 MiB allocation
    res_ram = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "buf = bytearray(96 * 1024 * 1024); buf[:] = b'A' * len(buf)",
        ],
        limits=_fast_limits(memory_mib=32, timeout_sec=10.0),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert not res_ram.ok
    assert res_ram.status in {"unknown", "failed"}
    if res_ram.returncode in {137, -9}:
        assert res_ram.status == "unknown"
        assert res_ram.refusal_reason == "sandbox_sigkill_cause_unknown"


@requires_kernel_sandbox
def test_record_redaction_storage_failure_isolation_and_end_to_end_overhead(
    tmp_path: Path,
) -> None:
    rec_dir = tmp_path / "sandbox_records"
    res = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "print('SYNTHETIC_STDOUT_SECRET_888')",
            "--api-key=SYNTHETIC_ARG_SECRET_999",
        ],
        limits=_fast_limits(),
        record_enabled=True,
        record_dir=rec_dir,
        admission_dir=tmp_path / "adm",
    )
    assert res.ok
    assert res.record_written
    assert res.results_path is not None
    record_file = rec_dir / res.results_path
    raw_record = record_file.read_text(encoding="utf-8")
    assert "SYNTHETIC_ARG_SECRET_999" not in raw_record
    assert "SYNTHETIC_STDOUT_SECRET_888" not in raw_record
    parsed_rec = json.loads(raw_record)
    assert parsed_rec["run_mode"] == "sandbox"
    assert parsed_rec["command"]["executable_basename"] == "python3"
    assert parsed_rec["command"]["argc"] == 4

    # Record storage failure warns but does NOT turn execution success into failure
    blocking_file = tmp_path / "not_a_directory"
    blocking_file.write_text("file blocking mkdir", encoding="utf-8")
    res_rec_fail = run_sandbox(
        ["/usr/bin/true"],
        limits=_fast_limits(),
        record_enabled=True,
        record_dir=blocking_file / "subdir",
        admission_dir=tmp_path / "adm",
    )
    assert res_rec_fail.ok
    assert res_rec_fail.status == "completed"
    assert not res_rec_fail.record_written
    assert res_rec_fail.record_warning is not None

    # Same-conditions outer end-to-end timing (includes full record write cost)
    overhead = measure_sandbox_overhead(
        ["/usr/bin/true"],
        record_dir=tmp_path / "bench_records",
        admission_dir=tmp_path / "adm",
        cold_samples=1,
        warm_samples=5,
        target_median_overhead_ms=50.0,
    )
    assert overhead.ok
    assert not overhead.refused
    assert overhead.measurement_scope == "outer_wall_clock_including_full_record_write"
    assert len(overhead.cold_record_off_ms) == 1
    assert len(overhead.cold_record_on_ms) == 1
    assert overhead.warm_samples_per_mode == 5
    assert overhead.warm_record_off_median_ms is not None
    assert overhead.warm_record_on_median_ms is not None
    assert overhead.median_overhead_ms is not None


# ---------------------------------------------------------------------------
# Regression & fault-injection tests (disk containment, ledger, start marker)
# ---------------------------------------------------------------------------


def test_admission_ledger_malformed_lock_stale_pid_and_unconfirmed_cleanup(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ceilings = SandboxAggregateCeilings(
        max_concurrent_runs=1,
        max_cpu_cores=2.0,
        max_memory_mib=512,
        max_scratch_mib=64,
    )

    # 0. Non-finite limits (NaN / inf) are rejected
    assert validate_sandbox_limits(SandboxLimits(cpu_cores=float("nan")))
    assert validate_sandbox_limits(SandboxLimits(timeout_sec=float("inf")))

    # 1. Malformed JSON / non-object / malformed or non-finite entry refuse fail-closed
    for bad_idx, bad_payload in enumerate(
        (
            "{not valid json",
            "[]",
            json.dumps({"s1": {"supervisor_pid": "bad", "cpu_cores": 1}}),
            '{"s1": {"supervisor_pid": 1, "cpu_cores": NaN, '
            '"memory_mib": 16, "scratch_mib": 1}}',
        )
    ):
        adm = tmp_path / f"adm_bad_{bad_idx}"
        adm.mkdir()
        (adm / "active_runs.json").write_text(bad_payload, encoding="utf-8")
        ledger = SandboxAdmissionLedger(adm, ceilings=ceilings)
        admitted, err = ledger.acquire("run-1", _fast_limits(), unit_name="u1.service")
        assert not admitted
        assert err is not None and "fail-closed" in err

    # 1b. Missing state file AFTER initialization refuses fail-closed (never empty!)
    adm_lost = tmp_path / "adm_lost"
    ledger_lost = SandboxAdmissionLedger(adm_lost, ceilings=ceilings)
    ok_init, err_init = ledger_lost.acquire(
        "s-init", _fast_limits(), unit_name="ai-research-s-init.service"
    )
    assert ok_init and err_init is None
    (adm_lost / "active_runs.json").unlink()
    ok_after_loss, err_after_loss = ledger_lost.acquire(
        "s-next", _fast_limits(), unit_name="ai-research-s-next.service"
    )
    assert not ok_after_loss
    assert (
        err_after_loss is not None and "missing after initialization" in err_after_loss
    )

    # 2. Symlink lock file refuses fail-closed without unhandled OSError
    adm_sym = tmp_path / "adm_sym"
    adm_sym.mkdir()
    target_f = tmp_path / "sym_target"
    target_f.write_text("x", encoding="utf-8")
    os.symlink(target_f, adm_sym / ".sandbox-admission.lock")
    ledger_sym = SandboxAdmissionLedger(adm_sym, ceilings=ceilings)
    admitted_sym, err_sym = ledger_sym.acquire(
        "run-sym", _fast_limits(), unit_name="ai-research-run-sym.service"
    )
    assert not admitted_sym
    assert err_sym is not None and "fail-closed" in err_sym

    # 3. No auto-pruning in acquire(); explicit reclaim enforces boot/launch/stop proof
    adm_reclaim = tmp_path / "adm_reclaim"
    adm_reclaim.mkdir()
    cur_boot = sbx_mod._current_boot_id() or "boot-current-00000000"
    (adm_reclaim / ".ledger-initialized").write_text(
        "initialized=1\n", encoding="utf-8"
    )
    (adm_reclaim / "active_runs.json").write_text(
        json.dumps(
            {
                "same-boot-unlaunched": {
                    "supervisor_pid": 99999998,
                    "boot_id": cur_boot,
                    "unit_name": "ai-research-same-boot-unlaunched.service",
                    "launch_state": "reserved_pre_launch",
                    "cleanup_status": "active",
                    "cpu_cores": 1.0,
                    "memory_mib": 128,
                    "scratch_mib": 16,
                }
            }
        ),
        encoding="utf-8",
    )
    # acquire() NEVER auto-prunes even if unit appears inactive
    ledger_no_auto = SandboxAdmissionLedger(
        adm_reclaim,
        ceilings=ceilings,
        unit_inactive_checker=lambda _sc, _u: (True, None),
    )
    admitted_na, err_na = ledger_no_auto.acquire(
        "run-blocked", _fast_limits(), unit_name="ai-research-run-blocked.service"
    )
    assert not admitted_na
    assert err_na is not None and "reclaim" in err_na

    # Explicit reclaim on same boot with unconfirmed launch_state HOLDS slot
    rep_hold = reclaim_sandbox_slots(
        admission_dir=adm_reclaim,
        current_boot_id=cur_boot,
        unit_inactive_checker=lambda _sc, _u: (True, None),
    )
    assert rep_hold.ok and rep_hold.reclaimed_count == 0 and rep_hold.kept_count == 1
    assert rep_hold.entries[0].action == "kept_unconfirmed_launch_same_boot"

    # Synthetic different boot_id (no host reboot!) allows dry-run then explicit reclaim
    other_boot = "11111111-2222-3333-4444-555555555555"
    rep_dry = reclaim_sandbox_slots(
        admission_dir=adm_reclaim,
        dry_run=True,
        current_boot_id=other_boot,
        unit_inactive_checker=lambda _sc, _u: (True, None),
    )
    assert rep_dry.ok and rep_dry.reclaimed_count == 0 and rep_dry.kept_count == 1
    assert rep_dry.entries[0].action == "reclaimable_different_boot"

    rep_boot = reclaim_sandbox_slots(
        admission_dir=adm_reclaim,
        dry_run=False,
        current_boot_id=other_boot,
        unit_inactive_checker=lambda _sc, _u: (True, None),
    )
    assert rep_boot.ok and rep_boot.reclaimed_count == 1 and rep_boot.kept_count == 0
    assert rep_boot.entries[0].action == "reclaimed_different_boot"

    # Same-boot submitting slot: bare LoadState=not-found without ack is NOT proof;
    # previously acknowledged slot with saved trusted cgroup IS reclaimable even if
    # systemd GC unloaded its unit (once the exact cgroup is absent/empty).
    fake_cg_root = tmp_path / "fake_cgroup_root"
    fake_cg_root.mkdir()
    unit_sub = "ai-research-same-boot-submitting.service"
    unit_ack = "ai-research-same-boot-ack.service"
    cg_ack = f"/user.slice/user-1000.slice/app.slice/{unit_ack}"

    (adm_reclaim / "active_runs.json").write_text(
        json.dumps(
            {
                "same-boot-submitting": {
                    "supervisor_pid": 99999997,
                    "boot_id": cur_boot,
                    "unit_name": unit_sub,
                    "launch_state": "submitting",
                    "manager_acknowledged": False,
                    "cgroup_path": None,
                    "cleanup_status": "unconfirmed_stop",
                    "cpu_cores": 1.0,
                    "memory_mib": 128,
                    "scratch_mib": 16,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sbx_mod,
        "inspect_unit_state",
        lambda *_a, **_kw: {
            "LoadState": "not-found",
            "ActiveState": "inactive",
            "SubState": "dead",
            "TasksCurrent": "[not set]",
            "ControlGroup": "",
        },
    )
    rep_bare = reclaim_sandbox_slots(
        admission_dir=adm_reclaim,
        systemctl_path="/usr/bin/systemctl",
        current_boot_id=cur_boot,
        cgroup_root=fake_cg_root,
    )
    assert rep_bare.ok and rep_bare.reclaimed_count == 0 and rep_bare.kept_count == 1
    assert rep_bare.entries[0].action == "kept_unconfirmed_submission_same_boot"

    # Empty ControlGroup + no expected_cgroup MUST NOT produce false StopEvidence
    ev_empty_cg = sbx_mod.verify_unit_stop_evidence(
        "/usr/bin/systemctl", unit_sub, cgroup_root=fake_cg_root
    )
    assert ev_empty_cg.verified_inactive is False
    assert ev_empty_cg.cgroup_verified is False

    # Previously acknowledged slot with saved exact cgroup: still populated -> KEPT;
    # once cgroup disappears even with LoadState=not-found (GC unloaded) -> RECLAIMED
    cg_dir_ack = fake_cg_root / cg_ack.lstrip("/")
    cg_dir_ack.mkdir(parents=True)
    (cg_dir_ack / "cgroup.procs").write_text("12345\n", encoding="utf-8")
    (cg_dir_ack / "cgroup.events").write_text("populated 1\n", encoding="utf-8")
    (adm_reclaim / "active_runs.json").write_text(
        json.dumps(
            {
                "same-boot-ack": {
                    "supervisor_pid": 99999996,
                    "boot_id": cur_boot,
                    "unit_name": unit_ack,
                    "launch_state": "acknowledged",
                    "manager_acknowledged": True,
                    "cgroup_path": cg_ack,
                    "cleanup_status": "supervisor_error",
                    "cpu_cores": 1.0,
                    "memory_mib": 128,
                    "scratch_mib": 16,
                }
            }
        ),
        encoding="utf-8",
    )
    rep_pop = reclaim_sandbox_slots(
        admission_dir=adm_reclaim,
        systemctl_path="/usr/bin/systemctl",
        current_boot_id=cur_boot,
        cgroup_root=fake_cg_root,
    )
    assert rep_pop.ok and rep_pop.reclaimed_count == 0 and rep_pop.kept_count == 1
    assert rep_pop.entries[0].action == "kept_no_positive_stop_evidence_same_boot"

    # Remove populated cgroup (unit already GC'd: LoadState=not-found) -> reclaimable!
    (cg_dir_ack / "cgroup.procs").unlink()
    (cg_dir_ack / "cgroup.events").unlink()
    cg_dir_ack.rmdir()
    monkeypatch.setattr(sbx_mod, "_reset_failed_unit_best_effort", lambda *_a: None)
    rep_gc = reclaim_sandbox_slots(
        admission_dir=adm_reclaim,
        systemctl_path="/usr/bin/systemctl",
        current_boot_id=cur_boot,
        cgroup_root=fake_cg_root,
    )
    assert rep_gc.ok and rep_gc.reclaimed_count == 1 and rep_gc.kept_count == 0
    assert rep_gc.entries[0].action == "reclaimed_verified_stop"

    # Separated release_after_verified_stop rejects unacknowledged/bad/missing cgroup;
    # abort_pre_launch rejects submitting entries
    adm_sep = tmp_path / "adm_sep"
    ledger_sep = SandboxAdmissionLedger(adm_sep, ceilings=ceilings)
    ok_s, _ = ledger_sep.acquire(
        "s-sep", _fast_limits(), unit_name="ai-research-s-sep.service"
    )
    assert ok_s
    ok_ms, _ = ledger_sep.mark_submitting("s-sep")
    assert ok_ms
    ok_ab, _ = ledger_sep.abort_pre_launch("s-sep")
    assert not ok_ab
    ok_rel_bad, _ = ledger_sep.release_after_verified_stop("s-sep", evidence=None)
    assert not ok_rel_bad
    cg_sep = "/user.slice/user-1000.slice/app.slice/ai-research-s-sep.service"
    # Rejects release before record_launch_acknowledged even with valid StopEvidence
    valid_ev_sep = StopEvidence(
        unit_name="ai-research-s-sep.service",
        verified_inactive=True,
        load_state="loaded",
        active_state="inactive",
        sub_state="dead",
        tasks_current="0",
        cgroup_path=cg_sep,
        cgroup_verified=True,
        checked_utc="2026-12-04T00:00:00+00:00",
        boot_id=cur_boot,
    )
    ok_rel_unack, _ = ledger_sep.release_after_verified_stop(
        "s-sep", evidence=valid_ev_sep
    )
    assert not ok_rel_unack
    ok_ack, _ = ledger_sep.record_launch_acknowledged("s-sep", cgroup_path=cg_sep)
    assert ok_ack
    # Rejects abort_unsubmitted after acknowledgement
    ok_ab_unsub, _ = ledger_sep.abort_unsubmitted("s-sep")
    assert not ok_ab_unsub
    bad_ev = StopEvidence(
        unit_name="ai-research-wrong.service",
        verified_inactive=True,
        load_state="loaded",
        active_state="inactive",
        sub_state="dead",
        tasks_current="0",
        cgroup_path=None,
        cgroup_verified=True,
        checked_utc="2026-12-04T00:00:00+00:00",
        boot_id=cur_boot,
    )
    ok_rel_mis, _ = ledger_sep.release_after_verified_stop("s-sep", evidence=bad_ev)
    assert not ok_rel_mis
    # Valid exact-cgroup StopEvidence after acknowledgement succeeds
    ok_rel_good, err_rel_good = ledger_sep.release_after_verified_stop(
        "s-sep", evidence=valid_ev_sep
    )
    assert ok_rel_good and err_rel_good is None

    # Record directory cap preserves existing files without deleting them
    capped_dir = tmp_path / "capped_records"
    sample_res = sbx_mod.SandboxResult(
        sandbox_id="sbx-cap-1",
        run_mode="sandbox",
        status="completed",
        ok=True,
        command_executed=True,
        returncode=0,
        timed_out=False,
        elapsed_ms=1.0,
        command_redacted=redact_command(["/usr/bin/true"]),
        limits=_fast_limits().to_dict(),
        git_state={"status": "omitted", "git_commit": None, "git_dirty": None},
        cleanup_status="confirmed_inactive",
    )
    w1, p1, _ = _write_best_effort_record(
        capped_dir, "sbx-cap-1", sample_res, "t0", "t1", max_record_files=1
    )
    assert w1 and p1 is not None
    w2, p2, warn2 = _write_best_effort_record(
        capped_dir, "sbx-cap-2", sample_res, "t0", "t1", max_record_files=1
    )
    assert not w2 and p2 is None and warn2 is not None and "preserved" in warn2
    assert (capped_dir / p1).is_file()

    # 4. Fault-injected unconfirmed stop & supervisor exception keep reservation
    adm_unconf = tmp_path / "adm_unconf"
    fake_backend = sbx_mod.SandboxBackendStatus(
        available=True,
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        systemctl_path="/usr/bin/systemctl",
        cgroup_v2=True,
        systemd_user_ready=True,
        live_verified=True,
        reasons=[],
    )
    monkeypatch.setattr(
        sbx_mod, "probe_sandbox_backend", lambda *_a, **_kw: fake_backend
    )
    monkeypatch.setattr(
        sbx_mod,
        "_execute_systemd_bwrap",
        lambda *_a, **_kw: _ExecutionOutcome(
            status="completed",
            returncode=0,
            timed_out=False,
            command_executed=True,
            stdout="hi\n",
            stderr="",
            stdout_truncated=False,
            stderr_truncated=False,
            refusal_reason=None,
            unit_launched=True,
            cleanup_confirmed=False,
            cleanup_error="simulated cgroup still populated",
        ),
    )

    res_unconf = run_sandbox(
        ["/usr/bin/true"],
        limits=_fast_limits(),
        record_enabled=True,
        record_dir=tmp_path / "rec_unconf",
        admission_dir=adm_unconf,
        aggregate_ceilings=ceilings,
    )
    assert res_unconf.command_executed is True
    assert res_unconf.status == "completed"
    assert res_unconf.cleanup_status == "unconfirmed_stop"
    assert res_unconf.cleanup_error == "simulated cgroup still populated"
    assert res_unconf.record_written is True
    assert res_unconf.ok is False

    # Reservation was kept -> next run MUST be refused (no budget reuse!)
    res_blocked = run_sandbox(
        ["/usr/bin/true"],
        limits=_fast_limits(),
        record_enabled=False,
        admission_dir=adm_unconf,
        aggregate_ceilings=ceilings,
    )
    assert res_blocked.status == "refused"
    assert not res_blocked.command_executed
    assert "Aggregate" in (res_blocked.refusal_reason or "")

    # Supervisor abnormality (BaseException) keeps reservation as supervisor_error
    adm_exc = tmp_path / "adm_exc"

    def _boom(*_a: object, **_kw: object) -> _ExecutionOutcome:
        raise RuntimeError("simulated supervisor crash")

    monkeypatch.setattr(sbx_mod, "_execute_systemd_bwrap", _boom)
    monkeypatch.setattr(sbx_mod, "_force_stop_unit", lambda *_a, **_kw: (True, None))
    with pytest.raises(RuntimeError, match="simulated supervisor crash"):
        run_sandbox(
            ["/usr/bin/true"],
            limits=_fast_limits(),
            record_enabled=False,
            admission_dir=adm_exc,
            aggregate_ceilings=ceilings,
        )
    exc_state = json.loads((adm_exc / "active_runs.json").read_text(encoding="utf-8"))
    assert len(exc_state) == 1
    assert next(iter(exc_state.values()))["cleanup_status"] == "supervisor_error"


def test_positive_start_marker_classification_edge_cases() -> None:
    nonce = "deadbeef1234"

    # Cgroup mismatch before bwrap -> refused with fixed reason (no raw stderr)
    st, ex, rsn = _classify_execution_outcome(
        marker_lines=[f"CGROUP_FAIL:{nonce}:memory_max=max_expected=134217728"],
        marker_err=None,
        start_nonce=nonce,
        returncode=97,
        timed_out=False,
        stderr="SECRET_STDERR_SHOULD_NOT_LEAK",
    )
    assert (
        st == "refused"
        and ex is False
        and rsn == "sandbox_per_unit_cgroup_or_scratch_validation_failed"
        and "SECRET_STDERR" not in rsn
    )

    # Mount containment mismatch inside bwrap -> refused, command_executed=False
    st_m, ex_m, rsn_m = _classify_execution_outcome(
        marker_lines=[f"CGROUP_OK:{nonce}", f"MOUNT_FAIL:{nonce}:unexpected_rw_mount"],
        marker_err=None,
        start_nonce=nonce,
        returncode=98,
        timed_out=False,
        stderr="SECRET_STDERR_2",
    )
    assert (
        st_m == "refused"
        and ex_m is False
        and rsn_m == "sandbox_per_run_mount_containment_validation_failed"
    )

    # Empty marker with rc=1 -> ambiguous execution -> unknown, command_executed=False
    st2, ex2, rsn2 = _classify_execution_outcome(
        marker_lines=[],
        marker_err=None,
        start_nonce=nonce,
        returncode=1,
        timed_out=False,
        stderr="SECRET_SYSTEMD_STDERR_XYZ",
    )
    assert (
        st2 == "unknown"
        and ex2 is False
        and rsn2 == "sandbox_execution_ambiguous_missing_marker"
        and "SECRET_SYSTEMD" not in rsn2
    )

    # Empty marker with rc=0 -> ambiguous -> unknown, command_executed=False
    st3, ex3, rsn3 = _classify_execution_outcome(
        marker_lines=[],
        marker_err=None,
        start_nonce=nonce,
        returncode=0,
        timed_out=False,
        stderr="",
    )
    assert (
        st3 == "unknown"
        and ex3 is False
        and rsn3 == "sandbox_execution_ambiguous_missing_marker"
    )

    # SIGKILL (137 / -9) without positive OOM proof -> unknown cause, executed=True
    for sigkill_rc in (137, -9):
        st_k, ex_k, rsn_k = _classify_execution_outcome(
            marker_lines=[f"CGROUP_OK:{nonce}", f"STARTED:{nonce}"],
            marker_err=None,
            start_nonce=nonce,
            returncode=sigkill_rc,
            timed_out=False,
            stderr="",
        )
        assert (
            st_k == "unknown"
            and ex_k is True
            and rsn_k == "sandbox_sigkill_cause_unknown"
        )

    # CGROUP_OK without STARTED -> bwrap setup failed -> refused, command_executed=False
    st4, ex4, _ = _classify_execution_outcome(
        marker_lines=[f"CGROUP_OK:{nonce}"],
        marker_err=None,
        start_nonce=nonce,
        returncode=1,
        timed_out=False,
        stderr="bwrap: Can't bind mount ...",
    )
    assert st4 == "refused" and ex4 is False

    # STARTED present even if payload emits 'bwrap:' to stderr -> failed, executed=True
    st5, ex5, rsn5 = _classify_execution_outcome(
        marker_lines=[f"CGROUP_OK:{nonce}", f"STARTED:{nonce}"],
        marker_err=None,
        start_nonce=nonce,
        returncode=3,
        timed_out=False,
        stderr="bwrap: payload printed this",
    )
    assert st5 == "failed" and ex5 is True and rsn5 is None


@requires_kernel_sandbox
def test_minimal_dev_bounded_dev_shm_proc_and_no_extra_rw_namespace(
    tmp_path: Path,
) -> None:
    # 8 MiB scratch (8388608 bytes): verify /dev is RO, /dev/shm shares exact 8 MiB
    # bounded tmpfs with /work and /tmp, no extra rw mounts exist, FD 3 is closed,
    # and payload printing 'bwrap:' is not misclassified as setup failure.
    excluded_repr = repr(list(EXCLUDED_DEVICE_PATHS))
    check_script = (
        "import json, os, pathlib, stat\n"
        "sizes = {}\n"
        "inodes = {}\n"
        "devs = set()\n"
        "inos = set()\n"
        "for p in ('/work', '/tmp', '/dev/shm'):\n"
        "    sv = os.statvfs(p)\n"
        "    sizes[p] = sv.f_blocks * sv.f_frsize\n"
        "    inodes[p] = sv.f_files\n"
        "    sb = os.stat(p)\n"
        "    devs.add(sb.st_dev)\n"
        "    inos.add(sb.st_ino)\n"
        "blocked = {}\n"
        "ro_paths = (\n"
        "    '/dev/syn_1b', '/ro_1b', '/proc/syn_1b', '/proc/sys/kernel/hostname'\n"
        ")\n"
        "for p in ro_paths:\n"
        "    try:\n"
        "        with open(p, 'wb') as f:\n"
        "            f.write(b'x')\n"
        "        blocked[p] = False\n"
        "    except OSError:\n"
        "        blocked[p] = True\n"
        "with open('/dev/shm/one_byte.txt', 'wb') as f:\n"
        "    f.write(b'Z')\n"
        "same_file = (\n"
        "    pathlib.Path('/work/one_byte.txt').read_bytes() == b'Z'\n"
        "    and pathlib.Path('/tmp/one_byte.txt').read_bytes() == b'Z'\n"
        ")\n"
        "os.unlink('/dev/shm/one_byte.txt')\n"
        "dev_chr = {\n"
        "    d: stat.S_ISCHR(os.lstat(d).st_mode)\n"
        "    for d in ('/dev/null', '/dev/zero', '/dev/urandom')\n"
        "}\n"
        f"excluded_present = [\n"
        f"    p for p in {excluded_repr} if pathlib.Path(p).exists()\n"
        "]\n"
        "rw_mounts = []\n"
        "for ln in pathlib.Path('/proc/self/mountinfo').read_text().splitlines():\n"
        "    parts = ln.split()\n"
        "    if len(parts) >= 6 and 'rw' in parts[5].split(','):\n"
        "        rw_mounts.append(parts[4])\n"
        "fd3_closed = False\n"
        "try:\n"
        "    os.write(3, b'x')\n"
        "except OSError:\n"
        "    fd3_closed = True\n"
        "print(json.dumps({\n"
        "    'sizes': sizes,\n"
        "    'inodes': inodes,\n"
        "    'single_fs': len(devs) == 1 and len(inos) == 1,\n"
        "    'blocked': blocked,\n"
        "    'same_file': same_file,\n"
        "    'dev_chr': dev_chr,\n"
        "    'excluded_present': excluded_present,\n"
        "    'rw_mounts': rw_mounts,\n"
        "    'fd3_closed': fd3_closed,\n"
        "}))\n"
    )
    res = run_sandbox(
        ["/usr/bin/python3", "-c", check_script],
        limits=_fast_limits(scratch_mib=8, scratch_inodes=256),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert res.ok, f"stderr={res.stderr} refusal={res.refusal_reason}"
    assert res.command_executed is True
    assert res.cleanup_status == "confirmed_inactive"
    data = json.loads(res.stdout)
    assert data["single_fs"] is True
    for p in ("/work", "/tmp", "/dev/shm"):
        assert data["sizes"][p] == 8 * 1024 * 1024
        assert data["inodes"][p] == 256
    assert all(data["blocked"].values())
    assert data["same_file"] is True
    assert all(data["dev_chr"].values())
    assert data["excluded_present"] == []
    assert set(data["rw_mounts"]).issubset(ALLOWED_RW_MOUNTPOINTS)
    assert data["fd3_closed"] is True

    # Payload emitting 'bwrap:' to stderr + non-zero exit is NOT misclassified
    res_bwrap_msg = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "import sys; sys.stderr.write('bwrap: user stderr\\n'); sys.exit(3)",
        ],
        limits=_fast_limits(),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert not res_bwrap_msg.ok
    assert res_bwrap_msg.command_executed is True
    assert res_bwrap_msg.status == "failed"
    assert res_bwrap_msg.returncode == 3
    assert res_bwrap_msg.cleanup_status == "confirmed_inactive"

    # CLI default best-effort recording writes to default_record_dir() by default
    cli_script = Path(__file__).resolve().parents[1] / "scripts" / "sandbox_run.py"
    proc_def = subprocess.run(
        [
            sys.executable,
            str(cli_script),
            "run",
            "--profile",
            "quick",
            "--json",
            "--",
            "/usr/bin/true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_def.returncode == 0, proc_def.stderr
    out_def = json.loads(proc_def.stdout)
    assert out_def["ok"] is True
    assert out_def["cleanup_status"] == "confirmed_inactive"
    assert out_def["results_path"] is not None
    written_default = default_record_dir() / out_def["results_path"]
    assert written_default.is_file()
    written_default.unlink(missing_ok=True)

    proc_off = subprocess.run(
        [
            sys.executable,
            str(cli_script),
            "run",
            "--profile",
            "quick",
            "--no-record",
            "--json",
            "--",
            "/usr/bin/true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_off.returncode == 0, proc_off.stderr
    out_off = json.loads(proc_off.stdout)
    assert out_off["ok"] is True
    assert out_off["results_path"] is None

    # Per-run real isolation + /dev/shm write cap across distinct consecutive runs
    r1 = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "import os; open('/dev/shm/run1_only.txt', 'wb').write(b'1'); "
            "sv = os.statvfs('/dev/shm'); print(sv.f_blocks * sv.f_frsize, sv.f_files)",
        ],
        limits=_fast_limits(scratch_mib=4, scratch_inodes=64),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert r1.ok and r1.stdout.strip() == f"{4 * 1024 * 1024} 64"

    r2 = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "import os, pathlib; "
            "assert not pathlib.Path('/dev/shm/run1_only.txt').exists(); "
            "sv = os.statvfs('/dev/shm'); print(sv.f_blocks * sv.f_frsize, sv.f_files)",
        ],
        limits=_fast_limits(scratch_mib=8, scratch_inodes=128),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert r2.ok and r2.stdout.strip() == f"{8 * 1024 * 1024} 128"

    # /dev/shm enforces the exact same 1 MiB write cap as /work (ENOSPC)
    r_shm_cap = run_sandbox(
        [
            "/usr/bin/python3",
            "-c",
            "open('/dev/shm/too_big.bin', 'wb').write(b'x' * (2 * 1024 * 1024))",
        ],
        limits=_fast_limits(scratch_mib=1, scratch_inodes=64),
        record_enabled=False,
        admission_dir=tmp_path / "adm",
    )
    assert not r_shm_cap.ok and "No space left on device" in r_shm_cap.stderr

    # Explicit CLI reclaim subcommand dry-run works cleanly on isolated admission_dir
    proc_reclaim = subprocess.run(
        [
            sys.executable,
            str(cli_script),
            "reclaim",
            "--admission-dir",
            str(tmp_path / "adm"),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_reclaim.returncode == 0, proc_reclaim.stderr
    rec_json = json.loads(proc_reclaim.stdout)
    assert rec_json["ok"] is True and rec_json["kept_count"] == 0


@requires_kernel_sandbox
@pytest.mark.parametrize(
    ("property_name", "effective_value"),
    [
        ("CPUQuota", "50%"),
        ("MemoryMax", "64M"),
        ("MemorySwapMax", "1M"),
        ("TasksMax", "16"),
        ("RuntimeMaxSec", "7500ms"),
        ("KillMode", "mixed"),
        ("OOMPolicy", "stop"),
    ],
)
def test_each_unit_refuses_mismatched_manager_property(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    property_name: str,
    effective_value: str,
) -> None:
    build = sbx_mod._build_systemd_command

    def different_property(*args: Any, **kwargs: Any) -> list[str]:
        prefix = f"--property={property_name}="
        return [
            f"{prefix}{effective_value}" if arg.startswith(prefix) else arg
            for arg in build(*args, **kwargs)
        ]

    monkeypatch.setattr(sbx_mod, "_build_systemd_command", different_property)
    result = run_sandbox(
        ["/usr/bin/echo", "synthetic_payload_started"],
        limits=_fast_limits(),
        record_enabled=False,
        admission_dir=tmp_path / "admission",
    )
    assert result.status == "refused"
    assert not result.ok and not result.command_executed
    assert result.stdout == ""
    assert (
        result.refusal_reason == "sandbox_per_unit_cgroup_or_scratch_validation_failed"
    )


@requires_kernel_sandbox
@pytest.mark.parametrize(
    ("fact", "reason"),
    [
        ("private_tmp", "sandbox_per_run_mount_containment_validation_failed"),
        ("root_writable", "sandbox_per_run_mount_containment_validation_failed"),
        ("network_unreadable", "sandbox_per_run_isolation_validation_failed"),
        ("packet_not_filtered", "sandbox_per_run_isolation_validation_failed"),
        ("unexpected_fd", "sandbox_per_run_isolation_validation_failed"),
        ("marker_unwritable", "sandbox_bwrap_setup_or_marker_write_failed_before_exec"),
    ],
)
def test_each_unit_refuses_unverified_final_namespace_or_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fact: str, reason: str
) -> None:
    if fact in {"private_tmp", "root_writable"}:
        build_bwrap = sbx_mod._build_bwrap_args

        def different_mount(*args: Any, **kwargs: Any) -> list[str]:
            command = build_bwrap(*args, **kwargs)
            if fact == "private_tmp":
                idx = command.index("/tmp")
                command[idx - 2 : idx + 1] = ["--tmpfs", "/tmp"]
            else:
                idx = command.index("--remount-ro")
                del command[idx : idx + 2]
            return command

        monkeypatch.setattr(sbx_mod, "_build_bwrap_args", different_mount)
    elif fact == "packet_not_filtered":
        build_unit = sbx_mod._build_systemd_command

        def permit_packet(*args: Any, **kwargs: Any) -> list[str]:
            return [
                f"{arg} AF_PACKET"
                if arg.startswith("--property=RestrictAddressFamilies=")
                else arg
                for arg in build_unit(*args, **kwargs)
            ]

        monkeypatch.setattr(sbx_mod, "_build_systemd_command", permit_packet)
    else:
        script = sbx_mod._INNER_START_SCRIPT
        if fact == "network_unreadable":
            script = script.replace("/proc/net/route", "/proc/missing-fixture")
        elif fact == "unexpected_fd":
            script = script.replace(
                "    inherited = set()",
                (
                    "    synthetic_fd = os.open('/dev/null', os.O_RDONLY)\n"
                    "    inherited = set()"
                ),
            )
        else:
            script = script.replace(
                "write_marker(3, f'STARTED:", "os.close(3)\nwrite_marker(3, f'STARTED:"
            )
        monkeypatch.setattr(sbx_mod, "_INNER_START_SCRIPT", script)

    result = run_sandbox(
        ["/usr/bin/echo", "synthetic_payload_started"],
        limits=_fast_limits(),
        record_enabled=True,
        record_dir=tmp_path / "records",
        admission_dir=tmp_path / "admission",
    )
    assert result.status == "refused"
    assert not result.ok and not result.command_executed
    assert result.stdout == ""
    assert result.refusal_reason == reason
    assert result.results_path is not None
    record = json.loads((tmp_path / "records" / result.results_path).read_text())
    assert record["refusal_reason"] == reason and not record["command_executed"]
    assert "command" not in record and "cleanup_error" not in record


@pytest.mark.parametrize("cap", ["files", "bytes"])
def test_record_caps_serialize_writers_and_preserve_existing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str
) -> None:
    record_dir = tmp_path / "records"
    record_dir.mkdir(mode=0o700)
    existing = record_dir / "foreign.txt"
    existing.write_bytes(b"existing-data")
    sample = sbx_mod.SandboxResult(
        sandbox_id="unused",
        run_mode="sandbox",
        status="refused",
        ok=False,
        command_executed=False,
        returncode=None,
        timed_out=False,
        elapsed_ms=0,
        command_redacted={"argv": ["SYNTHETIC_SECRET"]},
        limits={},
        git_state={"path": "/synthetic/input"},
        refusal_reason="PermissionError: /synthetic/secret",
        cleanup_error="SYNTHETIC_CLEANUP_EXCEPTION",
    )
    max_files = 16
    byte_cap = sbx_mod.MAX_RECORD_TOTAL_BYTES
    if cap == "files":
        max_files = 2
    else:
        # One minimal record with the fixture fits. Two minimal records do not.
        byte_cap = 400
        monkeypatch.setattr(sbx_mod, "MAX_RECORD_TOTAL_BYTES", byte_cap)
    ready = threading.Barrier(8)

    def writer(index: int) -> tuple[bool, str | None, str | None]:
        ready.wait(timeout=5)
        return _write_best_effort_record(
            record_dir,
            f"fixture-{index}",
            sample,
            "t0",
            "t1",
            max_record_files=max_files,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(writer, range(8)))
    assert sum(written for written, _, _ in outcomes) == 1
    cap_reason = (
        "sandbox_record_file_limit"
        if cap == "files"
        else "sandbox_record_total_bytes_limit"
    )
    assert all(
        warning and cap_reason in warning for done, _, warning in outcomes if not done
    )
    files = list(record_dir.iterdir())
    assert len(files) == 2 and sum(item.stat().st_size for item in files) <= byte_cap
    assert existing.read_bytes() == b"existing-data"
    payload = next(item for item in files if item != existing).read_text()
    assert json.loads(payload)["refusal_reason"] == "sandbox_refused"
    assert "SYNTHETIC_" not in payload and "/synthetic/" not in payload


@pytest.mark.parametrize("target", ["git", "manager"])
@pytest.mark.parametrize("failure", ["bytes", "time"])
def test_preflight_capture_fails_closed_on_output_or_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, failure: str
) -> None:
    fixture = tmp_path / ("git" if target == "git" else "systemctl-fixture")
    code = (
        "import os; os.write(2, b'x' * 65536)"
        if failure == "bytes"
        else "import time; time.sleep(15)"
    )
    fixture.write_text(f"#!{sys.executable}\n{code}\n")
    fixture.chmod(0o700)
    started = time.monotonic()
    if target == "git":
        (tmp_path / ".git").mkdir()
        monkeypatch.setenv(
            "PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}"
        )
        state = sbx_mod.capture_git_state_bounded(tmp_path, timeout_sec=0.5)
        assert state == {"status": "unknown", "git_commit": None, "git_dirty": None}
        assert time.monotonic() - started < 2
    else:
        status = probe_sandbox_backend(
            SandboxBackendConfig(systemctl_path=str(fixture)), verify_live=False
        )
        assert not status.available and not status.systemd_user_ready
        assert "sandbox_systemd_manager_probe_failed" in status.reasons
        assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    ("failure", "expected_action"),
    [
        ("manager", "kept_manager_uncertain_same_boot"),
        ("cgroup", "kept_cgroup_unreadable_same_boot"),
    ],
)
def test_reclaim_keeps_acknowledged_slot_when_stop_evidence_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, expected_action: str
) -> None:
    cgroup_root = tmp_path / "cgroup"
    unit = "ai-research-synthetic-stopped.service"
    cgroup = f"/user.slice/app.slice/{unit}"
    leaf = cgroup_root / cgroup.lstrip("/")
    leaf.mkdir(parents=True)
    (leaf / "cgroup.procs").touch()
    events_file = leaf / "cgroup.events"
    events_file.write_text("populated 0\n")
    admission = tmp_path / "admission"
    ledger = SandboxAdmissionLedger(
        admission,
        ceilings=SandboxAggregateCeilings(max_concurrent_runs=1),
        systemctl_path="/usr/bin/systemctl",
        cgroup_root=cgroup_root,
    )
    assert ledger.acquire("synthetic", _fast_limits(), unit_name=unit)[0]
    assert ledger.mark_submitting("synthetic")[0]
    assert ledger.record_launch_acknowledged("synthetic", cgroup_path=cgroup)[0]
    assert ledger.mark_unconfirmed("synthetic", error="synthetic_interruption")[0]

    stopped_info = {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "SubState": "dead",
        "TasksCurrent": "0",
        "ControlGroup": cgroup,
    }
    with monkeypatch.context() as blocked:
        blocked.setattr(sbx_mod, "inspect_unit_state", lambda *_: stopped_info)
        if failure == "manager":
            blocked.setattr(
                sbx_mod, "inspect_unit_state", lambda *_: {"_error": "offline"}
            )
        else:
            open_path = Path.open

            def unreadable(path: Path, *args: Any, **kwargs: Any) -> Any:
                if path == events_file:
                    raise PermissionError("synthetic cgroup unreadable")
                return open_path(path, *args, **kwargs)

            blocked.setattr(Path, "open", unreadable)
        report = ledger.reclaim()
        assert report.ok and report.kept_count == 1 and report.reclaimed_count == 0
        assert report.entries[0].action == expected_action
        assert not ledger.acquire("next", _fast_limits())[0]

    monkeypatch.setattr(sbx_mod, "inspect_unit_state", lambda *_: stopped_info)
    monkeypatch.setattr(sbx_mod, "_reset_failed_unit_best_effort", lambda *_: None)
    preview = ledger.reclaim(dry_run=True)
    assert preview.entries[0].action == "reclaimable_verified_stop"
    assert not ledger.acquire("next", _fast_limits())[0]
    assert ledger.reclaim().entries[0].action == "reclaimed_verified_stop"
    assert ledger.acquire("next", _fast_limits())[0]


@requires_kernel_sandbox
@pytest.mark.parametrize(
    ("stage", "retained_action"),
    [
        ("before_submit", "kept_unconfirmed_launch_same_boot"),
        ("submitted_before_ack", "kept_no_positive_stop_evidence_same_boot"),
        ("after_ack", "kept_no_positive_stop_evidence_same_boot"),
    ],
)
def test_killed_supervisor_holds_capacity_until_verified_stop(
    tmp_path: Path, stage: str, retained_action: str
) -> None:
    assert BACKEND_STATUS.systemctl_path is not None
    admission = tmp_path / "admission"
    child_code = """
import sys, time
from pathlib import Path
from ai_research_template import sandbox

admission, stage = Path(sys.argv[1]), sys.argv[2]
assert sandbox.probe_sandbox_backend(verify_live=True).available
if stage == 'before_submit':
    def pause_before_marker(*_):
        (admission / 'fixture-ready').touch()
        time.sleep(15)
    sandbox._create_run_marker_file = pause_before_marker
elif stage == 'submitted_before_ack':
    sandbox._OUTER_PREEXEC_SCRIPT = sandbox._OUTER_PREEXEC_SCRIPT.replace(
        "    write_marker(fd, f'MANAGER_ACK:", (
            "    import time; time.sleep(15)\\n"
            "    write_marker(fd, f'MANAGER_ACK:"
        )
    )
sandbox.run_sandbox(
    ['/usr/bin/sleep', '15'],
    limits=sandbox.SandboxLimits(
        cpu_cores=1, memory_mib=128, pids=32, timeout_sec=12,
        scratch_mib=8, scratch_inodes=128,
    ),
    record_enabled=False, admission_dir=admission,
    aggregate_ceilings=sandbox.SandboxAggregateCeilings(max_concurrent_runs=1),
)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", child_code, str(admission), stage],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ledger = SandboxAdmissionLedger(
        admission,
        ceilings=SandboxAggregateCeilings(max_concurrent_runs=1),
        systemctl_path=BACKEND_STATUS.systemctl_path,
    )
    state_file = admission / "active_runs.json"
    expected_state = {
        "before_submit": "reserved_pre_launch",
        "submitted_before_ack": "submitting",
        "after_ack": "acknowledged",
    }[stage]
    sandbox_id: str | None = None
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and process.poll() is None:
            if state_file.is_file():
                entries = json.loads(state_file.read_text())
                if entries:
                    sandbox_id, state = next(iter(entries.items()))
                    unit = state["unit_name"]
                    if state["launch_state"] == expected_state:
                        if stage == "before_submit":
                            if (admission / "fixture-ready").exists():
                                break
                        else:
                            properties = inspect_unit_state(
                                BACKEND_STATUS.systemctl_path, unit
                            )
                            if properties.get(
                                "ActiveState"
                            ) == "active" and properties.get("ControlGroup"):
                                break
            time.sleep(0.025)
        else:
            pytest.fail(f"synthetic supervisor did not reach {stage}")
        assert sandbox_id is not None
        process.kill()
        assert process.wait(timeout=3) == -9
        assert not ledger.acquire("replacement", _fast_limits())[0]

        retained = ledger.reclaim(sandbox_id=sandbox_id)
        assert (
            retained.ok and retained.reclaimed_count == 0 and retained.kept_count == 1
        )
        assert retained.entries[0].action == retained_action
        assert retained.entries[0].launch_state == expected_state
        assert not ledger.acquire("replacement", _fast_limits())[0]
        if stage != "before_submit":
            released = ledger.reclaim(sandbox_id=sandbox_id, stop_first=True)
            assert released.ok and released.reclaimed_count == 1
            assert released.entries[0].action == "reclaimed_verified_stop"
            assert ledger.acquire("replacement", _fast_limits())[0]
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        if sandbox_id is not None and stage != "before_submit":
            ledger.reclaim(sandbox_id=sandbox_id, stop_first=True)


@requires_kernel_sandbox
def test_sandbox_refuses_unexpected_namespace_environment_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = sbx_mod._build_bwrap_args

    def add_synthetic_key(*args: Any, **kwargs: Any) -> list[str]:
        command = build(*args, **kwargs)
        insert_at = command.index("--remount-ro")
        command[insert_at:insert_at] = ["--setenv", "SANDBOX_SYNTHETIC_UNEXPECTED", ""]
        return command

    monkeypatch.setattr(sbx_mod, "_build_bwrap_args", add_synthetic_key)
    record_dir = tmp_path / "records"
    result = run_sandbox(
        ["/usr/bin/echo", "synthetic_payload_started"],
        limits=_fast_limits(),
        record_dir=record_dir,
        admission_dir=tmp_path / "admission",
    )
    assert result.status == "refused" and not result.command_executed
    assert not result.ok and result.stdout == ""
    assert result.refusal_reason == "sandbox_per_run_environment_validation_failed"
    assert result.results_path is not None
    record = json.loads((record_dir / result.results_path).read_text())
    assert record["refusal_reason"] == result.refusal_reason
    assert not record["command_executed"]


def test_failed_mark_submitting_releases_pre_launch_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = sbx_mod.SandboxBackendStatus(
        available=True,
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        systemctl_path="/usr/bin/systemctl",
        cgroup_v2=True,
        systemd_user_ready=True,
        live_verified=True,
        reasons=[],
    )
    monkeypatch.setattr(sbx_mod, "probe_sandbox_backend", lambda *_, **__: backend)
    monkeypatch.setattr(
        SandboxAdmissionLedger,
        "mark_submitting",
        lambda *_: (False, "synthetic_submission_transition_failed"),
    )

    def unexpected_launch(*_: object, **__: object) -> None:
        pytest.fail("the launch path must not run after the transition fails")

    monkeypatch.setattr(sbx_mod, "_execute_systemd_bwrap", unexpected_launch)
    admission = tmp_path / "admission"
    ceilings = SandboxAggregateCeilings(max_concurrent_runs=1)
    result = run_sandbox(
        ["/usr/bin/true"],
        limits=_fast_limits(),
        record_enabled=False,
        admission_dir=admission,
        aggregate_ceilings=ceilings,
    )
    assert result.status == "refused" and not result.command_executed
    assert result.refusal_reason == "synthetic_submission_transition_failed"
    assert json.loads((admission / "active_runs.json").read_text()) == {}
    assert not list((admission / "markers").iterdir())
    assert SandboxAdmissionLedger(admission, ceilings=ceilings).acquire(
        "replacement", _fast_limits()
    )[0]
