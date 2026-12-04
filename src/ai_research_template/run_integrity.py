"""Run integrity, immutability guards, provenance capture, and verification."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import platform
import re
import subprocess
import sys
import threading
import weakref
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

MANIFEST_FILENAME = "manifest.json"
STATE_FILENAME = "state.json"
LOCK_FILENAME = ".run.lock"
IMMUTABILITY_SCOPE = "api_enforced_not_os_root"
RUN_STATES = frozenset({"incomplete", "failed", "completed"})
RUN_MODES = frozenset({"sandbox", "exploration", "confirmation", "unknown"})
_INTERNAL_FILES = frozenset({MANIFEST_FILENAME, STATE_FILENAME, LOCK_FILENAME})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class RunImmutabilityError(PermissionError):
    """Raised when an API call attempts to mutate a finalized run."""


class RunPathError(ValueError):
    """Raised when a run path escapes its boundary or traverses a symlink."""


class RunVerificationError(ValueError):
    """Raised when a run fails integrity verification."""


@dataclass(frozen=True)
class ProvenanceOptions:
    """Optional structured provenance inputs for ``run_provenance``."""

    seeds: list[int] | None = None
    inputs: list[dict[str, Any] | str | Path] | None = None
    backend: str | dict[str, Any] | None = None
    aggregation_parents: list[str] | None = None
    layer: str | None = None
    run_mode: str | None = None
    external_dependencies: dict[str, Any] | None = None


@dataclass(frozen=True)
class RunVerificationReport:
    """Read-only verification summary for a run directory."""

    run_dir: Path
    ok: bool
    run_state: str
    schema_version: int | None
    compatibility_mode: str
    checked_artifacts: int
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    run_mode: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_dir": str(self.run_dir),
            "ok": self.ok,
            "run_state": self.run_state,
            "run_mode": self.run_mode,
            "schema_version": self.schema_version,
            "compatibility_mode": self.compatibility_mode,
            "checked_artifacts": self.checked_artifacts,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class ResumeDecision:
    """Outcome of resuming an incomplete run or branching a new run."""

    action: str
    run_dir: Path
    parent_run_id: str | None
    reason: str


@dataclass
class _ActiveLockEntry:
    depth: int = 0
    fd: int | None = None


_REGISTRY_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_LOCKS = threading.local()
_MANAGED_HANDLERS: dict[Path, weakref.WeakSet[RunGuardedFileHandler]] = {}


def _get_path_lock(canonical_dir: Path) -> threading.RLock:
    with _REGISTRY_GUARD:
        lock = _PATH_LOCKS.get(canonical_dir)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[canonical_dir] = lock
        return lock


def _thread_entries() -> dict[Path, _ActiveLockEntry]:
    entries = getattr(_THREAD_LOCKS, "entries", None)
    if entries is None:
        entries = {}
        _THREAD_LOCKS.entries = entries
    return entries


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _assert_no_symlink_components(path: Path, boundary: Path | None = None) -> None:
    """Reject symlinks at ``path`` and every component within ``boundary``."""
    if path.is_symlink():
        raise RunPathError(f"Symlink path is not allowed: {path}")
    if boundary is not None:
        if boundary.is_symlink():
            raise RunPathError(f"Symlink boundary is not allowed: {boundary}")
        current = boundary
        rel = path.relative_to(boundary)
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                raise RunPathError(f"Symlink component is not allowed: {current}")


def validate_experiment_name(experiment_name: str) -> str:
    """Validate that an experiment name is a single safe directory name."""
    if (
        not experiment_name
        or experiment_name in {".", ".."}
        or "/" in experiment_name
        or "\\" in experiment_name
        or "\x00" in experiment_name
    ):
        raise RunPathError(f"Invalid experiment name: {experiment_name!r}")
    return experiment_name


def validate_run_dir(output_dir: Path) -> Path:
    """Validate that ``output_dir`` is not a symlink and return its resolved path."""
    if "\x00" in str(output_dir):
        raise RunPathError(f"Invalid run directory path: {output_dir}")
    if output_dir.is_symlink():
        raise RunPathError(f"Run directory must not be a symlink: {output_dir}")
    return output_dir.resolve()


def resolve_confined_path(root: Path, relative_path: str | Path) -> Path:
    """Resolve ``relative_path`` strictly inside ``root`` with symlink rejection."""
    raw = str(relative_path)
    if not raw or "\x00" in raw:
        raise RunPathError(f"Invalid relative path: {relative_path!r}")
    rel = Path(raw)
    if rel.is_absolute():
        raise RunPathError(f"Absolute path is not allowed: {relative_path!r}")
    if any(part in {"", ".", ".."} for part in rel.parts):
        raise RunPathError(f"Path traversal is not allowed: {relative_path!r}")

    canonical_root = validate_run_dir(root)
    candidate = canonical_root
    for part in rel.parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise RunPathError(f"Symlink component is not allowed: {candidate}")
    resolved = candidate.resolve()
    if not _is_relative_to(resolved, canonical_root):
        raise RunPathError(f"Path escapes root directory: {relative_path!r}")
    return resolved


@contextmanager
def run_lock(output_dir: Path) -> Generator[Path]:
    """Acquire an intra-process and inter-process exclusive lock for a run directory."""
    canonical_dir = validate_run_dir(output_dir)
    if not canonical_dir.exists():
        raise FileNotFoundError(f"Run directory does not exist: {output_dir}")
    if not canonical_dir.is_dir():
        raise RunPathError(f"Run path is not a directory: {output_dir}")

    lock_path = canonical_dir / LOCK_FILENAME
    if lock_path.is_symlink():
        raise RunPathError(f"Lock file must not be a symlink: {lock_path}")

    thread_lock = _get_path_lock(canonical_dir)
    entries = _thread_entries()
    with thread_lock:
        entry = entries.get(canonical_dir)
        if entry is None:
            entry = _ActiveLockEntry()
            entries[canonical_dir] = entry

        if entry.depth == 0:
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(lock_path, flags, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except Exception:
                os.close(fd)
                raise
            entry.fd = fd
        entry.depth += 1
        try:
            yield canonical_dir
        finally:
            entry.depth -= 1
            if entry.depth == 0:
                fd_to_close = entry.fd
                entry.fd = None
                entries.pop(canonical_dir, None)
                if fd_to_close is not None:
                    try:
                        fcntl.flock(fd_to_close, fcntl.LOCK_UN)
                    finally:
                        os.close(fd_to_close)


def _read_state_unlocked(canonical_dir: Path) -> dict[str, Any] | None:
    state_path = canonical_dir / STATE_FILENAME
    if state_path.is_symlink():
        raise RunPathError(f"State file must not be a symlink: {state_path}")
    if not state_path.exists():
        return None
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise RunVerificationError(f"Expected JSON object in {state_path}")
    return loaded


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    if target.is_symlink():
        raise RunPathError(f"Refusing to overwrite symlink: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{uuid4().hex}.tmp"
    try:
        with tmp_path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _atomic_write_json(
    target: Path, payload: dict[str, Any], *, indent: int = 2
) -> None:
    encoded = (json.dumps(payload, indent=indent, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    _atomic_write_bytes(target, encoded)


def _assert_mutable_unlocked(canonical_dir: Path) -> None:
    manifest_path = canonical_dir / MANIFEST_FILENAME
    if manifest_path.is_symlink():
        raise RunPathError(f"Manifest path must not be a symlink: {manifest_path}")
    if manifest_path.exists():
        raise RunImmutabilityError(
            f"Run is already completed and immutable: {canonical_dir}"
        )
    state = _read_state_unlocked(canonical_dir)
    if state is not None and state.get("run_state") in {"completed", "failed"}:
        run_state = state.get("run_state")
        raise RunImmutabilityError(
            f"Run is finalized ({run_state}) and immutable: {canonical_dir}"
        )


class RunGuardedFileHandler(logging.FileHandler):
    """FileHandler bound to a run lock that refuses writes after finalization.

    Lock ordering invariant across all threads:
      ALWAYS acquire ``run_lock(self._run_dir)`` BEFORE ``self.lock``.
    ``handle()`` acquires ``run_lock`` first and delegates to ``super().handle``,
    while ``complete_run`` / ``fail_run`` also hold ``run_lock`` before sealing.
    """

    def __init__(self, output_dir: Path, log_path: Path) -> None:
        self._run_dir = validate_run_dir(output_dir)
        self._sealed = False
        with run_lock(self._run_dir) as canonical_dir:
            _assert_mutable_unlocked(canonical_dir)
            resolved_log = self._validate_log_path_unlocked(canonical_dir, log_path)
            resolved_log.parent.mkdir(parents=True, exist_ok=True)
            super().__init__(resolved_log, encoding="utf-8")
            _register_handler(canonical_dir, self)

    @staticmethod
    def _validate_log_path_unlocked(canonical_dir: Path, log_path: Path) -> Path:
        if log_path.is_symlink():
            raise RunPathError(f"Log file must not be a symlink: {log_path}")
        if log_path.is_absolute():
            try:
                rel = log_path.relative_to(canonical_dir)
            except ValueError as exc:
                raise RunPathError(
                    f"Log path escapes run directory {canonical_dir}: {log_path}"
                ) from exc
            return resolve_confined_path(canonical_dir, rel)
        return resolve_confined_path(canonical_dir, log_path)

    @property
    def is_sealed(self) -> bool:
        return self._sealed

    def flush_unlocked(self) -> None:
        """Flush buffered log output while run_lock is held, without sealing."""
        self.acquire()
        try:
            if not self._sealed and self.stream is not None:
                self.stream.flush()
        finally:
            self.release()

    def seal_unlocked(self) -> None:
        """Flush, close, and permanently seal this handler while run_lock is held."""
        self.acquire()
        try:
            self._sealed = True
            try:
                if self.stream is not None:
                    self.stream.flush()
            finally:
                super().close()
        finally:
            self.release()

    def handle(self, record: logging.LogRecord) -> bool:
        with run_lock(self._run_dir):
            return super().handle(record)

    def emit(self, record: logging.LogRecord) -> None:
        with run_lock(self._run_dir) as canonical_dir:
            if self._sealed:
                raise RunImmutabilityError(
                    f"Logger handler is sealed for finalized run: {canonical_dir}"
                )
            try:
                _assert_mutable_unlocked(canonical_dir)
            except RunImmutabilityError:
                self._sealed = True
                super().close()
                raise
            super().emit(record)
            if self.stream is not None:
                self.stream.flush()


def _register_handler(canonical_dir: Path, handler: RunGuardedFileHandler) -> None:
    with _REGISTRY_GUARD:
        bucket = _MANAGED_HANDLERS.get(canonical_dir)
        if bucket is None:
            bucket = weakref.WeakSet()
            _MANAGED_HANDLERS[canonical_dir] = bucket
        bucket.add(handler)


def flush_run_handlers(canonical_dir: Path) -> int:
    """Flush every active managed handler for ``canonical_dir`` without sealing."""
    with _REGISTRY_GUARD:
        handlers = list(_MANAGED_HANDLERS.get(canonical_dir, ()))
    flushed_count = 0
    for handler in handlers:
        handler.flush_unlocked()
        flushed_count += 1
    return flushed_count


def seal_run_handlers(canonical_dir: Path) -> int:
    """Flush, close, and seal every active managed handler for ``canonical_dir``."""
    with _REGISTRY_GUARD:
        handlers = list(_MANAGED_HANDLERS.get(canonical_dir, ()))
    sealed_count = 0
    for handler in handlers:
        handler.seal_unlocked()
        sealed_count += 1
    return sealed_count


def _discover_git_root(start_dir: Path) -> Path | None:
    """Walk upward from ``start_dir`` looking for a ``.git`` marker."""
    current = start_dir.resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _file_sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _capture_code_provenance(repository: Path | str | None) -> dict[str, Any]:
    repo_root = (
        Path(repository).resolve()
        if repository is not None
        else _discover_git_root(Path.cwd())
    )
    if repo_root is None or not (repo_root / ".git").exists():
        return {
            "status": "missing",
            "repository_root": str(repo_root) if repo_root is not None else None,
            "executing_commit": None,
            "git_dirty": None,
        }
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if commit.returncode != 0 or status.returncode != 0:
        return {
            "status": "unknown",
            "repository_root": str(repo_root),
            "executing_commit": None,
            "git_dirty": None,
        }
    return {
        "status": "present",
        "repository_root": str(repo_root),
        "executing_commit": commit.stdout.strip(),
        "git_dirty": bool(status.stdout),
    }


def _capture_file_record(path_value: str | Path | None) -> dict[str, Any]:
    if path_value is None:
        return {"status": "missing", "path": None, "sha256": None}
    path = Path(path_value)
    if not path.is_file():
        return {"status": "missing", "path": str(path), "sha256": None}
    try:
        return {
            "status": "present",
            "path": str(path),
            "sha256": _file_sha256(path),
        }
    except OSError:
        return {"status": "unknown", "path": str(path), "sha256": None}


def _capture_inputs(
    inputs: list[dict[str, Any] | str | Path] | None,
) -> list[dict[str, Any]]:
    if not inputs:
        return []
    records: list[dict[str, Any]] = []
    for item in inputs:
        if isinstance(item, dict):
            path_val = item.get("path")
            base = _capture_file_record(path_val)
            records.append(
                {
                    "name": item.get("name")
                    or (str(path_val) if path_val else "input"),
                    "path": base["path"],
                    "sha256": item.get("sha256") or base["sha256"],
                    "status": item.get("status") or base["status"],
                }
            )
        else:
            path = Path(item)
            base = _capture_file_record(path)
            records.append({"name": path.name, **base})
    return records


def build_provenance(
    config_path: str | None = None,
    *,
    repository: Path | str | None = None,
    source_sha: str | None = None,
    options: ProvenanceOptions | None = None,
) -> dict[str, Any]:
    """Capture structured v2 provenance while keeping v1 compatibility keys."""
    opts = options or ProvenanceOptions()
    code_info = _capture_code_provenance(repository)
    repo_root_str = code_info.get("repository_root")
    lock_candidate = (
        Path(repo_root_str) / "uv.lock"
        if repo_root_str is not None
        else Path.cwd() / "uv.lock"
    )
    lock_info = (
        _capture_file_record(lock_candidate)
        if lock_candidate.is_file()
        else {"status": "missing", "path": str(lock_candidate), "sha256": None}
    )
    config_info = _capture_file_record(config_path)

    if opts.seeds is None:
        seeds_info: dict[str, Any] = {"status": "missing", "values": None}
    else:
        seeds_info = {"status": "present", "values": list(opts.seeds)}

    if opts.backend is None:
        backend_info: dict[str, Any] = {
            "status": "missing",
            "name": None,
            "details": None,
        }
    elif isinstance(opts.backend, str):
        backend_info = {"status": "present", "name": opts.backend, "details": {}}
    else:
        backend_info = {
            "status": "present",
            "name": opts.backend.get("name", "unknown"),
            "details": dict(opts.backend),
        }

    source_info = (
        {"status": "present", "value": source_sha}
        if source_sha is not None
        else {"status": "missing", "value": None}
    )

    provenance: dict[str, Any] = {
        "schema_version": 2,
        "lock_sha256": lock_info["sha256"],
        "started_utc": datetime.now(UTC).isoformat(),
        "git_commit": code_info["executing_commit"],
        "git_dirty": code_info["git_dirty"],
        "source_sha": source_sha,
        "argv": list(sys.argv),
        "cwd": str(Path.cwd()),
        "config_path": config_path,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "layer": opts.layer,
        "provenance_fields": {
            "config": config_info,
            "seeds": seeds_info,
            "code": code_info,
            "source_snapshot": source_info,
            "lock": lock_info,
            "inputs": _capture_inputs(opts.inputs),
            "backend": backend_info,
            "runtime": {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "argv": list(sys.argv),
                "cwd": str(Path.cwd()),
            },
            "aggregation_parents": list(opts.aggregation_parents or []),
        },
    }
    if opts.run_mode is not None and opts.run_mode not in RUN_MODES:
        raise ValueError(
            f"Invalid run_mode: {opts.run_mode!r} (allowed: {sorted(RUN_MODES)})"
        )
    if opts.run_mode is not None:
        provenance["run_mode"] = opts.run_mode
    if opts.external_dependencies is not None:
        provenance["external_dependencies"] = dict(opts.external_dependencies)
    return provenance


def initialize_run_state(
    output_dir: Path,
    *,
    output_root: Path,
    experiment_name: str,
    parent_run_id: str | None = None,
) -> Path:
    """Create initial ``state.json`` exclusively for a freshly prepared run."""
    canonical_dir = validate_run_dir(output_dir)
    canonical_root = validate_run_dir(output_root)
    if not _is_relative_to(canonical_dir, canonical_root):
        raise RunPathError(
            f"Run directory {canonical_dir} is outside output_root {canonical_root}"
        )
    state_payload: dict[str, Any] = {
        "schema_version": 2,
        "run_id": canonical_dir.name,
        "run_state": "incomplete",
        "experiment_name": experiment_name,
        "output_root": str(canonical_root),
        "parent_run_id": parent_run_id,
        "created_utc": datetime.now(UTC).isoformat(),
        "updated_utc": datetime.now(UTC).isoformat(),
    }
    with run_lock(canonical_dir):
        _assert_mutable_unlocked(canonical_dir)
        state_path = canonical_dir / STATE_FILENAME
        if state_path.exists() or state_path.is_symlink():
            raise RunImmutabilityError(
                f"Refusing to re-initialize existing run state: {state_path}"
            )
        _atomic_write_json(state_path, state_payload)
    return canonical_dir / STATE_FILENAME


def save_artifact(
    output_dir: Path, relative_path: str | Path, data: bytes | str
) -> Path:
    """Atomically save a declared artifact under ``output_dir/artifacts/``."""
    canonical_dir = validate_run_dir(output_dir)
    if not canonical_dir.exists():
        raise FileNotFoundError(f"Run directory does not exist: {output_dir}")
    artifacts_root = canonical_dir / "artifacts"
    if artifacts_root.is_symlink():
        raise RunPathError(
            f"Artifacts directory must not be a symlink: {artifacts_root}"
        )

    encoded = data.encode("utf-8") if isinstance(data, str) else data
    with run_lock(canonical_dir):
        _assert_mutable_unlocked(canonical_dir)
        artifacts_root.mkdir(exist_ok=True)
        target = resolve_confined_path(artifacts_root, relative_path)
        _atomic_write_bytes(target, encoded)
    return target


def write_params_guarded(params: dict[str, Any], output_dir: Path) -> None:
    """Write ``params.json`` atomically under the run lock, refusing finalized runs."""
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object (dict)")
    if output_dir.is_symlink():
        raise RunPathError(f"Run directory must not be a symlink: {output_dir}")
    if not output_dir.exists():
        raise FileNotFoundError(f"Run directory does not exist: {output_dir}")
    with run_lock(output_dir) as canonical_dir:
        _assert_mutable_unlocked(canonical_dir)
        _atomic_write_json(canonical_dir / "params.json", params, indent=4)


def write_results_guarded(results: dict[str, Any], output_dir: Path) -> None:
    """Write ``metrics.json`` atomically under the run lock, refusing finalized runs."""
    if not isinstance(results, dict):
        raise ValueError("results must be a JSON object (dict)")
    if output_dir.is_symlink():
        raise RunPathError(f"Run directory must not be a symlink: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    with run_lock(output_dir) as canonical_dir:
        _assert_mutable_unlocked(canonical_dir)
        _atomic_write_json(canonical_dir / "metrics.json", results, indent=4)


def _collect_artifact_inventory(canonical_dir: Path) -> list[dict[str, Any]]:
    """Collect relative path, byte size, and SHA-256 for all declared run artifacts."""
    entries: list[dict[str, Any]] = []
    for root_str, dirnames, filenames in os.walk(canonical_dir, followlinks=False):
        root_path = Path(root_str)
        for dirname in list(dirnames):
            dir_candidate = root_path / dirname
            if dir_candidate.is_symlink():
                raise RunPathError(f"Symlink directory inside run: {dir_candidate}")
        dirnames.sort()
        for filename in sorted(filenames):
            file_path = root_path / filename
            if file_path.is_symlink():
                raise RunPathError(f"Symlink file inside run: {file_path}")
            rel = file_path.relative_to(canonical_dir)
            rel_posix = rel.as_posix()
            if rel_posix in _INTERNAL_FILES:
                continue
            if filename.startswith(".") and filename.endswith(".tmp"):
                continue
            if rel_posix == "params.json":
                role = "params"
            elif rel_posix == "metrics.json":
                role = "metrics"
            elif rel.parts[0] == "artifacts":
                role = "artifact"
            elif rel.parts[0] == "logs":
                role = "log"
            else:
                role = "extra"
            entries.append(
                {
                    "path": rel_posix,
                    "size_bytes": file_path.stat().st_size,
                    "sha256": _file_sha256(file_path),
                    "role": role,
                }
            )
    entries.sort(key=lambda item: item["path"])
    return entries


def _resolve_latest_targets(
    canonical_dir: Path,
    state: dict[str, Any] | None,
    explicit_output_root: Path | None,
) -> list[Path]:
    """Return allowed ``latest`` symlink paths strictly inside explicit output_root."""
    boundary: Path | None = None
    if explicit_output_root is not None:
        boundary = validate_run_dir(explicit_output_root)
    elif state is not None and isinstance(state.get("output_root"), str):
        boundary = Path(state["output_root"]).resolve()

    if boundary is None:
        return []
    if not _is_relative_to(canonical_dir, boundary):
        return []

    targets: list[Path] = []
    exp_parent = canonical_dir.parent
    if _is_relative_to(exp_parent, boundary) and exp_parent != canonical_dir:
        targets.append(exp_parent / "latest")
    if boundary != canonical_dir and (boundary / "latest") not in targets:
        targets.append(boundary / "latest")
    return targets


def _update_latest_symlink_safe(latest_link: Path, target_dir: Path) -> None:
    temporary_link = latest_link.with_name(f".latest-{uuid4().hex}")
    try:
        temporary_link.symlink_to(
            target_dir.relative_to(latest_link.parent), target_is_directory=True
        )
        temporary_link.replace(latest_link)
    except OSError:
        temporary_link.unlink(missing_ok=True)


def complete_run_guarded(
    output_dir: Path,
    provenance: dict[str, Any],
    *,
    output_root: Path | str | None = None,
) -> dict[str, Any]:
    """Finalize and atomically publish ``manifest.json`` under the run lock."""
    explicit_root = Path(output_root) if output_root is not None else None
    with run_lock(output_dir) as canonical_dir:
        manifest_path = canonical_dir / MANIFEST_FILENAME
        if manifest_path.is_symlink():
            raise RunPathError(f"Manifest path must not be a symlink: {manifest_path}")
        if manifest_path.exists():
            raise FileExistsError(f"Run manifest already exists: {manifest_path}")

        state = _read_state_unlocked(canonical_dir)
        if state is not None and state.get("run_state") == "failed":
            raise RunImmutabilityError(f"Cannot complete a failed run: {canonical_dir}")

        for filename in ("params.json", "metrics.json"):
            path = canonical_dir / filename
            if path.is_symlink():
                raise RunPathError(f"Symlink file is not allowed: {path}")
            with path.open(encoding="utf-8") as file:
                if not isinstance(json.load(file), dict):
                    raise ValueError(f"Expected a JSON object in {path}")

        # Flush managed logs before hashing without sealing so failed
        # pre-publication checks leave an incomplete run's logger usable.
        flush_run_handlers(canonical_dir)
        inventory = _collect_artifact_inventory(canonical_dir)
        finished_utc = datetime.now(UTC).isoformat()

        raw_run_mode = provenance.get("run_mode")
        if raw_run_mode is not None and (
            not isinstance(raw_run_mode, str) or raw_run_mode not in RUN_MODES
        ):
            raise ValueError(
                f"Invalid provenance run_mode: {raw_run_mode!r} "
                f"(allowed: {sorted(RUN_MODES)})"
            )

        manifest: dict[str, Any] = {
            **provenance,
            "schema_version": 2,
            "run_state": "completed",
            "run_id": canonical_dir.name,
            "finished_utc": finished_utc,
            "params": "params.json",
            "metrics": "metrics.json",
            "artifacts": inventory,
            "immutability_scope": IMMUTABILITY_SCOPE,
        }
        if state is not None and state.get("parent_run_id") is not None:
            manifest.setdefault("parent_run_id", state["parent_run_id"])

        pending = canonical_dir / f".manifest-{uuid4().hex}.tmp"
        try:
            with pending.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            # Single commit point: exclusive link publishes completion atomically.
            os.link(pending, manifest_path)
        finally:
            pending.unlink(missing_ok=True)

        # Seal managed handlers only after the commit point succeeds.
        seal_run_handlers(canonical_dir)

        updated_state = {
            **(state or {}),
            "schema_version": 2,
            "run_id": canonical_dir.name,
            "run_state": "completed",
            "finished_utc": finished_utc,
            "updated_utc": finished_utc,
        }
        if raw_run_mode is not None:
            updated_state["run_mode"] = raw_run_mode
        _atomic_write_json(canonical_dir / STATE_FILENAME, updated_state)

        for latest_link in _resolve_latest_targets(canonical_dir, state, explicit_root):
            _update_latest_symlink_safe(latest_link, canonical_dir)

    return manifest


def fail_run(
    output_dir: Path,
    provenance: dict[str, Any],
    reason: str,
    *,
    error_type: str | None = None,
) -> Path:
    """Finalize an uncompleted run as ``failed`` without updating ``latest``."""
    with run_lock(output_dir) as canonical_dir:
        _assert_mutable_unlocked(canonical_dir)
        seal_run_handlers(canonical_dir)
        state = _read_state_unlocked(canonical_dir) or {}
        now_utc = datetime.now(UTC).isoformat()
        raw_run_mode = provenance.get("run_mode")
        if raw_run_mode is not None and (
            not isinstance(raw_run_mode, str) or raw_run_mode not in RUN_MODES
        ):
            raise ValueError(
                f"Invalid provenance run_mode: {raw_run_mode!r} "
                f"(allowed: {sorted(RUN_MODES)})"
            )
        failed_payload: dict[str, Any] = {
            **state,
            "schema_version": 2,
            "run_id": canonical_dir.name,
            "run_state": "failed",
            "failed_utc": now_utc,
            "updated_utc": now_utc,
            "failure": {
                "reason": reason,
                "error_type": error_type or "unknown",
            },
            "git_commit": provenance.get("git_commit"),
            "git_dirty": provenance.get("git_dirty"),
            "source_sha": provenance.get("source_sha"),
        }
        if raw_run_mode is not None:
            failed_payload["run_mode"] = raw_run_mode
        target = canonical_dir / STATE_FILENAME
        _atomic_write_json(target, failed_payload)
        return target


def _verify_v1_manifest(
    canonical_dir: Path,
    manifest: dict[str, Any],
    errors: list[str],
    warnings: list[str],
) -> int:
    checked = 0
    for key in ("params", "metrics"):
        rel = manifest.get(key)
        if not isinstance(rel, str):
            errors.append(f"v1 manifest missing string key: {key}")
            continue
        try:
            target = resolve_confined_path(canonical_dir, rel)
        except RunPathError as exc:
            errors.append(str(exc))
            continue
        if not target.is_file():
            errors.append(f"Declared v1 file missing: {rel}")
            continue
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"Declared v1 file unreadable ({rel}): {exc}")
            continue
        if not isinstance(loaded, dict):
            errors.append(f"Expected JSON object in {rel}")
            continue
        checked += 1
    warnings.append(
        "v1 manifest verified in read-only compatibility mode; "
        "artifact SHA-256 digests are absent and not promoted to v2."
    )
    return checked


def _verify_v2_required_json_refs(
    canonical_dir: Path,
    manifest: dict[str, Any],
    seen_paths: set[str],
    errors: list[str],
) -> None:
    for required_key in ("params", "metrics"):
        rel_val = manifest.get(required_key)
        if not isinstance(rel_val, str) or not rel_val.strip():
            continue
        try:
            target = resolve_confined_path(canonical_dir, rel_val)
        except RunPathError as exc:
            errors.append(f"Invalid v2 manifest {required_key} path: {exc}")
            continue
        if rel_val not in seen_paths:
            errors.append(
                f"Manifest {required_key} ({rel_val!r}) must be declared in artifacts"
            )
            continue
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"Manifest {required_key} unreadable ({rel_val}): {exc}")
        else:
            if not isinstance(loaded, dict):
                errors.append(f"Expected JSON object in {rel_val}")
    for required in ("params.json", "metrics.json"):
        if required not in seen_paths:
            errors.append(f"Required artifact missing from v2 manifest: {required}")


def _verify_v2_manifest(
    canonical_dir: Path,
    manifest: dict[str, Any],
    errors: list[str],
) -> int:
    if manifest.get("run_state") != "completed":
        got_state = manifest.get("run_state")
        errors.append(f"v2 manifest run_state must be 'completed', got {got_state!r}")
    if manifest.get("run_id") != canonical_dir.name:
        errors.append(
            f"v2 manifest run_id ({manifest.get('run_id')!r}) does not match "
            f"directory name ({canonical_dir.name!r})"
        )
    for req_str in ("finished_utc", "params", "metrics"):
        val = manifest.get(req_str)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"v2 manifest requires non-empty string field: {req_str}")

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        errors.append("v2 manifest must contain an 'artifacts' list")
        return 0
    checked = 0
    seen_paths: set[str] = set()
    for item in artifacts:
        if not isinstance(item, dict):
            errors.append("Invalid artifact entry in manifest")
            continue
        rel = item.get("path")
        expected_sha = item.get("sha256")
        expected_size = item.get("size_bytes")
        role = item.get("role")
        if (
            not isinstance(rel, str)
            or not rel
            or not isinstance(expected_sha, str)
            or not _HEX64_RE.match(expected_sha)
            or not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size < 0
            or (role is not None and not isinstance(role, str))
        ):
            errors.append(f"Malformed artifact entry: {item}")
            continue
        if rel == MANIFEST_FILENAME:
            errors.append("Manifest must not self-hash manifest.json")
            continue
        if rel in seen_paths:
            errors.append(f"Duplicate artifact path in manifest: {rel}")
            continue
        seen_paths.add(rel)
        try:
            target = resolve_confined_path(canonical_dir, rel)
        except RunPathError as exc:
            errors.append(str(exc))
            continue
        if not target.is_file():
            errors.append(f"Declared artifact missing: {rel}")
            continue
        actual_size = target.stat().st_size
        if actual_size != expected_size:
            errors.append(
                f"Artifact size mismatch for {rel}: "
                f"expected {expected_size}, got {actual_size}"
            )
        actual_sha = _file_sha256(target)
        if actual_sha != expected_sha:
            errors.append(
                f"Artifact SHA-256 mismatch for {rel}: "
                f"expected {expected_sha}, got {actual_sha}"
            )
        checked += 1
    _verify_v2_required_json_refs(canonical_dir, manifest, seen_paths, errors)
    return checked


def _scan_run_symlinks(canonical_dir: Path, errors: list[str]) -> None:
    for root_str, dirnames, filenames in os.walk(canonical_dir, followlinks=False):
        root_path = Path(root_str)
        for name in (*dirnames, *filenames):
            candidate = root_path / name
            if candidate.is_symlink():
                errors.append(f"Symlink detected inside run directory: {candidate}")


def _extract_verified_run_mode(
    manifest: dict[str, Any] | None,
    state: dict[str, Any] | None,
    errors: list[str],
) -> str:
    """Read explicit run_mode without inferring from layer; reject malformed values."""
    manifest_mode = manifest.get("run_mode") if manifest is not None else None
    state_mode = state.get("run_mode") if state is not None else None

    if manifest_mode is not None and (
        not isinstance(manifest_mode, str) or manifest_mode not in RUN_MODES
    ):
        errors.append(f"Malformed run_mode in manifest.json: {manifest_mode!r}")
        return "unknown"
    if state_mode is not None and (
        not isinstance(state_mode, str) or state_mode not in RUN_MODES
    ):
        errors.append(f"Malformed run_mode in state.json: {state_mode!r}")
        return "unknown"
    if (
        manifest_mode is not None
        and state_mode is not None
        and manifest_mode != state_mode
    ):
        errors.append(
            f"state.json run_mode ({state_mode!r}) contradicts "
            f"manifest.json run_mode ({manifest_mode!r})"
        )
        return "unknown"
    if isinstance(manifest_mode, str):
        return manifest_mode
    if isinstance(state_mode, str):
        return state_mode
    return "unknown"


def _finalize_manifest_report(
    canonical_dir: Path,
    manifest: dict[str, Any],
    state: dict[str, Any] | None,
    errors: list[str],
    warnings: list[str],
) -> RunVerificationReport:
    resolved_run_mode = _extract_verified_run_mode(manifest, state, errors)
    schema_version = manifest.get("schema_version")
    is_v1 = schema_version == 1 or (
        schema_version is None and "artifacts" not in manifest
    )
    if is_v1:
        checked = _verify_v1_manifest(canonical_dir, manifest, errors, warnings)
        effective_version: int | None = 1
    elif schema_version == 2:
        checked = _verify_v2_manifest(canonical_dir, manifest, errors)
        effective_version = 2
    else:
        errors.append(f"Unsupported manifest schema_version: {schema_version!r}")
        checked = 0
        effective_version = None

    if state is not None:
        st_val = state.get("run_state")
        if st_val == "incomplete":
            warnings.append(
                "state.json is stale ('incomplete') after atomic manifest.json "
                "publication; manifest.json is the authoritative commit point."
            )
        elif st_val not in {None, "completed"}:
            errors.append(
                f"state.json ({st_val!r}) contradicts published manifest.json"
            )

    if effective_version == 1:
        compat = "v1_readonly" if not errors else "v1_invalid"
        reported_state = "completed" if not errors else "invalid"
    elif effective_version == 2:
        compat = "v2_verified" if not errors else "v2_invalid"
        raw_state = manifest.get("run_state")
        reported_state = (
            "completed"
            if not errors
            else (raw_state if isinstance(raw_state, str) else "invalid")
        )
    else:
        compat = "unsupported"
        reported_state = "invalid"

    return RunVerificationReport(
        run_dir=canonical_dir,
        ok=not errors,
        run_state=reported_state,
        schema_version=effective_version,
        compatibility_mode=compat,
        checked_artifacts=checked,
        errors=errors,
        warnings=warnings,
        run_mode=resolved_run_mode,
    )


def verify_run(output_dir: Path) -> RunVerificationReport:
    """Perform a strictly read-only integrity check of a run directory."""
    errors: list[str] = []
    warnings: list[str] = []
    if output_dir.is_symlink():
        return RunVerificationReport(
            run_dir=output_dir,
            ok=False,
            run_state="unknown",
            schema_version=None,
            compatibility_mode="rejected_symlink",
            checked_artifacts=0,
            errors=[f"Run directory must not be a symlink: {output_dir}"],
        )
    if not output_dir.is_dir():
        return RunVerificationReport(
            run_dir=output_dir,
            ok=False,
            run_state="missing",
            schema_version=None,
            compatibility_mode="missing",
            checked_artifacts=0,
            errors=[f"Run directory does not exist: {output_dir}"],
        )

    canonical_dir = output_dir.resolve()
    _scan_run_symlinks(canonical_dir, errors)

    manifest_path = canonical_dir / MANIFEST_FILENAME
    state: dict[str, Any] | None = None
    try:
        state = _read_state_unlocked(canonical_dir)
    except (OSError, json.JSONDecodeError, RunPathError, RunVerificationError) as exc:
        errors.append(f"Invalid state.json: {exc}")

    if not manifest_path.exists():
        resolved_run_mode = _extract_verified_run_mode(None, state, errors)
        run_state = (
            str(state.get("run_state", "incomplete"))
            if state is not None
            else "incomplete"
        )
        if run_state == "completed":
            errors.append("state.json claims completed but manifest.json is missing")
        elif run_state == "failed":
            warnings.append("Run finalized as failed; not eligible for latest.")
        else:
            warnings.append("Run is incomplete; manifest.json has not been published.")
        return RunVerificationReport(
            run_dir=canonical_dir,
            ok=not errors and run_state == "completed",
            run_state=run_state,
            schema_version=state.get("schema_version") if state else None,
            compatibility_mode="non_completed",
            checked_artifacts=0,
            errors=errors,
            warnings=warnings,
            run_mode=resolved_run_mode,
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return RunVerificationReport(
            run_dir=canonical_dir,
            ok=False,
            run_state="unknown",
            schema_version=None,
            compatibility_mode="corrupt_manifest",
            checked_artifacts=0,
            errors=[*errors, f"Unreadable manifest.json: {exc}"],
        )

    if not isinstance(manifest, dict):
        return RunVerificationReport(
            run_dir=canonical_dir,
            ok=False,
            run_state="unknown",
            schema_version=None,
            compatibility_mode="corrupt_manifest",
            checked_artifacts=0,
            errors=[*errors, "manifest.json must be a JSON object"],
        )

    return _finalize_manifest_report(canonical_dir, manifest, state, errors, warnings)


def load_run(output_dir: Path) -> dict[str, Any]:
    """Load a completed v1 or v2 run without mutating or upgrading v1 artifacts."""
    report = verify_run(output_dir)
    if not report.ok:
        raise RunVerificationError(
            f"Run verification failed ({report.run_state}): {'; '.join(report.errors)}"
        )
    canonical_dir = report.run_dir
    manifest = json.loads(
        (canonical_dir / MANIFEST_FILENAME).read_text(encoding="utf-8")
    )
    params_path = resolve_confined_path(canonical_dir, manifest["params"])
    metrics_path = resolve_confined_path(canonical_dir, manifest["metrics"])
    params = json.loads(params_path.read_text(encoding="utf-8"))
    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    return {
        "schema_version": report.schema_version,
        "compatibility_mode": report.compatibility_mode,
        "run_mode": report.run_mode,
        "manifest": manifest,
        "params": params,
        "metrics": metrics,
        "verification": report.to_dict(),
    }


def resume_or_branch_run(
    source_run_dir: Path,
    *,
    allow_resume_incomplete: bool = False,
    output_root: Path | str | None = None,
    experiment_name: str | None = None,
) -> ResumeDecision:
    """Safely resume an uncorrupted incomplete run or branch a new linked run."""
    canonical_source = validate_run_dir(source_run_dir)
    if not canonical_source.is_dir():
        raise FileNotFoundError(
            f"Source run directory does not exist: {source_run_dir}"
        )

    report = verify_run(canonical_source)
    state = _read_state_unlocked(canonical_source) or {}

    if (
        allow_resume_incomplete
        and report.run_state == "incomplete"
        and not report.errors
        and not (canonical_source / MANIFEST_FILENAME).exists()
    ):
        return ResumeDecision(
            action="resumed",
            run_dir=canonical_source,
            parent_run_id=state.get("parent_run_id"),
            reason="Safely resumed incomplete run without mutating any completed run.",
        )

    resolved_root = (
        Path(output_root)
        if output_root is not None
        else Path(state["output_root"])
        if isinstance(state.get("output_root"), str)
        else canonical_source.parent.parent
    )
    resolved_exp = validate_experiment_name(
        experiment_name
        or (
            str(state["experiment_name"])
            if isinstance(state.get("experiment_name"), str)
            else canonical_source.parent.name
        )
    )
    canonical_root = validate_run_dir(resolved_root)
    exp_root = canonical_root / resolved_exp
    ts = datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")
    new_dir = exp_root / f"{ts}-{uuid4().hex}"
    new_dir.mkdir(parents=True, exist_ok=False)
    (new_dir / "logs").mkdir(exist_ok=True)
    (new_dir / "artifacts").mkdir(exist_ok=True)
    initialize_run_state(
        new_dir,
        output_root=canonical_root,
        experiment_name=resolved_exp,
        parent_run_id=canonical_source.name,
    )
    return ResumeDecision(
        action="branched",
        run_dir=new_dir,
        parent_run_id=canonical_source.name,
        reason=(
            f"Created linked child run because source run is {report.run_state} "
            "or direct resume was not requested."
        ),
    )
