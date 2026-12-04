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
import tempfile
import threading
from pathlib import Path

import pytest

from ai_research_template.sandbox import (
    MAX_OUTPUT_CAPTURE_BYTES,
    SandboxAdmissionLedger,
    SandboxAggregateCeilings,
    SandboxBackendConfig,
    SandboxInputMount,
    SandboxLimits,
    SandboxRefusalError,
    inspect_unit_state,
    measure_sandbox_overhead,
    probe_sandbox_backend,
    redact_command,
    run_sandbox,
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
        assert "Aggregate" in (res_full.refusal_reason or "")
        assert not sentinel.exists()
    finally:
        ledger.release("held-slot-1")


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
    assert res_to.status == "timed_out"
    assert res_to.unit_name is not None
    state_to = inspect_unit_state(BACKEND_STATUS.systemctl_path, res_to.unit_name)
    assert state_to.get("ActiveState") in {"inactive", "failed"}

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
    assert res_ram.status in {"resource_exhausted", "failed"}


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
