"""Kernel-backed isolated Sandbox runner with fail-closed limits and redaction.

Security & resource boundary summary:
- Launches arbitrary single local CLI argv inside ``systemd-run --user`` transient
  cgroup v2 service + ``bwrap`` namespaces (user, pid, net, ipc, uts, cgroup) with
  ``--disable-userns``, ``--die-with-parent``, ``--new-session``, ``--clearenv``.
- Kernel-enforced limits across all descendants:
  ``CPUQuota``, ``MemoryMax``, ``MemorySwapMax=0``, ``TasksMax``, ``RuntimeMaxSec``,
  ``TemporaryFileSystem=/tmp:size=...,nr_inodes=...`` (multi-process scratch bytes
  and bounded inodes), ``RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK``,
  ``KillMode=control-group``, ``OOMPolicy=kill``, ``SendSIGKILL=yes``.
- Fail-closed: refuses BEFORE payload exec if any backend, boundary, limit, input
  check, or aggregate concurrency ceiling fails. Never falls back to naked subprocess.
- Best-effort independent metadata recording with deny-by-default command redaction
  (never persists raw argv, raw cmdline, or raw stdout/stderr).
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ai_research_template.contracts import RunMode

SAFE_BASENAME_RE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")
SAFE_MOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

MAX_CPU_CORES = 4.0
MAX_MEMORY_MIB = 8192
MAX_PIDS = 256
MAX_TIMEOUT_SEC = 1800.0
MAX_SCRATCH_MIB = 1024
MAX_SCRATCH_INODES = 32768
MAX_OUTPUT_CAPTURE_BYTES = 65536
MAX_RESULTS_PATH_CHARS = 240

DEFAULT_AGGREGATE_MAX_RUNS = 4
DEFAULT_AGGREGATE_MAX_CPU_CORES = 6.0
DEFAULT_AGGREGATE_MAX_MEMORY_MIB = 10240
DEFAULT_AGGREGATE_MAX_SCRATCH_MIB = 2048

SENSITIVE_PATH_PARTS = frozenset(
    {
        ".git",
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".docker",
        ".config",
        ".netrc",
        ".npmrc",
        ".pypirc",
    }
)
SENSITIVE_FILENAMES = frozenset({"id_rsa", "id_ed25519", "id_ecdsa", "credentials"})
SENSITIVE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx"})
FORBIDDEN_MOUNT_ROOTS = frozenset(
    {"/", "/etc", "/proc", "/sys", "/dev", "/run", "/mnt", "/root", "/var"}
)


class SandboxRefusalError(PermissionError):
    """Raised when sandbox execution is refused fail-closed before payload launch."""


@dataclass(frozen=True)
class SandboxLimits:
    """Per-run kernel-enforced resource limits for a Sandbox execution."""

    profile: str = "quick"
    cpu_cores: float = 2.0
    memory_mib: int = 2048
    pids: int = 64
    timeout_sec: float = 300.0
    scratch_mib: int = 256
    scratch_inodes: int = 4096

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "cpu_cores": self.cpu_cores,
            "memory_mib": self.memory_mib,
            "memory_swap_mib": 0,
            "pids": self.pids,
            "timeout_sec": self.timeout_sec,
            "scratch_mib": self.scratch_mib,
            "scratch_inodes": self.scratch_inodes,
        }


SANDBOX_PROFILES: dict[str, SandboxLimits] = {
    "quick": SandboxLimits(
        profile="quick",
        cpu_cores=2.0,
        memory_mib=2048,
        pids=64,
        timeout_sec=300.0,
        scratch_mib=256,
        scratch_inodes=4096,
    ),
    "standard": SandboxLimits(
        profile="standard",
        cpu_cores=4.0,
        memory_mib=8192,
        pids=128,
        timeout_sec=1800.0,
        scratch_mib=1024,
        scratch_inodes=16384,
    ),
}


@dataclass(frozen=True)
class SandboxAggregateCeilings:
    """Aggregate host concurrency ceilings across simultaneous Sandbox runs."""

    max_concurrent_runs: int = DEFAULT_AGGREGATE_MAX_RUNS
    max_cpu_cores: float = DEFAULT_AGGREGATE_MAX_CPU_CORES
    max_memory_mib: int = DEFAULT_AGGREGATE_MAX_MEMORY_MIB
    max_scratch_mib: int = DEFAULT_AGGREGATE_MAX_SCRATCH_MIB


@dataclass(frozen=True)
class SandboxInputMount:
    """Explicit nonsecret read-only input mounted at ``/inputs/<name>``."""

    host_path: Path
    mount_name: str


@dataclass(frozen=True)
class SandboxBackendConfig:
    """Paths/overrides for sandbox backend binaries (for deterministic testing)."""

    bwrap_path: str | None = None
    systemd_run_path: str | None = None
    systemctl_path: str | None = None
    cgroup_controllers_path: Path = Path("/sys/fs/cgroup/cgroup.controllers")
    force_unavailable_reason: str | None = None


@dataclass(frozen=True)
class SandboxBackendStatus:
    """Result of probing kernel isolation and cgroup v2 backend readiness."""

    available: bool
    bwrap_path: str | None
    systemd_run_path: str | None
    systemctl_path: str | None
    cgroup_v2: bool
    systemd_user_ready: bool
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "bwrap_path": self.bwrap_path,
            "systemd_run_path": self.systemd_run_path,
            "systemctl_path": self.systemctl_path,
            "cgroup_v2": self.cgroup_v2,
            "systemd_user_ready": self.systemd_user_ready,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class SandboxResult:
    """Structured result of a Sandbox run (or fail-closed refusal)."""

    sandbox_id: str
    run_mode: str
    status: (
        str  # completed | failed | timed_out | resource_exhausted | refused | unknown
    )
    ok: bool
    command_executed: bool
    returncode: int | None
    timed_out: bool
    elapsed_ms: float
    command_redacted: dict[str, Any]
    limits: dict[str, Any]
    git_state: dict[str, Any]
    stdout: str = ""
    stderr: str = ""
    refusal_reason: str | None = None
    record_written: bool = False
    results_path: str | None = None
    record_warning: str | None = None

    def to_metadata_dict(self) -> dict[str, Any]:
        """Return safe persisted metadata (never includes raw stdout/stderr/argv)."""
        return {
            "schema_version": 1,
            "sandbox_id": self.sandbox_id,
            "run_mode": self.run_mode,
            "status": self.status,
            "ok": self.ok,
            "command_executed": self.command_executed,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "command": dict(self.command_redacted),
            "limits": dict(self.limits),
            "git_state": dict(self.git_state),
            "refusal_reason": self.refusal_reason,
            "results_path": self.results_path,
        }


def redact_command(argv: Sequence[str]) -> dict[str, Any]:
    """Deny-by-default command redaction: basename and argc only."""
    if not argv:
        return {
            "executable_basename": "<empty>",
            "argc": 0,
            "argv_redacted": [],
            "redaction_policy": "deny_by_default_basename_and_argc_only",
        }
    raw_name = Path(argv[0]).name
    safe_name = raw_name if SAFE_BASENAME_RE.match(raw_name) else "<redacted>"
    return {
        "executable_basename": safe_name,
        "argc": len(argv),
        "argv_redacted": [safe_name, *(["<redacted>"] * (len(argv) - 1))],
        "redaction_policy": "deny_by_default_basename_and_argc_only",
    }


def capture_git_state_bounded(
    repo_dir: Path | str | None, *, timeout_sec: float = 2.0
) -> dict[str, Any]:
    """Capture optional Git commit/dirty state with a strict bounded timeout."""
    if repo_dir is None:
        return {"status": "missing", "git_commit": None, "git_dirty": None}
    root = Path(repo_dir)
    if not (root / ".git").exists():
        return {"status": "missing", "git_commit": None, "git_dirty": None}
    try:
        commit = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {"status": "unknown", "git_commit": None, "git_dirty": None}

    if commit.returncode != 0 or status.returncode != 0:
        return {"status": "unknown", "git_commit": None, "git_dirty": None}
    return {
        "status": "present",
        "git_commit": commit.stdout.strip(),
        "git_dirty": bool(status.stdout),
    }


def validate_sandbox_limits(limits: SandboxLimits) -> list[str]:
    """Validate per-run resource limits against conservative single-run ceilings."""
    errors: list[str] = []
    if isinstance(limits.cpu_cores, bool) or not (
        0.1 <= limits.cpu_cores <= MAX_CPU_CORES
    ):
        errors.append(f"cpu_cores must be in [0.1, {MAX_CPU_CORES}]")
    if isinstance(limits.memory_mib, bool) or not (
        16 <= limits.memory_mib <= MAX_MEMORY_MIB
    ):
        errors.append(f"memory_mib must be in [16, {MAX_MEMORY_MIB}]")
    if isinstance(limits.pids, bool) or not (4 <= limits.pids <= MAX_PIDS):
        errors.append(f"pids must be in [4, {MAX_PIDS}]")
    if isinstance(limits.timeout_sec, bool) or not (
        0.5 <= limits.timeout_sec <= MAX_TIMEOUT_SEC
    ):
        errors.append(f"timeout_sec must be in [0.5, {MAX_TIMEOUT_SEC}]")
    if isinstance(limits.scratch_mib, bool) or not (
        1 <= limits.scratch_mib <= MAX_SCRATCH_MIB
    ):
        errors.append(f"scratch_mib must be in [1, {MAX_SCRATCH_MIB}]")
    if isinstance(limits.scratch_inodes, bool) or not (
        16 <= limits.scratch_inodes <= MAX_SCRATCH_INODES
    ):
        errors.append(f"scratch_inodes must be in [16, {MAX_SCRATCH_INODES}]")
    return errors


def validate_input_mounts(
    inputs: Sequence[SandboxInputMount],
) -> tuple[list[tuple[Path, str]], list[str]]:
    """Validate explicit read-only nonsecret input mounts (no auto repo/home mount)."""
    resolved_mounts: list[tuple[Path, str]] = []
    errors: list[str] = []
    seen_names: set[str] = set()
    home_resolved = Path.home().resolve()

    for mount in inputs:
        if not SAFE_MOUNT_NAME_RE.match(mount.mount_name) or mount.mount_name in {
            ".",
            "..",
        }:
            errors.append(f"Invalid sandbox mount name: {mount.mount_name!r}")
            continue
        if mount.mount_name in seen_names:
            errors.append(f"Duplicate sandbox mount name: {mount.mount_name!r}")
            continue
        seen_names.add(mount.mount_name)

        raw_path = Path(mount.host_path)
        if raw_path.is_symlink():
            errors.append(f"Symlink input mount is not allowed: {raw_path}")
            continue
        if not raw_path.exists():
            errors.append(f"Input mount does not exist: {raw_path}")
            continue
        canonical = raw_path.resolve()
        if str(canonical) in FORBIDDEN_MOUNT_ROOTS or canonical == home_resolved:
            errors.append(f"Broad/system host path cannot be mounted: {canonical}")
            continue
        if any(part in SENSITIVE_PATH_PARTS for part in canonical.parts):
            errors.append(f"Sensitive/secret path cannot be mounted: {canonical}")
            continue
        lname = canonical.name.lower()
        if (
            lname.startswith(".env")
            or lname in SENSITIVE_FILENAMES
            or canonical.suffix.lower() in SENSITIVE_SUFFIXES
        ):
            errors.append(f"Credential-like file cannot be mounted: {canonical}")
            continue
        resolved_mounts.append((canonical, mount.mount_name))

    return resolved_mounts, errors


def probe_sandbox_backend(
    config: SandboxBackendConfig | None = None,
) -> SandboxBackendStatus:
    """Probe bwrap, systemd-run --user, systemctl --user, and cgroup v2 readiness."""
    cfg = config or SandboxBackendConfig()
    reasons: list[str] = []
    if cfg.force_unavailable_reason is not None:
        return SandboxBackendStatus(
            available=False,
            bwrap_path=None,
            systemd_run_path=None,
            systemctl_path=None,
            cgroup_v2=False,
            systemd_user_ready=False,
            reasons=[cfg.force_unavailable_reason],
        )

    bwrap = cfg.bwrap_path if cfg.bwrap_path is not None else shutil.which("bwrap")
    systemd_run = (
        cfg.systemd_run_path
        if cfg.systemd_run_path is not None
        else shutil.which("systemd-run")
    )
    systemctl = (
        cfg.systemctl_path
        if cfg.systemctl_path is not None
        else shutil.which("systemctl")
    )

    if not bwrap or not Path(bwrap).is_file():
        reasons.append("bwrap binary unavailable")
        bwrap = None
    if not systemd_run or not Path(systemd_run).is_file():
        reasons.append("systemd-run binary unavailable")
        systemd_run = None
    if not systemctl or not Path(systemctl).is_file():
        reasons.append("systemctl binary unavailable")
        systemctl = None

    cgroup_v2 = cfg.cgroup_controllers_path.is_file()
    if not cgroup_v2:
        reasons.append("cgroup v2 controllers file unavailable")

    systemd_user_ready = False
    if systemctl is not None:
        try:
            res = subprocess.run(
                [systemctl, "--user", "show", "--property=Version"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            systemd_user_ready = res.returncode == 0 and "Version=" in res.stdout
            if not systemd_user_ready:
                reasons.append("systemd --user manager not reachable")
        except (subprocess.TimeoutExpired, OSError) as exc:
            reasons.append(f"systemd --user probe failed: {exc}")

    return SandboxBackendStatus(
        available=not reasons,
        bwrap_path=bwrap,
        systemd_run_path=systemd_run,
        systemctl_path=systemctl,
        cgroup_v2=cgroup_v2,
        systemd_user_ready=systemd_user_ready,
        reasons=reasons,
    )


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


class SandboxAdmissionLedger:
    """File-locked aggregate concurrency and resource admission controller."""

    def __init__(
        self,
        ledger_dir: Path,
        ceilings: SandboxAggregateCeilings | None = None,
    ) -> None:
        self._dir = ledger_dir
        self._ceilings = ceilings or SandboxAggregateCeilings()
        self._lock_path = ledger_dir / ".sandbox-admission.lock"
        self._state_path = ledger_dir / "active_runs.json"

    def _load_active_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self._state_path.is_file():
            return {}
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        alive: dict[str, dict[str, Any]] = {}
        for sid, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            pid = entry.get("supervisor_pid")
            if isinstance(pid, int) and _pid_is_alive(pid):
                alive[str(sid)] = entry
        return alive

    def _save_active_unlocked(self, active: dict[str, dict[str, Any]]) -> None:
        tmp = self._state_path.with_name(f".active-{uuid4().hex}.tmp")
        tmp.write_text(
            json.dumps(active, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self._state_path)

    def acquire(
        self, sandbox_id: str, limits: SandboxLimits
    ) -> tuple[bool, str | None]:
        """Atomically admit a Sandbox run if aggregate ceilings allow it."""
        self._dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            used_runs = len(active)
            used_cpu = sum(float(v.get("cpu_cores", 0.0)) for v in active.values())
            used_mem = sum(int(v.get("memory_mib", 0)) for v in active.values())
            used_scratch = sum(int(v.get("scratch_mib", 0)) for v in active.values())

            c = self._ceilings
            if used_runs + 1 > c.max_concurrent_runs:
                return (
                    False,
                    f"Aggregate concurrent sandbox limit exceeded "
                    f"({used_runs}/{c.max_concurrent_runs})",
                )
            if used_cpu + limits.cpu_cores > c.max_cpu_cores + 1e-9:
                return (
                    False,
                    f"Aggregate CPU ceiling exceeded "
                    f"({used_cpu + limits.cpu_cores:.1f} > {c.max_cpu_cores:.1f})",
                )
            if used_mem + limits.memory_mib > c.max_memory_mib:
                return (
                    False,
                    f"Aggregate RAM ceiling exceeded "
                    f"({used_mem + limits.memory_mib} > {c.max_memory_mib} MiB)",
                )
            if used_scratch + limits.scratch_mib > c.max_scratch_mib:
                return (
                    False,
                    f"Aggregate scratch ceiling exceeded "
                    f"({used_scratch + limits.scratch_mib} > "
                    f"{c.max_scratch_mib} MiB)",
                )

            active[sandbox_id] = {
                "supervisor_pid": os.getpid(),
                "cpu_cores": limits.cpu_cores,
                "memory_mib": limits.memory_mib,
                "scratch_mib": limits.scratch_mib,
                "started_utc": datetime.now(UTC).isoformat(),
            }
            self._save_active_unlocked(active)
            return True, None
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def release(self, sandbox_id: str) -> None:
        """Release an admitted Sandbox slot."""
        if not self._dir.exists():
            return
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            if sandbox_id in active:
                active.pop(sandbox_id, None)
                self._save_active_unlocked(active)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _build_bwrap_args(
    bwrap_path: str,
    argv: Sequence[str],
    mounts: Sequence[tuple[Path, str]],
) -> list[str]:
    cmd: list[str] = [bwrap_path, "--ro-bind", "/usr", "/usr"]
    for sys_path in ("/bin", "/lib", "/lib64", "/sbin"):
        p = Path(sys_path)
        if p.is_symlink():
            cmd.extend(["--symlink", os.readlink(p), sys_path])
        elif p.is_dir():
            cmd.extend(["--ro-bind", sys_path, sys_path])

    cmd.extend(["--bind", "/tmp", "/work", "--bind", "/tmp", "/tmp"])

    if mounts:
        cmd.extend(["--dir", "/inputs"])
        for host_path, mount_name in mounts:
            cmd.extend(["--ro-bind", str(host_path), f"/inputs/{mount_name}"])

    cmd.extend(
        [
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--unshare-user",
            "--unshare-pid",
            "--unshare-net",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-cgroup",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--hostname",
            "sandbox",
            "--chdir",
            "/work",
            "--clearenv",
            "--setenv",
            "PATH",
            "/usr/bin:/bin",
            "--setenv",
            "HOME",
            "/work",
            "--setenv",
            "TMPDIR",
            "/tmp",
            "--setenv",
            "LANG",
            "C.UTF-8",
            "--setenv",
            "LC_ALL",
            "C.UTF-8",
            "--",
            *argv,
        ]
    )
    return cmd


def _build_systemd_command(
    backend: SandboxBackendStatus,
    unit_name: str,
    limits: SandboxLimits,
    bwrap_cmd: list[str],
) -> list[str]:
    assert backend.systemd_run_path is not None
    cpu_pct = max(10, round(limits.cpu_cores * 100))
    runtime_max = max(1, math.ceil(limits.timeout_sec))
    tmpfs_spec = f"/tmp:size={limits.scratch_mib}M,nr_inodes={limits.scratch_inodes}"
    return [
        backend.systemd_run_path,
        "--user",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        f"--unit={unit_name}",
        f"--property=CPUQuota={cpu_pct}%",
        f"--property=MemoryMax={limits.memory_mib}M",
        "--property=MemorySwapMax=0",
        f"--property=TasksMax={limits.pids}",
        f"--property=RuntimeMaxSec={runtime_max}",
        f"--property=TemporaryFileSystem={tmpfs_spec}",
        "--property=RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK",
        "--property=KillMode=control-group",
        "--property=SendSIGKILL=yes",
        "--property=TimeoutStopSec=3",
        "--property=OOMPolicy=kill",
        "--",
        *bwrap_cmd,
    ]


def _force_stop_unit(systemctl_path: str, unit_name: str) -> None:
    for action in (
        [systemctl_path, "--user", "kill", "--signal=SIGKILL", unit_name],
        [systemctl_path, "--user", "stop", unit_name],
    ):
        try:
            subprocess.run(
                action,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass


def _write_best_effort_record(
    record_dir: Path | None,
    sandbox_id: str,
    result: SandboxResult,
    started_utc: str,
    finished_utc: str,
) -> tuple[bool, str | None, str | None]:
    if record_dir is None:
        return False, None, None
    try:
        record_dir.mkdir(parents=True, exist_ok=True)
        record_path = record_dir / f"{sandbox_id}.sandbox.json"
        if record_path.is_symlink():
            raise OSError(f"Refusing to write sandbox record to symlink: {record_path}")
        rel_display = record_path.name
        if len(rel_display) > MAX_RESULTS_PATH_CHARS:
            rel_display = rel_display[:MAX_RESULTS_PATH_CHARS]
        payload = {
            **result.to_metadata_dict(),
            "started_utc": started_utc,
            "finished_utc": finished_utc,
            "results_path": rel_display,
        }
        tmp_path = record_dir / f".{sandbox_id}.{uuid4().hex}.tmp"
        tmp_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, record_path)
    except OSError as exc:
        return False, None, f"Best-effort sandbox record write failed: {exc}"
    return True, rel_display, None


def _refusal_result(  # noqa: PLR0913
    *,
    sandbox_id: str,
    redacted_cmd: dict[str, Any],
    limits: SandboxLimits,
    git_state: dict[str, Any],
    reason: str,
    elapsed_ms: float,
    record_enabled: bool,
    record_dir: Path | None,
    started_utc: str,
) -> SandboxResult:
    finished_utc = datetime.now(UTC).isoformat()
    base = SandboxResult(
        sandbox_id=sandbox_id,
        run_mode=RunMode.SANDBOX.value,
        status="refused",
        ok=False,
        command_executed=False,
        returncode=None,
        timed_out=False,
        elapsed_ms=elapsed_ms,
        command_redacted=redacted_cmd,
        limits=limits.to_dict(),
        git_state=git_state,
        refusal_reason=reason,
    )
    if not record_enabled or record_dir is None:
        return base
    written, rel_path, warn = _write_best_effort_record(
        record_dir, sandbox_id, base, started_utc, finished_utc
    )
    return replace(
        base,
        record_written=written,
        results_path=rel_path,
        record_warning=warn,
    )


def _execute_systemd_bwrap(
    cmd: list[str],
    *,
    systemctl_path: str,
    unit_name: str,
    timeout_sec: float,
) -> tuple[str, int | None, bool, str, str]:
    timed_out = False
    stdout_bytes = b""
    stderr_bytes = b""
    returncode: int | None = None
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
    )
    try:
        stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout_sec)
        returncode = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        _force_stop_unit(systemctl_path, unit_name)
        proc.kill()
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=3.0)
        except subprocess.TimeoutExpired:
            stdout_bytes, stderr_bytes = b"", b""
        returncode = proc.returncode
    finally:
        _force_stop_unit(systemctl_path, unit_name)

    stdout = stdout_bytes[:MAX_OUTPUT_CAPTURE_BYTES].decode("utf-8", errors="replace")
    stderr = stderr_bytes[:MAX_OUTPUT_CAPTURE_BYTES].decode("utf-8", errors="replace")

    if timed_out:
        status = "timed_out"
    elif returncode == 0:
        status = "completed"
    elif returncode in {137, -9}:
        status = "resource_exhausted"
    elif returncode is None:
        status = "unknown"
    else:
        status = "failed"
    return status, returncode, timed_out, stdout, stderr


def _preflight_validate(
    argv: Sequence[str],
    eff_limits: SandboxLimits,
    inputs: Sequence[SandboxInputMount],
    backend_config: SandboxBackendConfig | None,
) -> tuple[list[tuple[Path, str]], SandboxBackendStatus | None, str | None]:
    if not argv or any(not isinstance(a, str) or "\x00" in a for a in argv):
        return [], None, "Sandbox requires non-empty argv of NUL-free strings"
    limit_errors = validate_sandbox_limits(eff_limits)
    if limit_errors:
        return [], None, "Invalid sandbox limits: " + "; ".join(limit_errors)
    mounts, mount_errors = validate_input_mounts(inputs)
    if mount_errors:
        return [], None, "Invalid input mounts: " + "; ".join(mount_errors)
    backend = probe_sandbox_backend(backend_config)
    if not backend.available:
        return [], None, "Sandbox backend unavailable: " + "; ".join(backend.reasons)
    return mounts, backend, None


def run_sandbox(  # noqa: PLR0913
    argv: Sequence[str],
    *,
    limits: SandboxLimits | None = None,
    inputs: Sequence[SandboxInputMount] = (),
    record_enabled: bool = True,
    record_dir: Path | None = None,
    repo_dir: Path | str | None = None,
    admission_dir: Path | None = None,
    aggregate_ceilings: SandboxAggregateCeilings | None = None,
    backend_config: SandboxBackendConfig | None = None,
    raise_on_refusal: bool = False,
) -> SandboxResult:
    """Execute one local CLI command inside kernel-enforced Sandbox isolation."""
    t0 = time.perf_counter()
    started_utc = datetime.now(UTC).isoformat()
    sandbox_id = f"sbx-{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}-{uuid4().hex[:8]}"
    eff_limits = limits or SANDBOX_PROFILES["quick"]
    redacted_cmd = redact_command(argv)
    git_state = (
        capture_git_state_bounded(repo_dir)
        if record_enabled
        else {"status": "omitted", "git_commit": None, "git_dirty": None}
    )

    def _refuse(reason: str) -> SandboxResult:
        res = _refusal_result(
            sandbox_id=sandbox_id,
            redacted_cmd=redacted_cmd,
            limits=eff_limits,
            git_state=git_state,
            reason=reason,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            record_enabled=record_enabled,
            record_dir=record_dir,
            started_utc=started_utc,
        )
        if raise_on_refusal:
            raise SandboxRefusalError(reason)
        return res

    mounts, backend, preflight_err = _preflight_validate(
        argv, eff_limits, inputs, backend_config
    )
    if preflight_err is not None or backend is None:
        return _refuse(preflight_err or "Sandbox preflight failed")

    ledger_root = (
        admission_dir
        if admission_dir is not None
        else Path("/tmp") / f"ai-research-sandbox-admission-{os.getuid()}"
    )
    ledger = SandboxAdmissionLedger(ledger_root, ceilings=aggregate_ceilings)
    admitted, admission_reason = ledger.acquire(sandbox_id, eff_limits)
    if not admitted:
        return _refuse(admission_reason or "Aggregate admission denied")

    unit_name = f"ai-research-{sandbox_id}.service"
    assert backend.bwrap_path is not None
    assert backend.systemctl_path is not None
    bwrap_cmd = _build_bwrap_args(backend.bwrap_path, argv, mounts)
    full_cmd = _build_systemd_command(backend, unit_name, eff_limits, bwrap_cmd)

    try:
        status, returncode, timed_out, stdout, stderr = _execute_systemd_bwrap(
            full_cmd,
            systemctl_path=backend.systemctl_path,
            unit_name=unit_name,
            timeout_sec=eff_limits.timeout_sec,
        )
    finally:
        ledger.release(sandbox_id)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    finished_utc = datetime.now(UTC).isoformat()
    ok = status == "completed" and returncode == 0 and not timed_out
    base = SandboxResult(
        sandbox_id=sandbox_id,
        run_mode=RunMode.SANDBOX.value,
        status=status,
        ok=ok,
        command_executed=True,
        returncode=returncode,
        timed_out=timed_out,
        elapsed_ms=elapsed_ms,
        command_redacted=redacted_cmd,
        limits=eff_limits.to_dict(),
        git_state=git_state,
        stdout=stdout,
        stderr=stderr,
    )
    if not record_enabled or record_dir is None:
        return base

    written, rel_path, warn = _write_best_effort_record(
        record_dir, sandbox_id, base, started_utc, finished_utc
    )
    return replace(
        base,
        record_written=written,
        results_path=rel_path,
        record_warning=warn,
    )


def _percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    idx = (len(ordered) - 1) * q
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


@dataclass(frozen=True)
class OverheadMeasurementReport:
    """Same-conditions record on/off timing report with cold/warm separation."""

    ok: bool
    refused: bool
    refusal_reason: str | None
    warm_samples_per_mode: int
    cold_samples_per_mode: int
    predeclared_target_median_overhead_ms: float
    meets_target: bool
    cold_record_off_ms: list[float] = field(default_factory=list)
    cold_record_on_ms: list[float] = field(default_factory=list)
    warm_record_off_median_ms: float | None = None
    warm_record_off_p95_ms: float | None = None
    warm_record_on_median_ms: float | None = None
    warm_record_on_p95_ms: float | None = None
    median_overhead_ms: float | None = None
    p95_overhead_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "refused": self.refused,
            "refusal_reason": self.refusal_reason,
            "warm_samples_per_mode": self.warm_samples_per_mode,
            "cold_samples_per_mode": self.cold_samples_per_mode,
            "predeclared_target_median_overhead_ms": (
                self.predeclared_target_median_overhead_ms
            ),
            "meets_target": self.meets_target,
            "cold_record_off_ms": [round(x, 3) for x in self.cold_record_off_ms],
            "cold_record_on_ms": [round(x, 3) for x in self.cold_record_on_ms],
            "warm_record_off_median_ms": (
                round(self.warm_record_off_median_ms, 3)
                if self.warm_record_off_median_ms is not None
                else None
            ),
            "warm_record_off_p95_ms": (
                round(self.warm_record_off_p95_ms, 3)
                if self.warm_record_off_p95_ms is not None
                else None
            ),
            "warm_record_on_median_ms": (
                round(self.warm_record_on_median_ms, 3)
                if self.warm_record_on_median_ms is not None
                else None
            ),
            "warm_record_on_p95_ms": (
                round(self.warm_record_on_p95_ms, 3)
                if self.warm_record_on_p95_ms is not None
                else None
            ),
            "median_overhead_ms": (
                round(self.median_overhead_ms, 3)
                if self.median_overhead_ms is not None
                else None
            ),
            "p95_overhead_ms": (
                round(self.p95_overhead_ms, 3)
                if self.p95_overhead_ms is not None
                else None
            ),
        }


def measure_sandbox_overhead(  # noqa: PLR0913
    argv: Sequence[str],
    *,
    record_dir: Path,
    admission_dir: Path,
    limits: SandboxLimits | None = None,
    cold_samples: int = 1,
    warm_samples: int = 5,
    target_median_overhead_ms: float = 50.0,
    backend_config: SandboxBackendConfig | None = None,
) -> OverheadMeasurementReport:
    """Measure record on vs off under identical launch + isolation + payload."""
    backend = probe_sandbox_backend(backend_config)
    if not backend.available:
        return OverheadMeasurementReport(
            ok=False,
            refused=True,
            refusal_reason="; ".join(backend.reasons),
            warm_samples_per_mode=warm_samples,
            cold_samples_per_mode=cold_samples,
            predeclared_target_median_overhead_ms=target_median_overhead_ms,
            meets_target=False,
        )

    eff_limits = limits or SandboxLimits(
        profile="quick",
        cpu_cores=1.0,
        memory_mib=256,
        pids=32,
        timeout_sec=15.0,
        scratch_mib=16,
        scratch_inodes=256,
    )

    def _run_once(rec: bool) -> SandboxResult:
        return run_sandbox(
            argv,
            limits=eff_limits,
            record_enabled=rec,
            record_dir=record_dir if rec else None,
            admission_dir=admission_dir,
            backend_config=backend_config,
        )

    cold_off: list[float] = []
    cold_on: list[float] = []
    for _ in range(cold_samples):
        r_off = _run_once(False)
        if not r_off.ok:
            return OverheadMeasurementReport(
                ok=False,
                refused=(r_off.status == "refused"),
                refusal_reason=r_off.refusal_reason
                or f"cold off failed: {r_off.status}",
                warm_samples_per_mode=warm_samples,
                cold_samples_per_mode=cold_samples,
                predeclared_target_median_overhead_ms=target_median_overhead_ms,
                meets_target=False,
            )
        cold_off.append(r_off.elapsed_ms)

        r_on = _run_once(True)
        if not r_on.ok:
            return OverheadMeasurementReport(
                ok=False,
                refused=(r_on.status == "refused"),
                refusal_reason=r_on.refusal_reason or f"cold on failed: {r_on.status}",
                warm_samples_per_mode=warm_samples,
                cold_samples_per_mode=cold_samples,
                predeclared_target_median_overhead_ms=target_median_overhead_ms,
                meets_target=False,
            )
        cold_on.append(r_on.elapsed_ms)

    warm_off: list[float] = []
    warm_on: list[float] = []
    for idx in range(warm_samples):
        order = (False, True) if idx % 2 == 0 else (True, False)
        for rec in order:
            res = _run_once(rec)
            if not res.ok:
                return OverheadMeasurementReport(
                    ok=False,
                    refused=(res.status == "refused"),
                    refusal_reason=res.refusal_reason or f"warm failed: {res.status}",
                    warm_samples_per_mode=warm_samples,
                    cold_samples_per_mode=cold_samples,
                    predeclared_target_median_overhead_ms=target_median_overhead_ms,
                    meets_target=False,
                )
            (warm_on if rec else warm_off).append(res.elapsed_ms)

    off_med = _percentile(warm_off, 0.5)
    off_p95 = _percentile(warm_off, 0.95)
    on_med = _percentile(warm_on, 0.5)
    on_p95 = _percentile(warm_on, 0.95)
    med_diff = on_med - off_med
    p95_diff = on_p95 - off_p95

    return OverheadMeasurementReport(
        ok=True,
        refused=False,
        refusal_reason=None,
        warm_samples_per_mode=warm_samples,
        cold_samples_per_mode=cold_samples,
        predeclared_target_median_overhead_ms=target_median_overhead_ms,
        meets_target=(med_diff <= target_median_overhead_ms),
        cold_record_off_ms=cold_off,
        cold_record_on_ms=cold_on,
        warm_record_off_median_ms=off_med,
        warm_record_off_p95_ms=off_p95,
        warm_record_on_median_ms=on_med,
        warm_record_on_p95_ms=on_p95,
        median_overhead_ms=med_diff,
        p95_overhead_ms=p95_diff,
    )
