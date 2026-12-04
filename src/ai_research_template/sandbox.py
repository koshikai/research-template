"""Kernel-backed isolated Sandbox runner with fail-closed limits and redaction.

Security & resource boundary summary:
- Launches arbitrary single local CLI argv inside ``systemd-run --user`` transient
  cgroup v2 service (``--expand-environment=no``) + ``bwrap`` namespaces (user, pid,
  net, ipc, uts, cgroup) with ``--disable-userns``, ``--die-with-parent``,
  ``--new-session``, ``--clearenv``, and ``--remount-ro /``.
- Allowlisted minimal read-only OS runtime (``/usr/bin``, ``/usr/lib``, optional
  ``/usr/lib64`` + symlinks; excludes ``/usr/local``, ``/etc``, ``/home``, ``/run``,
  ``/mnt``, ``/var``).
- Explicit nonsecret regular non-symlink input files only (no bind-mounted host
  directories, sockets, FIFOs, or devices).
- Kernel-enforced limits across all descendants:
  ``CPUQuota``, ``MemoryMax``, ``MemorySwapMax=0``, ``TasksMax``, ``RuntimeMaxSec``,
  ``TemporaryFileSystem=/dev/shm:size=...,nr_inodes=...`` (single accounted writable
  scratch FS bound to ``/work`` and ``/tmp`` without clobbering host ``/tmp`` inputs),
  ``RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK``,
  ``LockPersonality=yes``, ``RestrictRealtime=yes``,
  ``SystemCallArchitectures=native``, ``KillMode=control-group``, ``OOMPolicy=kill``,
  ``SendSIGKILL=yes``.
- Trusted pre-exec backend check verifies effective per-unit cgroup limits, bounded
  tmpfs, read-only root, network isolation, and address-family seccomp filter before
  executing any user payload. Fails closed (``command_executed=False``) on setup or
  backend failure; never falls back to naked subprocess.
- Bounded concurrent supervisor drain caps host stdout/stderr memory at 64 KiB.
- Shared per-user aggregate admission ledger (non-symlink, same-UID, mode 0700)
  confirms transient unit inactivity/descendant termination before releasing capacity.
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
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
SCRATCH_HOST_MOUNTPOINT = "/dev/shm"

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

_LIVE_VERIFY_CACHE: dict[tuple[str, str, str, str], tuple[bool, str | None]] = {}
_LIVE_VERIFY_LOCK = threading.Lock()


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
    """Explicit nonsecret regular-file read-only mount at ``/inputs/<name>``."""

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
    live_verified: bool = False
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "bwrap_path": self.bwrap_path,
            "systemd_run_path": self.systemd_run_path,
            "systemctl_path": self.systemctl_path,
            "cgroup_v2": self.cgroup_v2,
            "systemd_user_ready": self.systemd_user_ready,
            "live_verified": self.live_verified,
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
    unit_name: str | None = None
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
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
            "unit_name": self.unit_name,
            "status": self.status,
            "ok": self.ok,
            "command_executed": self.command_executed,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
            "command": dict(self.command_redacted),
            "limits": dict(self.limits),
            "git_state": dict(self.git_state),
            "refusal_reason": self.refusal_reason,
            "results_path": self.results_path,
        }


def default_admission_dir() -> Path:
    """Return the single trusted per-user shared aggregate admission directory."""
    return Path("/tmp") / f"ai-research-sandbox-admission-{os.getuid()}"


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
    """Validate explicit nonsecret regular non-symlink input files only.

    Directories, symlinks, sockets, FIFOs, and device nodes are refused to prevent
    hiding sockets or credentials inside a bind-mounted tree.
    """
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
        try:
            st = os.lstat(raw_path)
        except OSError:
            errors.append(f"Input mount does not exist: {raw_path}")
            continue
        if stat.S_ISLNK(st.st_mode):
            errors.append(f"Symlink input mount is not allowed: {raw_path}")
            continue
        if not stat.S_ISREG(st.st_mode):
            errors.append(
                f"Only regular files may be mounted (no dirs/sockets/devices): "
                f"{raw_path}"
            )
            continue

        canonical = raw_path.resolve()
        if str(canonical).startswith(SCRATCH_HOST_MOUNTPOINT + "/"):
            errors.append(
                f"Input path conflicts with scratch mountpoint "
                f"{SCRATCH_HOST_MOUNTPOINT}: {canonical}"
            )
            continue
        if (
            any(
                str(canonical) == root or str(canonical).startswith(root + "/")
                for root in (FORBIDDEN_MOUNT_ROOTS - {"/"})
            )
            or canonical == home_resolved
        ):
            errors.append(f"System/broad host path cannot be mounted: {canonical}")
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


def _build_bwrap_args(
    bwrap_path: str,
    argv: Sequence[str],
    mounts: Sequence[tuple[Path, str]],
) -> list[str]:
    """Build minimal allowlisted OS runtime + remount-ro / + single scratch FS."""
    cmd: list[str] = [
        bwrap_path,
        "--dir",
        "/usr",
        "--ro-bind",
        "/usr/bin",
        "/usr/bin",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
    ]
    if Path("/usr/lib64").is_dir() and not Path("/usr/lib64").is_symlink():
        cmd.extend(["--ro-bind", "/usr/lib64", "/usr/lib64"])

    for sys_link, default_target in (
        ("/bin", "usr/bin"),
        ("/lib", "usr/lib"),
        ("/lib64", "usr/lib64"),
    ):
        p = Path(sys_link)
        if p.is_symlink():
            cmd.extend(["--symlink", os.readlink(p), sys_link])
        elif p.is_dir():
            cmd.extend(["--ro-bind", sys_link, sys_link])
        else:
            cmd.extend(["--symlink", default_target, sys_link])

    # Single kernel-enforced scratch tmpfs (mounted at /dev/shm by systemd-run)
    # bound to both /work and /tmp so total scratch bytes & inodes are accounted once
    # and host /tmp remains visible for explicit input mounts.
    cmd.extend(
        [
            "--bind",
            SCRATCH_HOST_MOUNTPOINT,
            "/work",
            "--bind",
            SCRATCH_HOST_MOUNTPOINT,
            "/tmp",
        ]
    )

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
            "--remount-ro",
            "/",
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
    tmpfs_spec = (
        f"{SCRATCH_HOST_MOUNTPOINT}:size={limits.scratch_mib}M,"
        f"nr_inodes={limits.scratch_inodes}"
    )
    return [
        backend.systemd_run_path,
        "--user",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        "--expand-environment=no",
        f"--unit={unit_name}",
        f"--property=CPUQuota={cpu_pct}%",
        f"--property=MemoryMax={limits.memory_mib}M",
        "--property=MemorySwapMax=0",
        f"--property=TasksMax={limits.pids}",
        f"--property=RuntimeMaxSec={runtime_max}",
        f"--property=TemporaryFileSystem={tmpfs_spec}",
        "--property=RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK",
        "--property=LockPersonality=yes",
        "--property=RestrictRealtime=yes",
        "--property=SystemCallArchitectures=native",
        "--property=KillMode=control-group",
        "--property=SendSIGKILL=yes",
        "--property=TimeoutStopSec=3",
        "--property=OOMPolicy=kill",
        "--",
        *bwrap_cmd,
    ]


def _verify_live_backend(backend: SandboxBackendStatus) -> tuple[bool, str | None]:
    """Trusted pre-exec verification of effective cgroup limits, tmpfs, net, filter."""
    assert backend.bwrap_path is not None
    assert backend.systemd_run_path is not None
    assert backend.systemctl_path is not None
    cache_key = (
        backend.bwrap_path,
        backend.systemd_run_path,
        backend.systemctl_path,
        str(SCRATCH_HOST_MOUNTPOINT),
    )
    with _LIVE_VERIFY_LOCK:
        cached = _LIVE_VERIFY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    probe_limits = SandboxLimits(
        profile="quick",
        cpu_cores=0.5,
        memory_mib=128,
        pids=16,
        timeout_sec=5.0,
        scratch_mib=2,
        scratch_inodes=64,
    )
    unit_name = f"ai-research-probe-{uuid4().hex[:8]}.service"
    # Verify inside the transient unit (before payload) that:
    # 1. /work is bounded tmpfs (bytes <= 2MiB, inodes <= 64)
    # 2. / is read-only (writing /probe_ro fails)
    # 3. /usr/local is not mounted
    # 4. /proc/net/route has no routes (isolated netns)
    # 5. AF_VSOCK (40) is blocked with EAFNOSUPPORT
    probe_code = (
        "import errno, os, pathlib, socket, sys\n"
        "st = os.statvfs('/work')\n"
        "assert st.f_blocks * st.f_frsize <= 2 * 1024 * 1024 + 65536\n"
        "assert 16 <= st.f_files <= 64\n"
        "assert not pathlib.Path('/usr/local').exists()\n"
        "try:\n"
        "    open('/ro_check', 'w').close()\n"
        "    sys.exit(21)\n"
        "except OSError:\n"
        "    pass\n"
        "route_lines = pathlib.Path('/proc/net/route').read_text().splitlines()[1:]\n"
        "routes = [ln for ln in route_lines if ln.strip()]\n"
        "assert len(routes) == 0\n"
        "try:\n"
        "    s = socket.socket(40, socket.SOCK_STREAM)\n"
        "    s.close()\n"
        "    sys.exit(22)\n"
        "except OSError as e:\n"
        "    assert e.errno == errno.EAFNOSUPPORT\n"
        "print('LIVE_PROBE_OK')\n"
    )
    bwrap_cmd = _build_bwrap_args(
        backend.bwrap_path, ["/usr/bin/python3", "-c", probe_code], ()
    )
    full_cmd = _build_systemd_command(backend, unit_name, probe_limits, bwrap_cmd)
    try:
        res = subprocess.run(
            full_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=6.0,
            close_fds=True,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        _force_stop_unit(backend.systemctl_path, unit_name)
        return False, f"Trusted pre-exec sandbox probe failed: {exc}"
    finally:
        _force_stop_unit(backend.systemctl_path, unit_name)

    if res.returncode != 0 or "LIVE_PROBE_OK" not in res.stdout:
        err_snip = (res.stderr or "").strip()[:200]
        return (
            False,
            f"Trusted pre-exec sandbox probe failed (rc={res.returncode}): {err_snip}",
        )

    with _LIVE_VERIFY_LOCK:
        _LIVE_VERIFY_CACHE[cache_key] = (True, None)
    return True, None


def probe_sandbox_backend(
    config: SandboxBackendConfig | None = None,
    *,
    verify_live: bool = False,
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
            live_verified=False,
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

    base_status = SandboxBackendStatus(
        available=not reasons,
        bwrap_path=bwrap,
        systemd_run_path=systemd_run,
        systemctl_path=systemctl,
        cgroup_v2=cgroup_v2,
        systemd_user_ready=systemd_user_ready,
        live_verified=False,
        reasons=reasons,
    )
    if not base_status.available or not verify_live:
        return base_status

    live_ok, live_err = _verify_live_backend(base_status)
    if not live_ok:
        return replace(
            base_status,
            available=False,
            live_verified=False,
            reasons=[*base_status.reasons, live_err or "live verification failed"],
        )
    return replace(base_status, live_verified=True)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


def _validate_trusted_admission_dir(ledger_dir: Path) -> str | None:
    """Fail-closed validation of per-user admission directory ownership & safety."""
    if ledger_dir.is_symlink():
        return f"Admission directory must not be a symlink: {ledger_dir}"
    if ledger_dir.exists():
        try:
            st = os.lstat(ledger_dir)
        except OSError as exc:
            return f"Cannot stat admission directory {ledger_dir}: {exc}"
        if not stat.S_ISDIR(st.st_mode):
            return f"Admission path is not a directory: {ledger_dir}"
        if st.st_uid != os.getuid():
            return f"Admission directory owned by untrusted uid {st.st_uid}"
    return None


class SandboxAdmissionLedger:
    """File-locked shared per-user aggregate concurrency & resource admission ledger."""

    def __init__(
        self,
        ledger_dir: Path | None = None,
        ceilings: SandboxAggregateCeilings | None = None,
    ) -> None:
        self._dir = ledger_dir if ledger_dir is not None else default_admission_dir()
        self._ceilings = ceilings or SandboxAggregateCeilings()
        self._lock_path = self._dir / ".sandbox-admission.lock"
        self._state_path = self._dir / "active_runs.json"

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

    def _check_ceilings(
        self, active: dict[str, dict[str, Any]], limits: SandboxLimits
    ) -> str | None:
        used_runs = len(active)
        used_cpu = sum(float(v.get("cpu_cores", 0.0)) for v in active.values())
        used_mem = sum(int(v.get("memory_mib", 0)) for v in active.values())
        used_scratch = sum(int(v.get("scratch_mib", 0)) for v in active.values())
        c = self._ceilings
        if used_runs + 1 > c.max_concurrent_runs:
            return (
                f"Aggregate concurrent sandbox limit exceeded "
                f"({used_runs}/{c.max_concurrent_runs})"
            )
        if used_cpu + limits.cpu_cores > c.max_cpu_cores + 1e-9:
            return (
                f"Aggregate CPU ceiling exceeded "
                f"({used_cpu + limits.cpu_cores:.1f} > {c.max_cpu_cores:.1f})"
            )
        if used_mem + limits.memory_mib > c.max_memory_mib:
            return (
                f"Aggregate RAM ceiling exceeded "
                f"({used_mem + limits.memory_mib} > {c.max_memory_mib} MiB)"
            )
        if used_scratch + limits.scratch_mib > c.max_scratch_mib:
            return (
                f"Aggregate scratch ceiling exceeded "
                f"({used_scratch + limits.scratch_mib} > {c.max_scratch_mib} MiB)"
            )
        return None

    def acquire(
        self, sandbox_id: str, limits: SandboxLimits
    ) -> tuple[bool, str | None]:
        """Atomically admit a Sandbox run if aggregate ceilings allow it."""
        dir_err = _validate_trusted_admission_dir(self._dir)
        if dir_err is not None:
            return False, dir_err
        try:
            self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self._dir, 0o700)
        except OSError as exc:
            return False, f"Cannot prepare trusted admission directory: {exc}"

        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            ceiling_err = self._check_ceilings(active, limits)
            if ceiling_err is not None:
                return False, ceiling_err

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
        if not self._dir.exists() or self._dir.is_symlink():
            return
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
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


def inspect_unit_state(systemctl_path: str, unit_name: str) -> dict[str, str]:
    """Read ActiveState, SubState, and TasksCurrent for a named transient unit."""
    try:
        res = subprocess.run(
            [
                systemctl_path,
                "--user",
                "show",
                "--property=ActiveState,SubState,TasksCurrent",
                unit_name,
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {
            "ActiveState": "unknown",
            "SubState": "unknown",
            "TasksCurrent": "unknown",
        }
    out: dict[str, str] = {}
    for line in res.stdout.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k.strip()] = v.strip()
    return out


def _force_stop_unit(systemctl_path: str, unit_name: str) -> bool:
    """Terminate transient unit cgroup and confirm inactivity before releasing slot."""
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

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        info = inspect_unit_state(systemctl_path, unit_name)
        active_state = info.get("ActiveState", "inactive")
        tasks = info.get("TasksCurrent", "0")
        if active_state in {"inactive", "failed"} and tasks in {
            "0",
            "[not set]",
            "18446744073709551615",
            "",
        }:
            return True
        time.sleep(0.05)
    return False


def _drain_stream_bounded(
    stream: IO[bytes] | None,
    cap_bytes: int,
    out_chunks: list[bytes],
    trunc_flag: list[bool],
) -> None:
    """Drain a pipe without unbounded host memory growth; discard past cap_bytes."""
    if stream is None:
        return
    kept = 0
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            remaining = cap_bytes - kept
            if remaining > 0:
                take = chunk[:remaining]
                out_chunks.append(take)
                kept += len(take)
                if len(take) < len(chunk):
                    trunc_flag[0] = True
            else:
                trunc_flag[0] = True
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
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
) -> tuple[str, int | None, bool, bool, str, str, bool, bool]:
    """Run bounded-drain systemd+bwrap unit and confirm cgroup termination."""
    timed_out = False
    returncode: int | None = None
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_trunc = [False]
    err_trunc = [False]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
    )
    t_out = threading.Thread(
        target=_drain_stream_bounded,
        args=(proc.stdout, MAX_OUTPUT_CAPTURE_BYTES, out_chunks, out_trunc),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_stream_bounded,
        args=(proc.stderr, MAX_OUTPUT_CAPTURE_BYTES, err_chunks, err_trunc),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    try:
        returncode = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        _force_stop_unit(systemctl_path, unit_name)
        proc.kill()
        try:
            returncode = proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            returncode = None
    finally:
        _force_stop_unit(systemctl_path, unit_name)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(err_chunks).decode("utf-8", errors="replace")

    # Detect bwrap setup failure BEFORE payload exec (e.g. failed bind mount)
    setup_failed = (not timed_out) and (returncode != 0) and stderr.startswith("bwrap:")
    command_executed = not setup_failed

    if setup_failed:
        status = "refused"
    elif timed_out:
        status = "timed_out"
    elif returncode == 0:
        status = "completed"
    elif returncode in {137, -9}:
        status = "resource_exhausted"
    elif returncode is None:
        status = "unknown"
    else:
        status = "failed"
    return (
        status,
        returncode,
        timed_out,
        command_executed,
        stdout,
        stderr,
        out_trunc[0],
        err_trunc[0],
    )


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
    backend = probe_sandbox_backend(backend_config, verify_live=True)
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

    ledger = SandboxAdmissionLedger(
        admission_dir if admission_dir is not None else default_admission_dir(),
        ceilings=aggregate_ceilings,
    )
    admitted, admission_reason = ledger.acquire(sandbox_id, eff_limits)
    if not admitted:
        return _refuse(admission_reason or "Aggregate admission denied")

    unit_name = f"ai-research-{sandbox_id}.service"
    assert backend.bwrap_path is not None
    assert backend.systemctl_path is not None
    bwrap_cmd = _build_bwrap_args(backend.bwrap_path, argv, mounts)
    full_cmd = _build_systemd_command(backend, unit_name, eff_limits, bwrap_cmd)

    try:
        (
            status,
            returncode,
            timed_out,
            command_executed,
            stdout,
            stderr,
            out_trunc,
            err_trunc,
        ) = _execute_systemd_bwrap(
            full_cmd,
            systemctl_path=backend.systemctl_path,
            unit_name=unit_name,
            timeout_sec=eff_limits.timeout_sec,
        )
    finally:
        ledger.release(sandbox_id)

    refusal_reason = (
        f"Sandbox setup failed before payload execution: {stderr.strip()[:200]}"
        if not command_executed
        else None
    )
    finished_utc = datetime.now(UTC).isoformat()
    ok = (
        command_executed and status == "completed" and returncode == 0 and not timed_out
    )
    base = SandboxResult(
        sandbox_id=sandbox_id,
        run_mode=RunMode.SANDBOX.value,
        status=status,
        ok=ok,
        command_executed=command_executed,
        returncode=returncode,
        timed_out=timed_out,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        command_redacted=redacted_cmd,
        limits=eff_limits.to_dict(),
        git_state=git_state,
        unit_name=unit_name,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=out_trunc,
        stderr_truncated=err_trunc,
        refusal_reason=refusal_reason,
    )
    if not record_enabled or record_dir is None:
        return base

    written, rel_path, warn = _write_best_effort_record(
        record_dir, sandbox_id, base, started_utc, finished_utc
    )
    total_ms = (time.perf_counter() - t0) * 1000.0
    return replace(
        base,
        elapsed_ms=total_ms,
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
    """Same-conditions end-to-end record on/off timing (includes record write cost)."""

    ok: bool
    refused: bool
    refusal_reason: str | None
    warm_samples_per_mode: int
    cold_samples_per_mode: int
    predeclared_target_median_overhead_ms: float
    meets_target: bool
    measurement_scope: str = "outer_wall_clock_including_full_record_write"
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
            "measurement_scope": self.measurement_scope,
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
    admission_dir: Path | None = None,
    limits: SandboxLimits | None = None,
    cold_samples: int = 1,
    warm_samples: int = 5,
    target_median_overhead_ms: float = 50.0,
    backend_config: SandboxBackendConfig | None = None,
) -> OverheadMeasurementReport:
    """Measure outer end-to-end record on vs off under identical launch + isolation."""
    backend = probe_sandbox_backend(backend_config, verify_live=True)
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

    def _run_timed(rec: bool) -> tuple[SandboxResult, float]:
        start = time.perf_counter()
        res = run_sandbox(
            argv,
            limits=eff_limits,
            record_enabled=rec,
            record_dir=record_dir if rec else None,
            admission_dir=admission_dir,
            backend_config=backend_config,
        )
        outer_ms = (time.perf_counter() - start) * 1000.0
        return res, outer_ms

    cold_off: list[float] = []
    cold_on: list[float] = []
    for _ in range(cold_samples):
        r_off, ms_off = _run_timed(False)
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
        cold_off.append(ms_off)

        r_on, ms_on = _run_timed(True)
        if not r_on.ok or not r_on.record_written:
            return OverheadMeasurementReport(
                ok=False,
                refused=(r_on.status == "refused"),
                refusal_reason=r_on.refusal_reason or f"cold on failed: {r_on.status}",
                warm_samples_per_mode=warm_samples,
                cold_samples_per_mode=cold_samples,
                predeclared_target_median_overhead_ms=target_median_overhead_ms,
                meets_target=False,
            )
        cold_on.append(ms_on)

    warm_off: list[float] = []
    warm_on: list[float] = []
    for idx in range(warm_samples):
        order = (False, True) if idx % 2 == 0 else (True, False)
        for rec in order:
            res, outer_ms = _run_timed(rec)
            if not res.ok or (rec and not res.record_written):
                return OverheadMeasurementReport(
                    ok=False,
                    refused=(res.status == "refused"),
                    refusal_reason=res.refusal_reason or f"warm failed: {res.status}",
                    warm_samples_per_mode=warm_samples,
                    cold_samples_per_mode=cold_samples,
                    predeclared_target_median_overhead_ms=target_median_overhead_ms,
                    meets_target=False,
                )
            (warm_on if rec else warm_off).append(outer_ms)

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
