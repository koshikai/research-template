"""Kernel-backed isolated Sandbox runner with fail-closed limits and redaction.

Security & resource boundary summary:
- Launches a single local CLI argv inside ``systemd-run --user`` transient
  cgroup v2 service (``--expand-environment=no``) + ``bwrap`` namespaces (user, pid,
  net, ipc, uts, cgroup) with ``--disable-userns``, ``--die-with-parent``,
  ``--new-session``, ``--clearenv``, and ``--remount-ro /``.
- Allowlisted minimal read-only OS runtime (``/usr/bin``, ``/usr/lib``, optional
  ``/usr/lib64`` + symlinks; excludes ``/usr/local``, ``/etc``, ``/home``, ``/run``,
  ``/mnt``, ``/var``).
- Omits ``bwrap --dev /dev`` (which creates an unconstrained tmpfs); ``/dev`` is a
  read-only directory on ``/`` exposing only validated individual safe character
  device nodes (``/dev/null``, ``/dev/zero``, ``/dev/urandom``) plus stdio symlinks
  and ``/dev/shm`` bound to the same bounded scratch tmpfs as ``/work`` and ``/tmp``.
- Explicit nonsecret regular non-symlink input files only (no bind-mounted host
  directories, sockets, FIFOs, or devices).
- Kernel-enforced limits across all descendants:
  ``CPUQuota``, ``MemoryMax``, ``MemorySwapMax=0``, ``TasksMax``, ``RuntimeMaxSec``,
  ``TemporaryFileSystem=/dev/shm:size=...,nr_inodes=...`` (single accounted writable
  scratch FS bound to ``/work``, ``/tmp``, and ``/dev/shm`` without clobbering host
  ``/tmp`` inputs), ``RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK``,
  ``LockPersonality=yes``, ``RestrictRealtime=yes``,
  ``SystemCallArchitectures=native``, ``KillMode=control-group``, ``OOMPolicy=kill``,
  ``SendSIGKILL=yes``.
- Trusted pre-exec backend probe verifies live per-unit kernel cgroup v2 files
  (``cpu.max``, ``memory.max``, ``memory.swap.max``, ``pids.max``), systemd unit
  properties (``RuntimeMaxUSec``, ``KillMode``, ``OOMPolicy``), bounded scratch
  tmpfs, minimal read-only ``/dev`` and ``/``, ``/proc/self/mountinfo`` rw allowlist,
  network isolation, and address-family seccomp filter.
- Per-run pre-exec wrapper validates actual unit cgroup v2 files and bounded
  ``/dev/shm`` tmpfs before invoking ``bwrap``, and emits a per-run positive start
  marker right before ``exec`` of the payload (closing the marker FD before payload
  execution). Fails closed (``command_executed=False``) on setup/cgroup/systemd
  failure and marks ``unknown`` when outcome is uncertain.
- Bounded concurrent supervisor drain caps host stdout/stderr memory at 64 KiB.
- Shared per-user aggregate admission ledger (non-symlink, same-UID, mode 0700)
  records unit identity before launch, refuses on malformed state or lock failures,
  prunes stale supervisors only after verified named unit/cgroup inactivity, and
  retains reservations whenever unit stop/cgroup absence is unconfirmed.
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
from collections.abc import Callable, Sequence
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
MAX_RECORD_BYTES = 16384
MAX_RECORD_FILES_PER_DIR = 256
MAX_LEDGER_ENTRIES = 64
MAX_LEDGER_FILE_BYTES = 65536
SCRATCH_HOST_MOUNTPOINT = "/dev/shm"
MINIMAL_SAFE_DEVICES: tuple[str, ...] = ("/dev/null", "/dev/zero", "/dev/urandom")
ALLOWED_RW_MOUNTPOINTS: frozenset[str] = frozenset(
    {"/work", "/tmp", "/dev/shm", "/proc", *MINIMAL_SAFE_DEVICES}
)
EXCLUDED_DEVICE_PATHS: tuple[str, ...] = (
    "/dev/tty",
    "/dev/ptmx",
    "/dev/pts",
    "/dev/kmsg",
    "/dev/mem",
)

_OUTER_PREEXEC_SCRIPT = (
    "set -eu\n"
    'marker="$1"; exp_cpu_pct="$2"; exp_mem="$3"; exp_pids="$4"; '
    'exp_scratch_k="$5"; exp_inodes="$6"; nonce="$7"; '
    'systemctl_bin="$8"; unit_name="$9"\n'
    "shift 9\n"
    'cg_path=""\n'
    "while IFS= read -r line; do\n"
    '  case "$line" in 0::*) cg_path="${line#0::}" ;; esac\n'
    "done < /proc/self/cgroup\n"
    'if [ -z "$cg_path" ]; then\n'
    '  printf \'CGROUP_FAIL:%s:missing_cgroup_path\\n\' "$nonce" > "$marker"\n'
    "  exit 97\n"
    "fi\n"
    'case "$cg_path" in\n'
    '  /*"/$unit_name") ;;\n'
    '  *) printf \'CGROUP_FAIL:%s:unexpected_cgroup_leaf\\n\' "$nonce" > "$marker"; '
    "exit 97 ;;\n"
    "esac\n"
    'mgr_load=""; mgr_cg=""\n'
    'if mgr_out="$("$systemctl_bin" --user show '
    '--property=LoadState,ControlGroup "$unit_name" 2>/dev/null)"; then\n'
    "  while IFS='=' read -r mk mv; do\n"
    '    case "$mk" in\n'
    '      LoadState) mgr_load="$mv" ;;\n'
    '      ControlGroup) mgr_cg="$mv" ;;\n'
    "    esac\n"
    "  done <<EOF\n"
    "$mgr_out\n"
    "EOF\n"
    "fi\n"
    'if [ "$mgr_load" != "loaded" ] || [ "$mgr_cg" != "$cg_path" ]; then\n'
    '  printf \'CGROUP_FAIL:%s:manager_ack_mismatch\\n\' "$nonce" > "$marker"\n'
    "  exit 97\n"
    "fi\n"
    'printf \'MANAGER_ACK:%s:%s\\n\' "$nonce" "$cg_path" > "$marker"\n'
    'printf \'CGROUP_PATH:%s:%s\\n\' "$nonce" "$cg_path" >> "$marker"\n'
    'cg_dir="/sys/fs/cgroup${cg_path}"\n'
    'if [ ! -r "${cg_dir}/cpu.max" ] || [ ! -r "${cg_dir}/memory.max" ] '
    '|| [ ! -r "${cg_dir}/memory.swap.max" ] || [ ! -r "${cg_dir}/pids.max" ]; then\n'
    '  printf \'CGROUP_FAIL:%s:unreadable_cgroup_files\\n\' "$nonce" >> "$marker"\n'
    "  exit 97\n"
    "fi\n"
    'read -r cpu_quota cpu_period < "${cg_dir}/cpu.max"\n'
    'read -r mem_max < "${cg_dir}/memory.max"\n'
    'read -r swap_max < "${cg_dir}/memory.swap.max"\n'
    'read -r pids_max < "${cg_dir}/pids.max"\n'
    'case "$cpu_quota" in ""|*[!0-9]*) '
    'printf \'CGROUP_FAIL:%s:invalid_cpu_quota=%s\\n\' "$nonce" "$cpu_quota" '
    '>> "$marker"; exit 97 ;; esac\n'
    'case "$cpu_period" in ""|0|*[!0-9]*) '
    'printf \'CGROUP_FAIL:%s:invalid_cpu_period=%s\\n\' "$nonce" "$cpu_period" '
    '>> "$marker"; exit 97 ;; esac\n'
    'if [ "$((cpu_quota * 100))" -ne "$((exp_cpu_pct * cpu_period))" ]; then\n'
    "  printf 'CGROUP_FAIL:%s:cpu_max=%s_%s_expected_pct=%s\\n' "
    '"$nonce" "$cpu_quota" "$cpu_period" "$exp_cpu_pct" >> "$marker"\n'
    "  exit 97\n"
    "fi\n"
    'if [ "$mem_max" != "$exp_mem" ]; then\n'
    "  printf 'CGROUP_FAIL:%s:memory_max=%s_expected=%s\\n' "
    '"$nonce" "$mem_max" "$exp_mem" >> "$marker"\n'
    "  exit 97\n"
    "fi\n"
    'if [ "$swap_max" != "0" ]; then\n'
    "  printf 'CGROUP_FAIL:%s:memory_swap_max=%s_expected=0\\n' "
    '"$nonce" "$swap_max" >> "$marker"\n'
    "  exit 97\n"
    "fi\n"
    'if [ "$pids_max" != "$exp_pids" ]; then\n'
    "  printf 'CGROUP_FAIL:%s:pids_max=%s_expected=%s\\n' "
    '"$nonce" "$pids_max" "$exp_pids" >> "$marker"\n'
    "  exit 97\n"
    "fi\n"
    'shm_line=""\n'
    "while IFS= read -r mline; do\n"
    '  case "$mline" in *" /dev/shm "*) shm_line="$mline" ;; esac\n'
    "done < /proc/self/mountinfo\n"
    'case "$shm_line" in\n'
    '  *" - tmpfs "*) ;;\n'
    '  *) printf \'CGROUP_FAIL:%s:scratch_not_tmpfs\\n\' "$nonce" >> "$marker"; '
    "exit 97 ;;\n"
    "esac\n"
    'super_opts="${shm_line##* }"\n'
    'case ",$super_opts," in\n'
    '  *",size=${exp_scratch_k}k,"*) ;;\n'
    '  *) printf \'CGROUP_FAIL:%s:scratch_size_mismatch\\n\' "$nonce" >> "$marker"; '
    "exit 97 ;;\n"
    "esac\n"
    'case ",$super_opts," in\n'
    '  *",nr_inodes=${exp_inodes},"*) ;;\n'
    '  *) printf \'CGROUP_FAIL:%s:scratch_inodes_mismatch\\n\' "$nonce" >> "$marker"; '
    "exit 97 ;;\n"
    "esac\n"
    'printf \'CGROUP_OK:%s\\n\' "$nonce" >> "$marker"\n'
    'exec 3>>"$marker"\n'
    'exec "$@"\n'
)

_INNER_START_SCRIPT = (
    "set -eu\n"
    'nonce="$1"; exp_scratch_k="$2"; exp_inodes="$3"\n'
    "shift 3\n"
    "root_ro=0\n"
    "scratch_ok=0\n"
    "while IFS=' ' read -r _id _pid _maj _root mp opts rest; do\n"
    '  if [ "$mp" = "/" ]; then\n'
    '    case ",$opts," in *,ro,*) root_ro=1 ;; esac\n'
    "  fi\n"
    '  case ",$opts," in\n'
    "    *,rw,*)\n"
    '      case "$mp" in\n'
    "        /work|/tmp|/dev/shm)\n"
    '          super_opts="${rest##* }"\n'
    '          case "$rest" in *" - tmpfs "*) ;; *) '
    "printf 'MOUNT_FAIL:%s:scratch_not_tmpfs\\n' \"$nonce\" >&3; exit 98 ;; esac\n"
    '          case ",$super_opts," in *",size=${exp_scratch_k}k,"*) ;; *) '
    "printf 'MOUNT_FAIL:%s:scratch_size\\n' \"$nonce\" >&3; exit 98 ;; esac\n"
    '          case ",$super_opts," in *",nr_inodes=${exp_inodes},"*) ;; *) '
    "printf 'MOUNT_FAIL:%s:scratch_inodes\\n' \"$nonce\" >&3; exit 98 ;; esac\n"
    "          scratch_ok=$((scratch_ok + 1))\n"
    "          ;;\n"
    "        /proc|/dev/null|/dev/zero|/dev/urandom) ;;\n"
    "        *)\n"
    "          printf 'MOUNT_FAIL:%s:unexpected_rw_mount\\n' \"$nonce\" >&3\n"
    "          exit 98\n"
    "          ;;\n"
    "      esac\n"
    "      ;;\n"
    "  esac\n"
    "done < /proc/self/mountinfo\n"
    'if [ "$root_ro" -ne 1 ] || [ "$scratch_ok" -ne 3 ]; then\n'
    "  printf 'MOUNT_FAIL:%s:incomplete_mount_check\\n' \"$nonce\" >&3\n"
    "  exit 98\n"
    "fi\n"
    "printf 'STARTED:%s\\n' \"$nonce\" >&3\n"
    "exec 3>&-\n"
    'exec "$@"\n'
)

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


class _AdmissionLedgerError(RuntimeError):
    """Raised on malformed admission state or lock failure (fail-closed)."""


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
    cleanup_status: str = (
        "not_started"  # not_started|confirmed_inactive|unconfirmed_stop|release_failed
    )
    cleanup_error: str | None = None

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
            "cleanup_status": self.cleanup_status,
            "cleanup_error": self.cleanup_error,
            "results_path": self.results_path,
        }


def _persistent_user_state_base() -> Path:
    """Return persistent per-user state base (XDG_STATE_HOME or ~/.local/state)."""
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / "ai-research-template" / "sandbox"
    return Path.home() / ".local" / "state" / "ai-research-template" / "sandbox"


def default_admission_dir() -> Path:
    """Return the persistent trusted per-user shared aggregate admission directory."""
    return _persistent_user_state_base() / "admission"


def default_record_dir() -> Path:
    """Return the persistent trusted per-user bounded minimal Sandbox record dir."""
    return _persistent_user_state_base() / "records"


def _current_boot_id() -> str | None:
    """Read Linux kernel boot_id UUID; returns None if unavailable (fail-closed)."""
    try:
        raw = (
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        )
    except OSError:
        return None
    return raw if len(raw) >= 16 else None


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
    if (
        isinstance(limits.cpu_cores, bool)
        or not isinstance(limits.cpu_cores, (int, float))
        or not math.isfinite(limits.cpu_cores)
        or not (0.1 <= limits.cpu_cores <= MAX_CPU_CORES)
    ):
        errors.append(f"cpu_cores must be finite in [0.1, {MAX_CPU_CORES}]")
    if (
        isinstance(limits.memory_mib, bool)
        or not isinstance(limits.memory_mib, int)
        or not (16 <= limits.memory_mib <= MAX_MEMORY_MIB)
    ):
        errors.append(f"memory_mib must be int in [16, {MAX_MEMORY_MIB}]")
    if (
        isinstance(limits.pids, bool)
        or not isinstance(limits.pids, int)
        or not (4 <= limits.pids <= MAX_PIDS)
    ):
        errors.append(f"pids must be int in [4, {MAX_PIDS}]")
    if (
        isinstance(limits.timeout_sec, bool)
        or not isinstance(limits.timeout_sec, (int, float))
        or not math.isfinite(limits.timeout_sec)
        or not (0.5 <= limits.timeout_sec <= MAX_TIMEOUT_SEC)
    ):
        errors.append(f"timeout_sec must be finite in [0.5, {MAX_TIMEOUT_SEC}]")
    if (
        isinstance(limits.scratch_mib, bool)
        or not isinstance(limits.scratch_mib, int)
        or not (1 <= limits.scratch_mib <= MAX_SCRATCH_MIB)
    ):
        errors.append(f"scratch_mib must be int in [1, {MAX_SCRATCH_MIB}]")
    if (
        isinstance(limits.scratch_inodes, bool)
        or not isinstance(limits.scratch_inodes, int)
        or not (16 <= limits.scratch_inodes <= MAX_SCRATCH_INODES)
    ):
        errors.append(f"scratch_inodes must be int in [16, {MAX_SCRATCH_INODES}]")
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


def _validate_minimal_devices() -> list[str]:
    """Ensure only trusted non-symlink character device nodes are exposed."""
    errors: list[str] = []
    for dev in MINIMAL_SAFE_DEVICES:
        try:
            st = os.lstat(dev)
        except OSError as exc:
            errors.append(f"Required safe device unavailable ({dev}): {exc}")
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISCHR(st.st_mode):
            errors.append(f"Refusing non-character/symlink device node: {dev}")
    return errors


def _build_bwrap_args(
    bwrap_path: str,
    argv: Sequence[str],
    mounts: Sequence[tuple[Path, str]],
    *,
    start_nonce: str | None = None,
    limits: SandboxLimits | None = None,
) -> list[str]:
    """Build minimal allowlisted OS runtime, RO /, minimal /dev, single scratch FS."""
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

    # Omit bwrap --dev /dev (which mounts an unconstrained tmpfs on /dev and /dev/shm).
    # Create /dev on / (remounted RO at end) and mount only validated individual
    # character device nodes plus stdio symlinks.
    cmd.extend(["--dir", "/dev"])
    for dev in MINIMAL_SAFE_DEVICES:
        cmd.extend(["--dev-bind", dev, dev])
    cmd.extend(
        [
            "--symlink",
            "/proc/self/fd",
            "/dev/fd",
            "--symlink",
            "/proc/self/fd/0",
            "/dev/stdin",
            "--symlink",
            "/proc/self/fd/1",
            "/dev/stdout",
            "--symlink",
            "/proc/self/fd/2",
            "/dev/stderr",
        ]
    )

    # Single kernel-enforced scratch tmpfs (mounted at /dev/shm by systemd-run)
    # bound to /work, /tmp, and /dev/shm so total scratch bytes & inodes are accounted
    # once and no extra writable regular-file namespace exists.
    cmd.extend(
        [
            "--bind",
            SCRATCH_HOST_MOUNTPOINT,
            "/work",
            "--bind",
            SCRATCH_HOST_MOUNTPOINT,
            "/tmp",
            "--bind",
            SCRATCH_HOST_MOUNTPOINT,
            "/dev/shm",
        ]
    )

    if mounts:
        cmd.extend(["--dir", "/inputs"])
        for host_path, mount_name in mounts:
            cmd.extend(["--ro-bind", str(host_path), f"/inputs/{mount_name}"])

    inner_argv: list[str]
    if start_nonce is not None and limits is not None:
        inner_argv = [
            "/usr/bin/sh",
            "-c",
            _INNER_START_SCRIPT,
            "_",
            start_nonce,
            str(limits.scratch_mib * 1024),
            str(limits.scratch_inodes),
            *argv,
        ]
    else:
        inner_argv = list(argv)

    cmd.extend(
        [
            "--proc",
            "/proc",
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
            *inner_argv,
        ]
    )
    return cmd


def _build_systemd_command(  # noqa: PLR0913
    backend: SandboxBackendStatus,
    unit_name: str,
    limits: SandboxLimits,
    bwrap_cmd: list[str],
    *,
    marker_path: Path | None = None,
    start_nonce: str | None = None,
) -> list[str]:
    assert backend.systemd_run_path is not None
    cpu_pct = max(10, round(limits.cpu_cores * 100))
    runtime_max = max(1, math.ceil(limits.timeout_sec))
    mem_bytes = limits.memory_mib * 1024 * 1024
    scratch_kib = limits.scratch_mib * 1024
    tmpfs_spec = (
        f"{SCRATCH_HOST_MOUNTPOINT}:size={limits.scratch_mib}M,"
        f"nr_inodes={limits.scratch_inodes}"
    )
    exec_cmd: list[str]
    if marker_path is not None and start_nonce is not None:
        assert backend.systemctl_path is not None
        exec_cmd = [
            "/usr/bin/sh",
            "-c",
            _OUTER_PREEXEC_SCRIPT,
            "_",
            str(marker_path),
            str(cpu_pct),
            str(mem_bytes),
            str(limits.pids),
            str(scratch_kib),
            str(limits.scratch_inodes),
            start_nonce,
            backend.systemctl_path,
            unit_name,
            *bwrap_cmd,
        ]
    else:
        exec_cmd = list(bwrap_cmd)

    return [
        backend.systemd_run_path,
        "--user",
        "--wait",
        "--pipe",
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
        "--property=SystemCallFilter=~io_uring_setup io_uring_enter io_uring_register",
        "--property=LockPersonality=yes",
        "--property=RestrictRealtime=yes",
        "--property=SystemCallArchitectures=native",
        "--property=KillMode=control-group",
        "--property=SendSIGKILL=yes",
        "--property=TimeoutStopSec=3",
        "--property=OOMPolicy=kill",
        "--",
        *exec_cmd,
    ]


def _verify_live_unit_cgroup_limits(  # noqa: PLR0911
    systemctl_path: str,
    unit_name: str,
    limits: SandboxLimits,
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> tuple[bool, str | None]:
    """Verify actual kernel cgroup v2 files & systemd properties on a live unit."""
    info = inspect_unit_state(systemctl_path, unit_name, include_limits=True)
    if "_error" in info:
        return False, f"Cannot inspect live unit properties: {info['_error']}"
    if info.get("ActiveState") != "active":
        return False, f"Live probe unit not active: {info.get('ActiveState')!r}"
    if info.get("KillMode") != "control-group":
        return False, f"Unexpected KillMode: {info.get('KillMode')!r}"
    if info.get("OOMPolicy") != "kill":
        return False, f"Unexpected OOMPolicy: {info.get('OOMPolicy')!r}"

    expected_runtime = f"{max(1, math.ceil(limits.timeout_sec))}s"
    runtime_val = info.get("RuntimeMaxUSec", "")
    if runtime_val != expected_runtime:
        return (
            False,
            f"Unexpected RuntimeMaxUSec={runtime_val!r} "
            f"(expected {expected_runtime!r})",
        )

    cg_rel = info.get("ControlGroup", "")
    if not cg_rel.startswith("/") or ".." in Path(cg_rel).parts:
        return False, f"Invalid live unit ControlGroup: {cg_rel!r}"
    cg_dir = cgroup_root / cg_rel.lstrip("/")

    try:
        cpu_parts = (cg_dir / "cpu.max").read_text(encoding="utf-8").strip().split()
        mem_max = (cg_dir / "memory.max").read_text(encoding="utf-8").strip()
        swap_max = (cg_dir / "memory.swap.max").read_text(encoding="utf-8").strip()
        pids_max = (cg_dir / "pids.max").read_text(encoding="utf-8").strip()
    except OSError as exc:
        return False, f"Cannot read live cgroup v2 files under {cg_dir}: {exc}"

    if len(cpu_parts) != 2 or not (cpu_parts[0].isdigit() and cpu_parts[1].isdigit()):
        return False, f"Invalid cpu.max value: {cpu_parts!r}"
    quota, period = int(cpu_parts[0]), int(cpu_parts[1])
    exp_pct = max(10, round(limits.cpu_cores * 100))
    if period <= 0 or quota * 100 != exp_pct * period:
        return (
            False,
            f"cpu.max mismatch: {quota} {period} (expected {exp_pct}%)",
        )
    exp_mem = str(limits.memory_mib * 1024 * 1024)
    if mem_max != exp_mem:
        return False, f"memory.max mismatch: {mem_max!r} != {exp_mem!r}"
    if swap_max != "0":
        return False, f"memory.swap.max mismatch: {swap_max!r} != '0'"
    if pids_max != str(limits.pids):
        return False, f"pids.max mismatch: {pids_max!r} != {str(limits.pids)!r}"
    return True, None


def _verify_live_backend(  # noqa: PLR0911, PLR0915
    backend: SandboxBackendStatus,
) -> tuple[bool, str | None]:
    """Trusted pre-exec check of live cgroup limits, tmpfs, /dev, /proc, net, filter."""
    assert backend.bwrap_path is not None
    assert backend.systemd_run_path is not None
    assert backend.systemctl_path is not None
    dev_errors = _validate_minimal_devices()
    if dev_errors:
        return False, "; ".join(dev_errors)
    if not Path("/usr/bin/sh").is_file():
        return False, "/usr/bin/sh unavailable for trusted pre-exec wrapper"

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
    allowed_rw_repr = repr(sorted(ALLOWED_RW_MOUNTPOINTS))
    excluded_devs_repr = repr(list(EXCLUDED_DEVICE_PATHS))
    # Verify inside the live transient unit before returning ready:
    # 1. /work, /tmp, /dev/shm share the same bounded tmpfs (<= 2MiB, <= 64 inodes)
    # 2. 1-byte synthetic writes to /, /dev, /proc, /proc/sys fail; 1-byte write to
    #    /dev/shm is visible in /work and /tmp (single shared scratch FS) and unlinked
    # 3. Minimal devices (/dev/null, /dev/zero, /dev/urandom) are char devs; excluded
    #    device paths are absent
    # 4. /proc/self/mountinfo has no unexpected rw mounts
    # 5. /usr/local absent, 0 routes, AF_VSOCK blocked with EAFNOSUPPORT
    # 6. Wait for host to inspect live kernel cgroup v2 files + systemd unit properties
    probe_code = (
        "import errno, os, pathlib, signal, socket, stat, sys\n"
        "signal.alarm(5)\n"
        "devs = set()\n"
        "inos = set()\n"
        "for p in ('/work', '/tmp', '/dev/shm'):\n"
        "    st = os.statvfs(p)\n"
        "    assert st.f_blocks * st.f_frsize <= 2 * 1024 * 1024 + 65536\n"
        "    assert 16 <= st.f_files <= 64\n"
        "    sb = os.stat(p)\n"
        "    devs.add(sb.st_dev)\n"
        "    inos.add(sb.st_ino)\n"
        "assert len(devs) == 1 and len(inos) == 1\n"
        "ro_targets = (\n"
        "    '/ro_check', '/dev/ro_check', '/proc/ro_check',\n"
        "    '/proc/sys/kernel/hostname',\n"
        ")\n"
        "for ro_p in ro_targets:\n"
        "    try:\n"
        "        with open(ro_p, 'wb') as fh:\n"
        "            fh.write(b'x')\n"
        "        sys.exit(21)\n"
        "    except OSError:\n"
        "        pass\n"
        "with open('/dev/shm/.probe_1b', 'wb') as fh:\n"
        "    fh.write(b'x')\n"
        "assert pathlib.Path('/work/.probe_1b').read_bytes() == b'x'\n"
        "assert pathlib.Path('/tmp/.probe_1b').read_bytes() == b'x'\n"
        "os.unlink('/dev/shm/.probe_1b')\n"
        "for d in ('/dev/null', '/dev/zero', '/dev/urandom'):\n"
        "    assert stat.S_ISCHR(os.lstat(d).st_mode)\n"
        f"for ex in {excluded_devs_repr}:\n"
        "    assert not pathlib.Path(ex).exists()\n"
        f"allowed_rw = set({allowed_rw_repr})\n"
        "for ln in pathlib.Path('/proc/self/mountinfo').read_text().splitlines():\n"
        "    parts = ln.split()\n"
        "    if len(parts) >= 6 and 'rw' in parts[5].split(','):\n"
        "        assert parts[4] in allowed_rw, f'unexpected rw mount: {parts[4]}'\n"
        "assert not pathlib.Path('/usr/local').exists()\n"
        "route_lines = pathlib.Path('/proc/net/route').read_text().splitlines()[1:]\n"
        "routes = [ln for ln in route_lines if ln.strip()]\n"
        "assert len(routes) == 0\n"
        "try:\n"
        "    s = socket.socket(40, socket.SOCK_STREAM)\n"
        "    s.close()\n"
        "    sys.exit(22)\n"
        "except OSError as e:\n"
        "    assert e.errno == errno.EAFNOSUPPORT\n"
        "print('PROBE_READY', flush=True)\n"
        "sys.stdin.read(1)\n"
        "print('LIVE_PROBE_OK', flush=True)\n"
    )
    bwrap_cmd = _build_bwrap_args(
        backend.bwrap_path, ["/usr/bin/python3", "-c", probe_code], ()
    )
    full_cmd = _build_systemd_command(backend, unit_name, probe_limits, bwrap_cmd)
    proc: subprocess.Popen[str] | None = None
    cg_ok = False
    cg_err: str | None = None
    stdout_text = ""
    stderr_text = ""
    try:
        proc = subprocess.Popen(
            full_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            close_fds=True,
        )
        assert proc.stdout is not None and proc.stdin is not None
        ready_line = ""
        deadline = time.monotonic() + 5.0
        ready_box: list[str] = []

        def _read_ready() -> None:
            assert proc is not None and proc.stdout is not None
            try:
                ready_box.append(proc.stdout.readline())
            except OSError:
                pass

        reader = threading.Thread(target=_read_ready, daemon=True)
        reader.start()
        reader.join(timeout=max(0.5, deadline - time.monotonic()))
        if ready_box:
            ready_line = ready_box[0].strip()

        if ready_line == "PROBE_READY":
            probe_info = inspect_unit_state(backend.systemctl_path, unit_name)
            probe_cg = probe_info.get("ControlGroup", "")
            cg_ok, cg_err = _verify_live_unit_cgroup_limits(
                backend.systemctl_path, unit_name, probe_limits
            )
            out_rest, stderr_text = proc.communicate(input="", timeout=4.0)
            stdout_text = ready_line + "\n" + (out_rest or "")
        else:
            probe_cg = ""
            proc.kill()
            out_rest, stderr_text = proc.communicate(timeout=3.0)
            stdout_text = ready_line + "\n" + (out_rest or "")
    except (subprocess.TimeoutExpired, OSError) as exc:
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
        _force_stop_unit(backend.systemctl_path, unit_name, require_cgroup_path=False)
        return False, f"Trusted pre-exec sandbox probe failed: {exc}"

    stopped_ok, stop_err = _force_stop_unit(
        backend.systemctl_path,
        unit_name,
        expected_cgroup=probe_cg or None,
        require_cgroup_path=bool(probe_cg),
    )
    if not stopped_ok:
        return (
            False,
            f"Trusted pre-exec probe unit cleanup unconfirmed: {stop_err}",
        )
    if not cg_ok:
        detail = cg_err or stderr_text.strip()[:200]
        return False, f"Trusted pre-exec cgroup verification failed: {detail}"
    if proc.returncode != 0 or "LIVE_PROBE_OK" not in stdout_text:
        err_snip = (stderr_text or "").strip()[:200]
        return (
            False,
            f"Trusted pre-exec sandbox probe failed (rc={proc.returncode}): {err_snip}",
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


def _validate_trusted_admission_dir(ledger_dir: Path) -> str | None:  # noqa: PLR0911
    """Fail-closed validation of per-user admission directory ownership & safety."""
    if ledger_dir.is_symlink():
        return f"Admission directory must not be a symlink: {ledger_dir}"
    try:
        resolved = ledger_dir.resolve()
    except OSError as exc:
        return f"Cannot resolve admission directory {ledger_dir}: {exc}"
    if str(resolved) == SCRATCH_HOST_MOUNTPOINT or str(resolved).startswith(
        SCRATCH_HOST_MOUNTPOINT + "/"
    ):
        return (
            f"Admission directory conflicts with scratch mountpoint "
            f"{SCRATCH_HOST_MOUNTPOINT}: {resolved}"
        )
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


@dataclass(frozen=True)
class StopEvidence:
    """Verified evidence that a named transient unit and its cgroup are inactive."""

    unit_name: str
    verified_inactive: bool
    load_state: str
    active_state: str
    sub_state: str
    tasks_current: str
    cgroup_path: str | None
    cgroup_verified: bool
    checked_utc: str
    boot_id: str
    reason: str | None = None


@dataclass(frozen=True)
class SlotReclaimEntry:
    """Audit record for one admission slot evaluated by explicit reclaim."""

    sandbox_id: str
    unit_name: str | None
    supervisor_pid: int
    boot_id: str | None
    launch_state: str
    cleanup_status: str
    action: str
    reclaimed: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sandbox_id": self.sandbox_id,
            "unit_name": self.unit_name,
            "supervisor_pid": self.supervisor_pid,
            "boot_id": self.boot_id,
            "launch_state": self.launch_state,
            "cleanup_status": self.cleanup_status,
            "action": self.action,
            "reclaimed": self.reclaimed,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SlotReclaimReport:
    """Structured result of explicit user-invoked admission slot reclamation."""

    ok: bool
    dry_run: bool
    admission_dir: str
    reclaimed_count: int
    kept_count: int
    entries: list[SlotReclaimEntry] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "dry_run": self.dry_run,
            "admission_dir": self.admission_dir,
            "reclaimed_count": self.reclaimed_count,
            "kept_count": self.kept_count,
            "entries": [e.to_dict() for e in self.entries],
            "error": self.error,
        }


def _validate_ledger_entry(sid: Any, entry: Any) -> dict[str, Any]:
    if not isinstance(sid, str) or not sid or len(sid) > 128:
        raise _AdmissionLedgerError(f"Malformed admission ledger key: {sid!r}")
    if not isinstance(entry, dict):
        raise _AdmissionLedgerError(
            f"Malformed admission ledger entry for {sid!r}: expected object"
        )
    pid = entry.get("supervisor_pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise _AdmissionLedgerError(
            f"Malformed admission ledger supervisor_pid for {sid!r}: {pid!r}"
        )
    for num_key in ("cpu_cores", "memory_mib", "scratch_mib"):
        val = entry.get(num_key)
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(val)
            or val < 0
        ):
            raise _AdmissionLedgerError(
                f"Malformed admission ledger {num_key} for {sid!r}: {val!r}"
            )
    unit_name = entry.get("unit_name")
    if unit_name is not None and not isinstance(unit_name, str):
        raise _AdmissionLedgerError(
            f"Malformed admission ledger unit_name for {sid!r}: {unit_name!r}"
        )
    boot_id = entry.get("boot_id")
    if boot_id is not None and not isinstance(boot_id, str):
        raise _AdmissionLedgerError(
            f"Malformed admission ledger boot_id for {sid!r}: {boot_id!r}"
        )
    cgroup_path = entry.get("cgroup_path")
    if cgroup_path is not None and not isinstance(cgroup_path, str):
        raise _AdmissionLedgerError(
            f"Malformed admission ledger cgroup_path for {sid!r}: {cgroup_path!r}"
        )
    mgr_ack = entry.get("manager_acknowledged")
    if mgr_ack is not None and not isinstance(mgr_ack, bool):
        raise _AdmissionLedgerError(
            f"Malformed admission ledger manager_acknowledged for {sid!r}: {mgr_ack!r}"
        )
    return entry


def _is_valid_sandbox_unit_name(unit_name: Any) -> bool:
    return (
        isinstance(unit_name, str)
        and unit_name.startswith("ai-research-")
        and unit_name.endswith(".service")
        and len(unit_name) <= 160
        and "/" not in unit_name
        and ".." not in unit_name
        and "\x00" not in unit_name
    )


def _is_trusted_unit_cgroup_path(cgroup_path: Any, unit_name: Any) -> bool:
    """Validate that cgroup_path is a clean absolute path ending in exact unit_name."""
    if not isinstance(cgroup_path, str) or not _is_valid_sandbox_unit_name(unit_name):
        return False
    if (
        not cgroup_path.startswith("/")
        or len(cgroup_path) > 512
        or "\x00" in cgroup_path
        or "\n" in cgroup_path
        or "\r" in cgroup_path
    ):
        return False
    parts = Path(cgroup_path).parts
    if len(parts) < 3 or ".." in parts or "." in parts:
        return False
    return parts[-1] == unit_name


def _validate_stop_evidence(  # noqa: PLR0911
    evidence: StopEvidence | None,
    expected_unit: str | None,
    current_boot: str | None,
    *,
    expected_cgroup: str | None = None,
) -> str | None:
    if not isinstance(evidence, StopEvidence):
        return "Missing or malformed StopEvidence"
    if not evidence.verified_inactive:
        return evidence.reason or "StopEvidence indicates unit is not inactive"
    if not expected_unit or evidence.unit_name != expected_unit:
        return "StopEvidence unit_name mismatch or missing"
    if evidence.active_state not in {"inactive", "failed"}:
        return f"StopEvidence invalid active_state: {evidence.active_state!r}"
    if evidence.sub_state not in {"dead", "failed"}:
        return f"StopEvidence invalid sub_state: {evidence.sub_state!r}"
    if evidence.tasks_current not in {"0", "[not set]", "18446744073709551615"}:
        return f"StopEvidence non-zero tasks_current: {evidence.tasks_current!r}"
    if not evidence.cgroup_verified:
        return "StopEvidence cgroup absence/emptiness not verified"
    if not _is_trusted_unit_cgroup_path(evidence.cgroup_path, expected_unit):
        return "StopEvidence missing or untrusted cgroup_path"
    if expected_cgroup is not None and evidence.cgroup_path != expected_cgroup:
        return "StopEvidence cgroup_path does not match saved reservation cgroup_path"
    if not evidence.checked_utc:
        return "StopEvidence missing checked_utc"
    if not current_boot or evidence.boot_id != current_boot:
        return "StopEvidence boot_id missing or mismatched"
    return None


class SandboxAdmissionLedger:
    """File-locked persistent per-user aggregate concurrency & resource ledger.

    Fail-closed invariants:
    - Distinguishes fresh initialization from missing/deleted state file via an
      explicit ``.ledger-initialized`` marker; a missing state file after
      initialization is refused (never treated as empty).
    - Never auto-prunes stale/crashed/rebooted/unconfirmed reservations inside
      ``acquire()``. Reservations stay held until either their live supervisor
      supplies verified ``StopEvidence`` (or ``abort_pre_launch`` before Popen),
      or the user invokes explicit ``reclaim``.
    - Caps ledger file bytes and entry count.
    """

    def __init__(
        self,
        ledger_dir: Path | None = None,
        ceilings: SandboxAggregateCeilings | None = None,
        *,
        systemctl_path: str | None = None,
        cgroup_root: Path = Path("/sys/fs/cgroup"),
        unit_inactive_checker: (
            Callable[[str | None, str | None], tuple[bool, str | None]] | None
        ) = None,
    ) -> None:
        self._dir = ledger_dir if ledger_dir is not None else default_admission_dir()
        self._ceilings = ceilings or SandboxAggregateCeilings()
        self._systemctl_path = (
            systemctl_path if systemctl_path is not None else shutil.which("systemctl")
        )
        self._cgroup_root = cgroup_root
        self._unit_inactive_checker = (
            unit_inactive_checker
            if unit_inactive_checker is not None
            else is_unit_confirmed_inactive
        )
        self._lock_path = self._dir / ".sandbox-admission.lock"
        self._init_marker = self._dir / ".ledger-initialized"
        self._state_path = self._dir / "active_runs.json"

    def _open_lock_fd(self) -> int:
        dir_err = _validate_trusted_admission_dir(self._dir)
        if dir_err is not None:
            raise _AdmissionLedgerError(dir_err)
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._dir, 0o700)
        return os.open(self._lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)

    def _mark_initialized_unlocked(self) -> None:
        if self._init_marker.is_symlink():
            raise _AdmissionLedgerError(
                f"Ledger init marker must not be a symlink: {self._init_marker}"
            )
        if not self._init_marker.exists():
            fd = os.open(
                self._init_marker,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
            )
            try:
                os.write(fd, b"initialized=1\n")
            finally:
                os.close(fd)

    def _load_active_unlocked(
        self, *, allow_fresh_init: bool = False
    ) -> dict[str, dict[str, Any]]:
        if self._state_path.is_symlink():
            raise _AdmissionLedgerError(
                f"Admission state file must not be a symlink: {self._state_path}"
            )
        if self._init_marker.is_symlink():
            raise _AdmissionLedgerError(
                f"Admission init marker must not be a symlink: {self._init_marker}"
            )
        if not self._state_path.exists():
            already_init = (
                self._init_marker.exists() or (self._dir / "markers").exists()
            )
            if already_init:
                raise _AdmissionLedgerError(
                    "Admission state file missing after initialization; "
                    "refusing fail-closed (never treating lost state as empty)"
                )
            if not allow_fresh_init:
                return {}
            self._save_active_unlocked({})
            self._mark_initialized_unlocked()
            return {}

        try:
            st = os.lstat(self._state_path)
            if not stat.S_ISREG(st.st_mode):
                raise _AdmissionLedgerError(
                    f"Admission state is not a regular file: {self._state_path}"
                )
            if st.st_size > MAX_LEDGER_FILE_BYTES:
                raise _AdmissionLedgerError(
                    f"Admission state exceeds size limit ({st.st_size} bytes)"
                )
            raw_text = self._state_path.read_text(encoding="utf-8")
            raw = json.loads(raw_text)
        except _AdmissionLedgerError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _AdmissionLedgerError(
                f"Malformed or unreadable admission state ({self._state_path}): {exc}"
            ) from exc
        if not isinstance(raw, dict):
            raise _AdmissionLedgerError(
                "Malformed admission state: expected JSON object"
            )
        if len(raw) > MAX_LEDGER_ENTRIES:
            raise _AdmissionLedgerError(
                f"Admission state exceeds entry cap ({len(raw)} > {MAX_LEDGER_ENTRIES})"
            )

        validated: dict[str, dict[str, Any]] = {}
        for sid, raw_entry in raw.items():
            validated[sid] = _validate_ledger_entry(sid, raw_entry)
        self._mark_initialized_unlocked()
        return validated

    def _save_active_unlocked(self, active: dict[str, dict[str, Any]]) -> None:
        if self._state_path.is_symlink():
            raise _AdmissionLedgerError(
                f"Admission state file must not be a symlink: {self._state_path}"
            )
        if len(active) > MAX_LEDGER_ENTRIES:
            raise _AdmissionLedgerError(
                f"Admission state exceeds entry cap ({len(active)})"
            )
        payload = (json.dumps(active, indent=2, ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        if len(payload) > MAX_LEDGER_FILE_BYTES:
            raise _AdmissionLedgerError(
                f"Admission state exceeds size limit ({len(payload)} bytes)"
            )
        tmp = self._state_path.with_name(f".active-{uuid4().hex}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        os.replace(tmp, self._state_path)

    def _check_ceilings(
        self, active: dict[str, dict[str, Any]], limits: SandboxLimits
    ) -> str | None:
        used_runs = len(active)
        used_cpu = sum(float(v.get("cpu_cores", 0.0)) for v in active.values())
        used_mem = sum(int(v.get("memory_mib", 0)) for v in active.values())
        used_scratch = sum(int(v.get("scratch_mib", 0)) for v in active.values())
        c = self._ceilings
        hint = " (inspect/reclaim stale slots with scripts/sandbox_run.py reclaim)"
        if used_runs + 1 > c.max_concurrent_runs:
            return (
                f"Aggregate concurrent sandbox limit exceeded "
                f"({used_runs}/{c.max_concurrent_runs}){hint}"
            )
        if used_cpu + limits.cpu_cores > c.max_cpu_cores + 1e-9:
            return (
                f"Aggregate CPU ceiling exceeded "
                f"({used_cpu + limits.cpu_cores:.1f} > {c.max_cpu_cores:.1f}){hint}"
            )
        if used_mem + limits.memory_mib > c.max_memory_mib:
            return (
                f"Aggregate RAM ceiling exceeded "
                f"({used_mem + limits.memory_mib} > {c.max_memory_mib} MiB){hint}"
            )
        if used_scratch + limits.scratch_mib > c.max_scratch_mib:
            return (
                f"Aggregate scratch ceiling exceeded "
                f"({used_scratch + limits.scratch_mib} > {c.max_scratch_mib} MiB){hint}"
            )
        return None

    def acquire(
        self,
        sandbox_id: str,
        limits: SandboxLimits,
        *,
        unit_name: str | None = None,
    ) -> tuple[bool, str | None]:
        """Atomically admit a Sandbox run; never auto-prunes retained reservations."""
        boot_id = _current_boot_id()
        if boot_id is None:
            return False, "Admission ledger error (fail-closed): boot_id unavailable"
        try:
            fd = self._open_lock_fd()
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger error (fail-closed): {exc}"

        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked(allow_fresh_init=True)
            ceiling_err = self._check_ceilings(active, limits)
            if ceiling_err is not None:
                return False, ceiling_err

            active[sandbox_id] = {
                "supervisor_pid": os.getpid(),
                "boot_id": boot_id,
                "unit_name": unit_name,
                "launch_state": "reserved_pre_launch",
                "manager_acknowledged": False,
                "cgroup_path": None,
                "cleanup_status": "active",
                "cpu_cores": limits.cpu_cores,
                "memory_mib": limits.memory_mib,
                "scratch_mib": limits.scratch_mib,
                "started_utc": datetime.now(UTC).isoformat(),
            }
            self._save_active_unlocked(active)
            return True, None
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger error (fail-closed): {exc}"
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def mark_submitting(self, sandbox_id: str) -> tuple[bool, str | None]:  # noqa: PLR0911
        """Transition reserved_pre_launch -> submitting right before Popen."""
        boot_id = _current_boot_id()
        if boot_id is None:
            return False, "Admission ledger mark_submitting failed: boot_id unavailable"
        try:
            fd = self._open_lock_fd()
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger mark_submitting failed: {exc}"

        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            entry = active.get(sandbox_id)
            if entry is None:
                return False, f"Reservation missing for {sandbox_id}"
            if entry.get("launch_state") != "reserved_pre_launch":
                return (
                    False,
                    "Cannot mark_submitting: entry is not in reserved_pre_launch",
                )
            if (
                entry.get("supervisor_pid") != os.getpid()
                or entry.get("boot_id") != boot_id
            ):
                return (
                    False,
                    "Cannot mark_submitting: supervisor_pid or boot_id mismatch",
                )
            entry["launch_state"] = "submitting"
            entry["manager_acknowledged"] = False
            self._save_active_unlocked(active)
            return True, None
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger mark_submitting failed: {exc}"
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def record_launch_acknowledged(  # noqa: PLR0911
        self, sandbox_id: str, *, cgroup_path: str
    ) -> tuple[bool, str | None]:
        """Record authenticated systemd manager ack and exact kernel cgroup path."""
        try:
            fd = self._open_lock_fd()
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger record_launch_acknowledged failed: {exc}"

        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            entry = active.get(sandbox_id)
            if entry is None:
                return False, f"Reservation missing for {sandbox_id}"
            unit_name = entry.get("unit_name")
            if not _is_trusted_unit_cgroup_path(cgroup_path, unit_name):
                return (
                    False,
                    "Refusing record_launch_acknowledged: untrusted cgroup_path",
                )
            if entry.get("launch_state") not in {"submitting", "acknowledged"}:
                return (
                    False,
                    "Cannot record_launch_acknowledged from launch_state="
                    f"{entry.get('launch_state')!r}",
                )
            existing_cg = entry.get("cgroup_path")
            if existing_cg is not None and existing_cg != cgroup_path:
                return (
                    False,
                    "Refusing record_launch_acknowledged: conflicting cgroup_path",
                )
            entry["launch_state"] = "acknowledged"
            entry["manager_acknowledged"] = True
            entry["cgroup_path"] = cgroup_path
            self._save_active_unlocked(active)
            return True, None
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger record_launch_acknowledged failed: {exc}"
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def abort_unsubmitted(  # noqa: PLR0911
        self, sandbox_id: str
    ) -> tuple[bool, str | None]:
        """Release ONLY when Popen failed before any launch request was sent."""
        boot_id = _current_boot_id()
        if boot_id is None:
            return False, "Unsubmitted abort refused: boot_id unavailable"
        try:
            fd = self._open_lock_fd()
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger abort_unsubmitted failed: {exc}"

        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            entry = active.get(sandbox_id)
            if entry is None:
                return True, None
            if entry.get("launch_state") != "submitting":
                return (
                    False,
                    "Refusing abort_unsubmitted: entry is not in submitting state",
                )
            if entry.get("manager_acknowledged") or entry.get("cgroup_path"):
                return (
                    False,
                    "Refusing abort_unsubmitted: launch already acknowledged",
                )
            if (
                entry.get("supervisor_pid") != os.getpid()
                or entry.get("boot_id") != boot_id
            ):
                return (
                    False,
                    "Refusing abort_unsubmitted: supervisor_pid or boot_id mismatch",
                )
            active.pop(sandbox_id, None)
            self._save_active_unlocked(active)
            return True, None
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger abort_unsubmitted failed: {exc}"
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def abort_pre_launch(  # noqa: PLR0911
        self, sandbox_id: str
    ) -> tuple[bool, str | None]:
        """Release a reservation ONLY if aborted strictly before Popen launch."""
        boot_id = _current_boot_id()
        if boot_id is None:
            return False, "Pre-launch abort refused: boot_id unavailable"
        try:
            fd = self._open_lock_fd()
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger abort_pre_launch failed: {exc}"

        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            entry = active.get(sandbox_id)
            if entry is None:
                return True, None
            if entry.get("launch_state") != "reserved_pre_launch":
                return (
                    False,
                    "Refusing abort_pre_launch: entry is not in reserved_pre_launch",
                )
            if (
                entry.get("supervisor_pid") != os.getpid()
                or entry.get("boot_id") != boot_id
            ):
                return (
                    False,
                    "Refusing abort_pre_launch: supervisor_pid or boot_id mismatch",
                )
            active.pop(sandbox_id, None)
            self._save_active_unlocked(active)
            return True, None
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger abort_pre_launch failed: {exc}"
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def release_after_verified_stop(  # noqa: PLR0911
        self, sandbox_id: str, *, evidence: StopEvidence | None
    ) -> tuple[bool, str | None]:
        """Release an acknowledged slot ONLY with verified exact-cgroup StopEvidence."""
        current_boot = _current_boot_id()
        try:
            fd = self._open_lock_fd()
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger release failed: {exc}"

        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            entry = active.get(sandbox_id)
            if entry is None:
                return False, f"Cannot release missing reservation: {sandbox_id}"
            if not entry.get("manager_acknowledged"):
                return (
                    False,
                    "Refusing release: unit launch was never acknowledged by manager",
                )
            saved_cg = entry.get("cgroup_path")
            unit_name = entry.get("unit_name")
            if not _is_trusted_unit_cgroup_path(saved_cg, unit_name):
                return (
                    False,
                    "Refusing release: reservation lacks a trusted saved cgroup_path",
                )
            ev_err = _validate_stop_evidence(
                evidence,
                unit_name,
                current_boot,
                expected_cgroup=saved_cg,
            )
            if ev_err is not None:
                return False, f"Refusing release without valid stop evidence: {ev_err}"
            active.pop(sandbox_id, None)
            self._save_active_unlocked(active)
            return True, None
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger release failed: {exc}"
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def mark_unconfirmed(
        self,
        sandbox_id: str,
        *,
        error: str | None = None,
        cleanup_status: str = "unconfirmed_stop",
        cgroup_path: str | None = None,
        manager_acknowledged: bool | None = None,
    ) -> tuple[bool, str | None]:
        """Retain budget reservation and record unconfirmed/error cleanup state."""
        try:
            fd = self._open_lock_fd()
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger mark_unconfirmed failed: {exc}"

        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            if sandbox_id in active:
                entry = active[sandbox_id]
                entry["cleanup_status"] = cleanup_status
                entry["cleanup_error"] = error
                unit_name = entry.get("unit_name")
                if cgroup_path and _is_trusted_unit_cgroup_path(cgroup_path, unit_name):
                    entry["cgroup_path"] = cgroup_path
                    if manager_acknowledged is True:
                        entry["manager_acknowledged"] = True
                        entry["launch_state"] = "acknowledged"
                elif manager_acknowledged is True and _is_trusted_unit_cgroup_path(
                    entry.get("cgroup_path"), unit_name
                ):
                    entry["manager_acknowledged"] = True
                    entry["launch_state"] = "acknowledged"
                self._save_active_unlocked(active)
            return True, None
        except (OSError, _AdmissionLedgerError) as exc:
            return False, f"Admission ledger mark_unconfirmed failed: {exc}"
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def reclaim(  # noqa: PLR0915
        self,
        *,
        sandbox_id: str | None = None,
        dry_run: bool = False,
        stop_first: bool = False,
        current_boot_id: str | None = None,
    ) -> SlotReclaimReport:
        """Explicitly reclaim retained slots ONLY after verified termination proof."""
        eff_boot = (
            current_boot_id if current_boot_id is not None else _current_boot_id()
        )
        if eff_boot is None:
            return SlotReclaimReport(
                ok=False,
                dry_run=dry_run,
                admission_dir=str(self._dir),
                reclaimed_count=0,
                kept_count=0,
                error="Cannot read current kernel boot_id; refusing reclaim",
            )
        try:
            fd = self._open_lock_fd()
        except (OSError, _AdmissionLedgerError) as exc:
            return SlotReclaimReport(
                ok=False,
                dry_run=dry_run,
                admission_dir=str(self._dir),
                reclaimed_count=0,
                kept_count=0,
                error=f"Admission ledger error (fail-closed): {exc}",
            )

        entries: list[SlotReclaimEntry] = []
        reclaimed_ids: list[str] = []
        state_dirty = False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            active = self._load_active_unlocked()
            if sandbox_id is not None and sandbox_id not in active:
                return SlotReclaimReport(
                    ok=False,
                    dry_run=dry_run,
                    admission_dir=str(self._dir),
                    reclaimed_count=0,
                    kept_count=len(active),
                    error=f"Sandbox reservation not found: {sandbox_id}",
                )

            target_items = (
                [(sandbox_id, active[sandbox_id])]
                if sandbox_id is not None
                else list(active.items())
            )

            def _make_entry(  # noqa: PLR0913
                *,
                slot_id: str,
                slot_unit: Any,
                slot_pid: int,
                slot_boot: Any,
                slot_launch: str,
                slot_cleanup: str,
                action: str,
                reclaimed: bool,
                reason: str,
            ) -> SlotReclaimEntry:
                return SlotReclaimEntry(
                    sandbox_id=slot_id,
                    unit_name=slot_unit if isinstance(slot_unit, str) else None,
                    supervisor_pid=slot_pid,
                    boot_id=slot_boot if isinstance(slot_boot, str) else None,
                    launch_state=slot_launch,
                    cleanup_status=slot_cleanup,
                    action=action,
                    reclaimed=reclaimed,
                    reason=reason,
                )

            for sid, entry in target_items:
                pid = int(entry["supervisor_pid"])
                entry_boot = entry.get("boot_id")
                unit_name = entry.get("unit_name")
                launch_state = str(entry.get("launch_state", "unknown"))
                cleanup_st = str(entry.get("cleanup_status", "active"))
                saved_cg = entry.get("cgroup_path")
                mgr_ack = bool(entry.get("manager_acknowledged")) or (
                    launch_state == "acknowledged"
                )
                same_boot = entry_boot is None or entry_boot == eff_boot

                if same_boot and cleanup_st == "active" and _pid_is_alive(pid):
                    entries.append(
                        _make_entry(
                            slot_id=sid,
                            slot_unit=unit_name,
                            slot_pid=pid,
                            slot_boot=entry_boot,
                            slot_launch=launch_state,
                            slot_cleanup=cleanup_st,
                            action="kept_live_supervisor",
                            reclaimed=False,
                            reason="Supervisor PID is alive on current boot",
                        )
                    )
                    continue

                if not _is_valid_sandbox_unit_name(unit_name):
                    entries.append(
                        _make_entry(
                            slot_id=sid,
                            slot_unit=unit_name,
                            slot_pid=pid,
                            slot_boot=entry_boot,
                            slot_launch=launch_state,
                            slot_cleanup=cleanup_st,
                            action="kept_missing_or_invalid_unit",
                            reclaimed=False,
                            reason="Missing or invalid unit_name; fail-closed",
                        )
                    )
                    continue
                assert isinstance(unit_name, str)

                if (
                    not same_boot
                    and isinstance(entry_boot, str)
                    and len(entry_boot) >= 16
                ):
                    # Different kernel boot_id: prior-boot cgroups cannot survive,
                    # still verify systemd manager responds & unit is inactive.
                    inactive, reason = self._unit_inactive_checker(
                        self._systemctl_path, unit_name
                    )
                    if not inactive:
                        entries.append(
                            _make_entry(
                                slot_id=sid,
                                slot_unit=unit_name,
                                slot_pid=pid,
                                slot_boot=entry_boot,
                                slot_launch=launch_state,
                                slot_cleanup=cleanup_st,
                                action="kept_manager_or_unit_unconfirmed",
                                reclaimed=False,
                                reason=reason
                                or "Unit inactivity unconfirmed after boot change",
                            )
                        )
                        continue
                    if dry_run:
                        entries.append(
                            _make_entry(
                                slot_id=sid,
                                slot_unit=unit_name,
                                slot_pid=pid,
                                slot_boot=entry_boot,
                                slot_launch=launch_state,
                                slot_cleanup=cleanup_st,
                                action="reclaimable_different_boot",
                                reclaimed=False,
                                reason="Confirmed different boot_id and inactive unit"
                                " (dry-run)",
                            )
                        )
                    else:
                        reclaimed_ids.append(sid)
                        entries.append(
                            _make_entry(
                                slot_id=sid,
                                slot_unit=unit_name,
                                slot_pid=pid,
                                slot_boot=entry_boot,
                                slot_launch=launch_state,
                                slot_cleanup=cleanup_st,
                                action="reclaimed_different_boot",
                                reclaimed=True,
                                reason="Confirmed different boot_id and inactive unit",
                            )
                        )
                    continue

                # Same boot: reserved_pre_launch without live supervisor cannot prove
                # whether submission raced before supervisor death.
                if launch_state == "reserved_pre_launch":
                    entries.append(
                        _make_entry(
                            slot_id=sid,
                            slot_unit=unit_name,
                            slot_pid=pid,
                            slot_boot=entry_boot,
                            slot_launch=launch_state,
                            slot_cleanup=cleanup_st,
                            action="kept_unconfirmed_launch_same_boot",
                            reclaimed=False,
                            reason="Reservation stayed in reserved_pre_launch on "
                            "current boot; unit absence alone is not proof",
                        )
                    )
                    continue

                target_cg: str | None = None
                if mgr_ack:
                    if not _is_trusted_unit_cgroup_path(saved_cg, unit_name):
                        entries.append(
                            _make_entry(
                                slot_id=sid,
                                slot_unit=unit_name,
                                slot_pid=pid,
                                slot_boot=entry_boot,
                                slot_launch=launch_state,
                                slot_cleanup=cleanup_st,
                                action="kept_missing_or_malformed_cgroup_same_boot",
                                reclaimed=False,
                                reason="Acknowledged reservation lacks a valid trusted "
                                "saved cgroup path; fail-closed",
                            )
                        )
                        continue
                    assert isinstance(saved_cg, str)
                    target_cg = saved_cg
                else:
                    # Submitting/unknown or legacy unacknowledged entry: only live
                    # authenticated manager acknowledgement with a trusted ControlGroup
                    # can establish cgroup identity on the current boot.
                    if not self._systemctl_path:
                        entries.append(
                            _make_entry(
                                slot_id=sid,
                                slot_unit=unit_name,
                                slot_pid=pid,
                                slot_boot=entry_boot,
                                slot_launch=launch_state,
                                slot_cleanup=cleanup_st,
                                action="kept_manager_uncertain_same_boot",
                                reclaimed=False,
                                reason="Missing systemctl_path; cannot verify manager",
                            )
                        )
                        continue
                    live_info = inspect_unit_state(self._systemctl_path, unit_name)
                    if "_error" in live_info:
                        entries.append(
                            _make_entry(
                                slot_id=sid,
                                slot_unit=unit_name,
                                slot_pid=pid,
                                slot_boot=entry_boot,
                                slot_launch=launch_state,
                                slot_cleanup=cleanup_st,
                                action="kept_manager_uncertain_same_boot",
                                reclaimed=False,
                                reason=(
                                    f"Manager state uncertain: {live_info['_error']}"
                                ),
                            )
                        )
                        continue
                    live_load = live_info.get("LoadState", "")
                    live_cg = live_info.get("ControlGroup", "")
                    if live_load == "loaded" and _is_trusted_unit_cgroup_path(
                        live_cg, unit_name
                    ):
                        target_cg = live_cg
                        if not dry_run:
                            entry["launch_state"] = "acknowledged"
                            entry["manager_acknowledged"] = True
                            entry["cgroup_path"] = live_cg
                            state_dirty = True
                    else:
                        entries.append(
                            _make_entry(
                                slot_id=sid,
                                slot_unit=unit_name,
                                slot_pid=pid,
                                slot_boot=entry_boot,
                                slot_launch=launch_state,
                                slot_cleanup=cleanup_st,
                                action="kept_unconfirmed_submission_same_boot",
                                reclaimed=False,
                                reason="Neither authenticated manager acknowledgement "
                                "nor trusted cgroup identity exists on current boot",
                            )
                        )
                        continue

                if stop_first and not dry_run and self._systemctl_path:
                    _force_stop_unit(
                        self._systemctl_path,
                        unit_name,
                        expected_cgroup=target_cg,
                        cgroup_root=self._cgroup_root,
                    )

                # With an acknowledged, trusted exact cgroup path, verify that manager
                # responds cleanly, unit is inactive/failed, and the exact cgroup path
                # is empty or absent (handles systemd GC unloading the unit after stop).
                ev = verify_unit_stop_evidence(
                    self._systemctl_path,
                    unit_name,
                    expected_cgroup=target_cg,
                    require_loaded_unit=False,
                    require_cgroup_path=True,
                    cgroup_root=self._cgroup_root,
                )
                if not ev.verified_inactive:
                    entries.append(
                        _make_entry(
                            slot_id=sid,
                            slot_unit=unit_name,
                            slot_pid=pid,
                            slot_boot=entry_boot,
                            slot_launch=launch_state,
                            slot_cleanup=cleanup_st,
                            action="kept_no_positive_stop_evidence_same_boot",
                            reclaimed=False,
                            reason=ev.reason
                            or "Positive unit stop and exact cgroup emptiness "
                            "not confirmed",
                        )
                    )
                    continue

                if dry_run:
                    entries.append(
                        _make_entry(
                            slot_id=sid,
                            slot_unit=unit_name,
                            slot_pid=pid,
                            slot_boot=entry_boot,
                            slot_launch=launch_state,
                            slot_cleanup=cleanup_st,
                            action="reclaimable_verified_stop",
                            reclaimed=False,
                            reason="Verified inactive unit and empty/absent saved "
                            "exact cgroup path (dry-run)",
                        )
                    )
                else:
                    reclaimed_ids.append(sid)
                    entries.append(
                        _make_entry(
                            slot_id=sid,
                            slot_unit=unit_name,
                            slot_pid=pid,
                            slot_boot=entry_boot,
                            slot_launch=launch_state,
                            slot_cleanup=cleanup_st,
                            action="reclaimed_verified_stop",
                            reclaimed=True,
                            reason="Verified inactive unit and empty/absent saved "
                            "exact cgroup path",
                        )
                    )
                    if self._systemctl_path:
                        _reset_failed_unit_best_effort(self._systemctl_path, unit_name)

            if (reclaimed_ids or state_dirty) and not dry_run:
                for sid in reclaimed_ids:
                    active.pop(sid, None)
                self._save_active_unlocked(active)

            return SlotReclaimReport(
                ok=True,
                dry_run=dry_run,
                admission_dir=str(self._dir),
                reclaimed_count=len(reclaimed_ids),
                kept_count=len(active),
                entries=entries,
                error=None,
            )
        except (OSError, _AdmissionLedgerError) as exc:
            return SlotReclaimReport(
                ok=False,
                dry_run=dry_run,
                admission_dir=str(self._dir),
                reclaimed_count=0,
                kept_count=0,
                entries=entries,
                error=f"Admission ledger reclaim failed (fail-closed): {exc}",
            )
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def reclaim_sandbox_slots(  # noqa: PLR0913
    *,
    admission_dir: Path | None = None,
    sandbox_id: str | None = None,
    dry_run: bool = False,
    stop_first: bool = False,
    systemctl_path: str | None = None,
    current_boot_id: str | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    unit_inactive_checker: (
        Callable[[str | None, str | None], tuple[bool, str | None]] | None
    ) = None,
) -> SlotReclaimReport:
    """Explicit user-facing reclamation of retained Sandbox admission slots."""
    ledger = SandboxAdmissionLedger(
        admission_dir if admission_dir is not None else default_admission_dir(),
        systemctl_path=systemctl_path,
        cgroup_root=cgroup_root,
        unit_inactive_checker=unit_inactive_checker,
    )
    return ledger.reclaim(
        sandbox_id=sandbox_id,
        dry_run=dry_run,
        stop_first=stop_first,
        current_boot_id=current_boot_id,
    )


def inspect_unit_state(
    systemctl_path: str,
    unit_name: str,
    *,
    include_limits: bool = False,
) -> dict[str, str]:
    """Read state/cgroup (and optional limit) properties for a named transient unit."""
    props = "LoadState,ActiveState,SubState,TasksCurrent,ControlGroup"
    if include_limits:
        props += (
            ",CPUQuotaPerSecUSec,MemoryMax,MemorySwapMax,TasksMax,"
            "RuntimeMaxUSec,KillMode,OOMPolicy"
        )
    try:
        res = subprocess.run(
            [
                systemctl_path,
                "--user",
                "show",
                f"--property={props}",
                unit_name,
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {
            "_error": f"{type(exc).__name__}: {exc}",
            "LoadState": "unknown",
            "ActiveState": "unknown",
            "SubState": "unknown",
            "TasksCurrent": "unknown",
            "ControlGroup": "unknown",
        }
    if res.returncode != 0:
        err_snip = (res.stderr or "").strip()[:160]
        return {
            "_error": f"systemctl exited {res.returncode}: {err_snip}",
            "LoadState": "unknown",
            "ActiveState": "unknown",
            "SubState": "unknown",
            "TasksCurrent": "unknown",
            "ControlGroup": "unknown",
        }
    out: dict[str, str] = {}
    for line in res.stdout.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k.strip()] = v.strip()
    if "ActiveState" not in out:
        out["_error"] = "systemctl show returned no ActiveState"
        out.setdefault("ActiveState", "unknown")
        out.setdefault("SubState", "unknown")
        out.setdefault("TasksCurrent", "unknown")
        out.setdefault("ControlGroup", "unknown")
    return out


def _reset_failed_unit_best_effort(systemctl_path: str, unit_name: str) -> None:
    """Clear failed transient unit state in systemd --user after confirmed cleanup."""
    try:
        subprocess.run(
            [systemctl_path, "--user", "reset-failed", unit_name],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass


def verify_unit_stop_evidence(  # noqa: PLR0911, PLR0913
    systemctl_path: str | None,
    unit_name: str | None,
    *,
    expected_cgroup: str | None = None,
    require_loaded_unit: bool = False,
    require_cgroup_path: bool = True,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> StopEvidence:
    """Collect fail-closed StopEvidence for a named transient unit and its cgroup."""
    checked_utc = datetime.now(UTC).isoformat()
    boot_id = _current_boot_id() or ""

    def _fail(  # noqa: PLR0913
        reason: str,
        *,
        load_state: str = "unknown",
        active_state: str = "unknown",
        sub_state: str = "unknown",
        tasks_current: str = "unknown",
        cgroup_path: str | None = expected_cgroup,
    ) -> StopEvidence:
        return StopEvidence(
            unit_name=unit_name or "",
            verified_inactive=False,
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks_current,
            cgroup_path=cgroup_path,
            cgroup_verified=False,
            checked_utc=checked_utc,
            boot_id=boot_id,
            reason=reason,
        )

    if not systemctl_path or not unit_name:
        return _fail("Missing systemctl_path or unit_name for stop verification")
    if not boot_id:
        return _fail("Cannot determine current boot_id for stop verification")

    info = inspect_unit_state(systemctl_path, unit_name)
    if "_error" in info:
        return _fail(f"systemd unit inspection failed: {info['_error']}")

    load_state = info.get("LoadState", "")
    active_state = info.get("ActiveState", "")
    sub_state = info.get("SubState", "")
    tasks = info.get("TasksCurrent", "")
    reported_cg = info.get("ControlGroup", "")

    if reported_cg and not _is_trusted_unit_cgroup_path(reported_cg, unit_name):
        return _fail(
            f"Malformed manager ControlGroup path for {unit_name}: {reported_cg!r}",
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks,
            cgroup_path=reported_cg,
        )
    if expected_cgroup is not None and not _is_trusted_unit_cgroup_path(
        expected_cgroup, unit_name
    ):
        return _fail(
            f"Malformed saved cgroup path for {unit_name}: {expected_cgroup!r}",
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks,
            cgroup_path=expected_cgroup,
        )
    if reported_cg and expected_cgroup and reported_cg != expected_cgroup:
        return _fail(
            f"Manager ControlGroup {reported_cg!r} disagrees with saved cgroup "
            f"{expected_cgroup!r}",
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks,
            cgroup_path=expected_cgroup,
        )

    eff_cg = expected_cgroup or reported_cg or ""

    if require_loaded_unit and load_state != "loaded":
        return _fail(
            f"Unit {unit_name} LoadState={load_state!r} (bare absence is not "
            "positive stop proof on current boot)",
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks,
            cgroup_path=eff_cg or None,
        )
    if active_state not in {"inactive", "failed"} or sub_state not in {
        "dead",
        "failed",
    }:
        return _fail(
            f"Unit {unit_name} not inactive "
            f"(ActiveState={active_state!r}, SubState={sub_state!r})",
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks,
            cgroup_path=eff_cg or None,
        )
    if tasks not in {"0", "[not set]", "18446744073709551615"}:
        return _fail(
            f"Unit {unit_name} TasksCurrent not zero/unset ({tasks!r})",
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks,
            cgroup_path=eff_cg or None,
        )

    if not eff_cg:
        if require_cgroup_path:
            return _fail(
                f"Unit {unit_name} has no known trusted cgroup path "
                "(empty ControlGroup is not proof of stop)",
                load_state=load_state,
                active_state=active_state,
                sub_state=sub_state,
                tasks_current=tasks,
                cgroup_path=None,
            )
        return StopEvidence(
            unit_name=unit_name,
            verified_inactive=True,
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks,
            cgroup_path=None,
            cgroup_verified=False,
            checked_utc=checked_utc,
            boot_id=boot_id,
            reason=None,
        )

    cg_dir = cgroup_root / eff_cg.lstrip("/")
    try:
        st_cg = os.lstat(cg_dir)
    except FileNotFoundError:
        st_cg = None
    except OSError as exc:
        return _fail(
            f"Cannot stat cgroup {cg_dir}: {exc}",
            load_state=load_state,
            active_state=active_state,
            sub_state=sub_state,
            tasks_current=tasks,
            cgroup_path=eff_cg,
        )

    if st_cg is not None:
        if stat.S_ISLNK(st_cg.st_mode) or not stat.S_ISDIR(st_cg.st_mode):
            return _fail(
                f"Untrusted non-directory/symlink cgroup path: {cg_dir}",
                load_state=load_state,
                active_state=active_state,
                sub_state=sub_state,
                tasks_current=tasks,
                cgroup_path=eff_cg,
            )
        try:
            procs = (cg_dir / "cgroup.procs").read_text(encoding="utf-8").strip()
            events = (cg_dir / "cgroup.events").read_text(encoding="utf-8")
        except FileNotFoundError:
            if cg_dir.exists():
                return _fail(
                    f"Unit cgroup {cg_dir} exists but lacks cgroup.procs/cgroup.events",
                    load_state=load_state,
                    active_state=active_state,
                    sub_state=sub_state,
                    tasks_current=tasks,
                    cgroup_path=eff_cg,
                )
        except OSError as exc:
            return _fail(
                f"Cannot verify cgroup {cg_dir} emptiness: {exc}",
                load_state=load_state,
                active_state=active_state,
                sub_state=sub_state,
                tasks_current=tasks,
                cgroup_path=eff_cg,
            )
        else:
            if procs or "populated 0" not in events:
                return _fail(
                    f"Unit cgroup {cg_dir} still populated",
                    load_state=load_state,
                    active_state=active_state,
                    sub_state=sub_state,
                    tasks_current=tasks,
                    cgroup_path=eff_cg,
                )

    return StopEvidence(
        unit_name=unit_name,
        verified_inactive=True,
        load_state=load_state,
        active_state=active_state,
        sub_state=sub_state,
        tasks_current=tasks,
        cgroup_path=eff_cg,
        cgroup_verified=True,
        checked_utc=checked_utc,
        boot_id=boot_id,
        reason=None,
    )


def is_unit_confirmed_inactive(
    systemctl_path: str | None,
    unit_name: str | None,
    *,
    expected_cgroup: str | None = None,
    require_cgroup_path: bool = False,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> tuple[bool, str | None]:
    """Fail-closed check confirming a named unit (and known cgroup) is inactive."""
    ev = verify_unit_stop_evidence(
        systemctl_path,
        unit_name,
        expected_cgroup=expected_cgroup,
        require_loaded_unit=False,
        require_cgroup_path=require_cgroup_path,
        cgroup_root=cgroup_root,
    )
    return ev.verified_inactive, ev.reason


def _force_stop_unit(  # noqa: PLR0913
    systemctl_path: str,
    unit_name: str,
    *,
    expected_cgroup: str | None = None,
    require_cgroup_path: bool = True,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    wait_timeout_sec: float = 2.0,
) -> tuple[bool, str | None]:
    """Terminate transient unit cgroup and confirm inactivity/cgroup absence."""
    ev = verify_unit_stop_evidence(
        systemctl_path,
        unit_name,
        expected_cgroup=expected_cgroup,
        require_cgroup_path=require_cgroup_path,
        cgroup_root=cgroup_root,
    )
    if ev.verified_inactive:
        return True, None
    last_reason = ev.reason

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
        except (subprocess.TimeoutExpired, OSError) as exc:
            last_reason = f"systemctl stop/kill error: {exc}"

    deadline = time.monotonic() + wait_timeout_sec
    while time.monotonic() < deadline:
        ev = verify_unit_stop_evidence(
            systemctl_path,
            unit_name,
            expected_cgroup=expected_cgroup,
            require_cgroup_path=require_cgroup_path,
            cgroup_root=cgroup_root,
        )
        if ev.verified_inactive:
            return True, None
        last_reason = ev.reason
        time.sleep(0.05)
    ev = verify_unit_stop_evidence(
        systemctl_path,
        unit_name,
        expected_cgroup=expected_cgroup,
        require_cgroup_path=require_cgroup_path,
        cgroup_root=cgroup_root,
    )
    if ev.verified_inactive:
        return True, None
    return False, ev.reason or last_reason or (
        f"Unit {unit_name} stop/cgroup absence unconfirmed"
    )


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


def _write_best_effort_record(  # noqa: PLR0913
    record_dir: Path | None,
    sandbox_id: str,
    result: SandboxResult,
    started_utc: str,
    finished_utc: str,
    *,
    max_record_files: int = MAX_RECORD_FILES_PER_DIR,
) -> tuple[bool, str | None, str | None]:
    """Write bounded redacted metadata without ever deleting or overwriting files."""
    if record_dir is None:
        return False, None, None
    try:
        if record_dir.is_symlink():
            raise OSError(
                f"Refusing to write sandbox record into symlink: {record_dir}"
            )
        record_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(record_dir, 0o700)
        st = os.lstat(record_dir)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise OSError(f"Untrusted sandbox record directory: {record_dir}")

        existing_count = sum(1 for _ in record_dir.glob("*.sandbox.json"))
        if max_record_files > 0 and existing_count >= max_record_files:
            return (
                False,
                None,
                f"Record directory file cap reached ({existing_count}/"
                f"{max_record_files}); existing files preserved",
            )

        record_path = record_dir / f"{sandbox_id}.sandbox.json"
        if record_path.is_symlink() or record_path.exists():
            raise OSError(
                f"Refusing to overwrite existing/symlink record: {record_path}"
            )
        rel_display = record_path.name
        if len(rel_display) > MAX_RESULTS_PATH_CHARS:
            rel_display = rel_display[:MAX_RESULTS_PATH_CHARS]
        payload = {
            **result.to_metadata_dict(),
            "started_utc": started_utc,
            "finished_utc": finished_utc,
            "results_path": rel_display,
        }
        encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        if len(encoded) > MAX_RECORD_BYTES:
            return (
                False,
                None,
                f"Sandbox record exceeds {MAX_RECORD_BYTES} byte cap; write skipped",
            )
        tmp_path = record_dir / f".{sandbox_id}.{uuid4().hex}.tmp"
        fd = os.open(
            tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
        )
        try:
            os.write(fd, encoded)
        finally:
            os.close(fd)
        try:
            os.link(tmp_path, record_path)
        finally:
            tmp_path.unlink(missing_ok=True)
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
        record_dir,
        sandbox_id,
        base,
        started_utc,
        finished_utc,
        max_record_files=MAX_RECORD_FILES_PER_DIR,
    )
    return replace(
        base,
        record_written=written,
        results_path=rel_path,
        record_warning=warn,
    )


@dataclass(frozen=True)
class _ExecutionOutcome:
    status: str
    returncode: int | None
    timed_out: bool
    command_executed: bool
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    refusal_reason: str | None
    unit_launched: bool
    cleanup_confirmed: bool
    cleanup_error: str | None
    cgroup_path: str | None = None
    stop_evidence: StopEvidence | None = None
    submission_status: str = "resolved"  # not_sent | resolved | uncertain
    manager_acknowledged: bool = False


def _create_run_marker_file(ledger_dir: Path, sandbox_id: str) -> Path:
    markers_dir = ledger_dir / "markers"
    if markers_dir.is_symlink():
        raise OSError(f"Markers directory must not be a symlink: {markers_dir}")
    markers_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(markers_dir, 0o700)
    st = os.lstat(markers_dir)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise OSError(f"Untrusted markers directory: {markers_dir}")
    marker_path = markers_dir / f"{sandbox_id}.marker"
    fd = os.open(marker_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    return marker_path


def _read_marker_lines(marker_path: Path) -> tuple[list[str] | None, str | None]:
    try:
        fd = os.open(marker_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        return None, f"Cannot open run start marker: {exc}"
    try:
        chunks: list[bytes] = []
        total = 0
        while total < 4096:
            buf = os.read(fd, 1024)
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        return [ln.strip() for ln in text.splitlines() if ln.strip()], None
    except OSError as exc:
        return None, f"Cannot read run start marker: {exc}"
    finally:
        os.close(fd)


def _extract_acknowledged_cgroup_path(
    marker_lines: list[str] | None, start_nonce: str, unit_name: str
) -> str | None:
    """Return exact cgroup path ONLY when authenticated MANAGER_ACK matches unit."""
    if not marker_lines:
        return None
    ack_prefix = f"MANAGER_ACK:{start_nonce}:"
    for ln in marker_lines:
        if ln.startswith(ack_prefix):
            val = ln[len(ack_prefix) :].strip()
            if _is_trusted_unit_cgroup_path(val, unit_name):
                return val
    return None


def _extract_cgroup_path(
    marker_lines: list[str] | None, start_nonce: str, unit_name: str | None = None
) -> str | None:
    if not marker_lines:
        return None
    prefix = f"CGROUP_PATH:{start_nonce}:"
    for ln in marker_lines:
        if ln.startswith(prefix):
            val = ln[len(prefix) :].strip()
            if unit_name is not None:
                if _is_trusted_unit_cgroup_path(val, unit_name):
                    return val
            elif val.startswith("/") and ".." not in Path(val).parts:
                return val
    return None


def _classify_execution_outcome(  # noqa: PLR0911, PLR0913
    *,
    marker_lines: list[str] | None,
    marker_err: str | None,
    start_nonce: str,
    returncode: int | None,
    timed_out: bool,
    stderr: str,
) -> tuple[str, bool, str | None]:
    """Classify execution status from positive start marker using fixed reasons.

    Never embeds raw ``stderr`` into ``refusal_reason`` (which may be persisted).
    Ambiguous no-marker outcomes and SIGKILL exits without positive OOM proof are
    classified as ``unknown`` rather than guessing a loose cause label.
    """
    _ = stderr  # intentionally excluded from persisted refusal_reason
    if marker_lines is None:
        return (
            "unknown",
            False,
            "sandbox_start_marker_unreadable"
            if marker_err
            else "sandbox_start_marker_missing",
        )

    cgroup_fail_prefix = f"CGROUP_FAIL:{start_nonce}:"
    mount_fail_prefix = f"MOUNT_FAIL:{start_nonce}:"
    cgroup_ok_line = f"CGROUP_OK:{start_nonce}"
    started_line = f"STARTED:{start_nonce}"

    for ln in marker_lines:
        if ln.startswith(cgroup_fail_prefix):
            return (
                "refused",
                False,
                "sandbox_per_unit_cgroup_or_scratch_validation_failed",
            )
        if ln.startswith(mount_fail_prefix):
            return (
                "refused",
                False,
                "sandbox_per_run_mount_containment_validation_failed",
            )

    if started_line in marker_lines:
        if timed_out:
            return "timed_out", True, None
        if returncode == 0:
            return "completed", True, None
        if returncode in {137, -9}:
            return "unknown", True, "sandbox_sigkill_cause_unknown"
        if returncode is None:
            return "unknown", True, "sandbox_process_returncode_unavailable"
        return "failed", True, None

    if cgroup_ok_line in marker_lines:
        if timed_out:
            return (
                "unknown",
                False,
                "sandbox_timed_out_during_bwrap_setup_before_exec",
            )
        return (
            "refused",
            False,
            "sandbox_bwrap_setup_or_marker_write_failed_before_exec",
        )

    # Without any positive pre-exec/fail marker, execution status is ambiguous.
    return (
        "unknown",
        False,
        "sandbox_execution_ambiguous_missing_marker",
    )


def _execute_systemd_bwrap(  # noqa: PLR0913, PLR0915
    cmd: list[str],
    *,
    systemctl_path: str,
    unit_name: str,
    timeout_sec: float,
    marker_path: Path,
    start_nonce: str,
    on_acknowledged: Callable[[str], Any] | None = None,
) -> _ExecutionOutcome:
    """Run bounded-drain systemd+bwrap unit and collect verified StopEvidence."""
    timed_out = False
    returncode: int | None = None
    submission_resolved = False
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_trunc = [False]
    err_trunc = [False]

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
        )
    except OSError as exc:
        try:
            marker_path.unlink(missing_ok=True)
        except OSError:
            pass
        return _ExecutionOutcome(
            status="refused",
            returncode=None,
            timed_out=False,
            command_executed=False,
            stdout="",
            stderr=str(exc),
            stdout_truncated=False,
            stderr_truncated=False,
            refusal_reason="sandbox_popen_failed_before_launch",
            unit_launched=False,
            cleanup_confirmed=True,
            cleanup_error=None,
            cgroup_path=None,
            stop_evidence=None,
            submission_status="not_sent",
            manager_acknowledged=False,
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

    done_event = threading.Event()
    ack_recorded_cg: list[str] = []

    def _observe_ack() -> None:
        while not done_event.wait(0.025):
            lines, _ = _read_marker_lines(marker_path)
            obs = _extract_acknowledged_cgroup_path(lines, start_nonce, unit_name)
            if obs is not None:
                ack_recorded_cg.append(obs)
                if on_acknowledged is not None:
                    try:
                        on_acknowledged(obs)
                    except Exception:
                        pass
                return

    t_ack = threading.Thread(target=_observe_ack, daemon=True)
    t_ack.start()

    cleanup_confirmed = False
    cleanup_error: str | None = None
    cgroup_path: str | None = None
    manager_acknowledged = False
    stop_evidence: StopEvidence | None = None
    marker_lines: list[str] | None = None
    marker_err: str | None = None
    live_obs_cg: str | None = None
    try:
        returncode = proc.wait(timeout=timeout_sec)
        submission_resolved = True
    except subprocess.TimeoutExpired:
        timed_out = True
        pre_lines, _ = _read_marker_lines(marker_path)
        live_obs_cg = _extract_acknowledged_cgroup_path(
            pre_lines, start_nonce, unit_name
        )
        if live_obs_cg is None:
            live_info = inspect_unit_state(systemctl_path, unit_name)
            live_cg = live_info.get("ControlGroup", "")
            if live_info.get("LoadState") == "loaded" and _is_trusted_unit_cgroup_path(
                live_cg, unit_name
            ):
                live_obs_cg = live_cg
        _force_stop_unit(
            systemctl_path,
            unit_name,
            expected_cgroup=live_obs_cg,
            require_cgroup_path=bool(live_obs_cg),
        )
        try:
            proc.kill()
        except OSError:
            pass
        try:
            returncode = proc.wait(timeout=3.0)
            submission_resolved = True
        except subprocess.TimeoutExpired:
            returncode = None
            submission_resolved = False
    finally:
        done_event.set()
        t_ack.join(timeout=0.5)
        marker_lines, marker_err = _read_marker_lines(marker_path)
        ack_cg = _extract_acknowledged_cgroup_path(marker_lines, start_nonce, unit_name)
        if ack_cg is None and ack_recorded_cg:
            ack_cg = ack_recorded_cg[0]
        if ack_cg is None and live_obs_cg is not None:
            ack_cg = live_obs_cg
        if ack_cg is None:
            post_info = inspect_unit_state(systemctl_path, unit_name)
            post_cg = post_info.get("ControlGroup", "")
            if post_info.get("LoadState") == "loaded" and _is_trusted_unit_cgroup_path(
                post_cg, unit_name
            ):
                ack_cg = post_cg

        if ack_cg is not None:
            manager_acknowledged = True
            cgroup_path = ack_cg
            if not ack_recorded_cg and on_acknowledged is not None:
                try:
                    on_acknowledged(ack_cg)
                except Exception:
                    pass
        else:
            # Record any unacknowledged marker cgroup only if trusted; never mark ack.
            cgroup_path = _extract_cgroup_path(marker_lines, start_nonce, unit_name)

        if submission_resolved and manager_acknowledged and cgroup_path is not None:
            cleanup_confirmed, cleanup_error = _force_stop_unit(
                systemctl_path,
                unit_name,
                expected_cgroup=cgroup_path,
                require_cgroup_path=True,
            )
            if cleanup_confirmed:
                stop_evidence = verify_unit_stop_evidence(
                    systemctl_path,
                    unit_name,
                    expected_cgroup=cgroup_path,
                    require_cgroup_path=True,
                )
                if not stop_evidence.verified_inactive:
                    cleanup_confirmed = False
                    cleanup_error = stop_evidence.reason
        else:
            # Best-effort stop so nothing lingers, but NEVER confirm release without
            # resolved submission + authenticated manager ack + exact trusted cgroup.
            _force_stop_unit(
                systemctl_path,
                unit_name,
                expected_cgroup=cgroup_path,
                require_cgroup_path=False,
            )
            cleanup_confirmed = False
            stop_evidence = None
            if not submission_resolved:
                cleanup_error = (
                    f"Launcher submission for {unit_name} did not conclusively resolve"
                )
            else:
                cleanup_error = (
                    f"Unit {unit_name} lacks authenticated manager acknowledgement "
                    "and exact trusted cgroup path; retaining reservation"
                )
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        try:
            marker_path.unlink(missing_ok=True)
        except OSError:
            pass

    stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(err_chunks).decode("utf-8", errors="replace")
    status, command_executed, refusal_reason = _classify_execution_outcome(
        marker_lines=marker_lines,
        marker_err=marker_err,
        start_nonce=start_nonce,
        returncode=returncode,
        timed_out=timed_out,
        stderr=stderr,
    )
    return _ExecutionOutcome(
        status=status,
        returncode=returncode,
        timed_out=timed_out,
        command_executed=command_executed,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=out_trunc[0],
        stderr_truncated=err_trunc[0],
        refusal_reason=refusal_reason,
        unit_launched=True,
        cleanup_confirmed=cleanup_confirmed,
        cleanup_error=cleanup_error,
        cgroup_path=cgroup_path,
        stop_evidence=stop_evidence,
        submission_status="resolved" if submission_resolved else "uncertain",
        manager_acknowledged=manager_acknowledged,
    )


def _preflight_validate(
    argv: Sequence[str],
    eff_limits: SandboxLimits,
    inputs: Sequence[SandboxInputMount],
    backend_config: SandboxBackendConfig | None,
) -> tuple[list[tuple[Path, str]], SandboxBackendStatus | None, str | None]:
    if (
        not argv
        or not argv[0]
        or any(not isinstance(a, str) or "\x00" in a for a in argv)
    ):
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


def run_sandbox(  # noqa: PLR0913, PLR0915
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

    assert backend.bwrap_path is not None
    assert backend.systemctl_path is not None
    # Record named transient unit identity BEFORE launch.
    unit_name = f"ai-research-{sandbox_id}.service"
    eff_admission_dir = (
        admission_dir if admission_dir is not None else default_admission_dir()
    )
    ledger = SandboxAdmissionLedger(
        eff_admission_dir,
        ceilings=aggregate_ceilings,
        systemctl_path=backend.systemctl_path,
    )
    admitted, admission_reason = ledger.acquire(
        sandbox_id, eff_limits, unit_name=unit_name
    )
    if not admitted:
        return _refuse(admission_reason or "Aggregate admission denied")

    start_nonce = uuid4().hex
    try:
        marker_path = _create_run_marker_file(eff_admission_dir, sandbox_id)
    except OSError as exc:
        ledger.abort_pre_launch(sandbox_id)
        return _refuse(f"Cannot prepare trusted pre-exec marker file: {exc}")

    marked_submitting, sub_mark_err = ledger.mark_submitting(sandbox_id)
    if not marked_submitting:
        try:
            marker_path.unlink(missing_ok=True)
        except OSError:
            pass
        return _refuse(sub_mark_err or "Cannot transition reservation to submitting")

    bwrap_cmd = _build_bwrap_args(
        backend.bwrap_path,
        argv,
        mounts,
        start_nonce=start_nonce,
        limits=eff_limits,
    )
    full_cmd = _build_systemd_command(
        backend,
        unit_name,
        eff_limits,
        bwrap_cmd,
        marker_path=marker_path,
        start_nonce=start_nonce,
    )

    try:
        outcome = _execute_systemd_bwrap(
            full_cmd,
            systemctl_path=backend.systemctl_path,
            unit_name=unit_name,
            timeout_sec=eff_limits.timeout_sec,
            marker_path=marker_path,
            start_nonce=start_nonce,
            on_acknowledged=lambda cg: ledger.record_launch_acknowledged(
                sandbox_id, cgroup_path=cg
            ),
        )
    except BaseException:
        # On supervisor abnormality, NEVER casually release the reservation;
        # capture any acknowledged cgroup identity, attempt unit stop, and retain slot.
        exc_lines, _ = _read_marker_lines(marker_path)
        exc_cg = _extract_acknowledged_cgroup_path(exc_lines, start_nonce, unit_name)
        if exc_cg is None:
            exc_info = inspect_unit_state(backend.systemctl_path, unit_name)
            cand_cg = exc_info.get("ControlGroup", "")
            if exc_info.get("LoadState") == "loaded" and _is_trusted_unit_cgroup_path(
                cand_cg, unit_name
            ):
                exc_cg = cand_cg
        _stopped_ok, stop_err = _force_stop_unit(
            backend.systemctl_path,
            unit_name,
            expected_cgroup=exc_cg,
            require_cgroup_path=bool(exc_cg),
        )
        ledger.mark_unconfirmed(
            sandbox_id,
            error=stop_err or "supervisor_interrupted_or_failed",
            cleanup_status="supervisor_error",
            cgroup_path=exc_cg,
            manager_acknowledged=bool(exc_cg),
        )
        try:
            marker_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    if not outcome.unit_launched and outcome.submission_status == "not_sent":
        # Popen failed before any launch request was sent to systemd-run.
        released, release_err = ledger.abort_unsubmitted(sandbox_id)
        if released:
            cleanup_status = "not_started"
            cleanup_error = None
        else:
            ledger.mark_unconfirmed(sandbox_id, error=release_err)
            cleanup_status = "release_failed"
            cleanup_error = release_err
    elif (
        outcome.submission_status == "resolved"
        and outcome.manager_acknowledged
        and outcome.cgroup_path is not None
        and outcome.cleanup_confirmed
        and outcome.stop_evidence is not None
    ):
        ack_ok, ack_err = ledger.record_launch_acknowledged(
            sandbox_id, cgroup_path=outcome.cgroup_path
        )
        if not ack_ok:
            ledger.mark_unconfirmed(
                sandbox_id,
                error=ack_err,
                cgroup_path=outcome.cgroup_path,
                manager_acknowledged=False,
            )
            cleanup_status = "release_failed"
            cleanup_error = ack_err
        else:
            released, release_err = ledger.release_after_verified_stop(
                sandbox_id, evidence=outcome.stop_evidence
            )
            if released:
                cleanup_status = "confirmed_inactive"
                cleanup_error = None
                _reset_failed_unit_best_effort(backend.systemctl_path, unit_name)
            else:
                ledger.mark_unconfirmed(
                    sandbox_id,
                    error=release_err,
                    cgroup_path=outcome.cgroup_path,
                    manager_acknowledged=True,
                )
                cleanup_status = "release_failed"
                cleanup_error = release_err
    else:
        # Keep reservation whenever submission, manager ack, or exact cgroup stop is
        # unconfirmed so subsequent runs cannot reuse potentially live capacity.
        ledger.mark_unconfirmed(
            sandbox_id,
            error=outcome.cleanup_error,
            cgroup_path=outcome.cgroup_path,
            manager_acknowledged=outcome.manager_acknowledged,
        )
        cleanup_status = "unconfirmed_stop"
        cleanup_error = (
            outcome.cleanup_error or f"Unit {unit_name} stop/cgroup absence unconfirmed"
        )

    finished_utc = datetime.now(UTC).isoformat()
    ok = (
        outcome.command_executed
        and outcome.status == "completed"
        and outcome.returncode == 0
        and not outcome.timed_out
        and cleanup_status == "confirmed_inactive"
    )
    base = SandboxResult(
        sandbox_id=sandbox_id,
        run_mode=RunMode.SANDBOX.value,
        status=outcome.status,
        ok=ok,
        command_executed=outcome.command_executed,
        returncode=outcome.returncode,
        timed_out=outcome.timed_out,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        command_redacted=redacted_cmd,
        limits=eff_limits.to_dict(),
        git_state=git_state,
        unit_name=unit_name,
        stdout=outcome.stdout,
        stderr=outcome.stderr,
        stdout_truncated=outcome.stdout_truncated,
        stderr_truncated=outcome.stderr_truncated,
        refusal_reason=outcome.refusal_reason,
        cleanup_status=cleanup_status,
        cleanup_error=cleanup_error,
    )
    if not record_enabled or record_dir is None:
        return base

    written, rel_path, warn = _write_best_effort_record(
        record_dir,
        sandbox_id,
        base,
        started_utc,
        finished_utc,
        max_record_files=MAX_RECORD_FILES_PER_DIR,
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
