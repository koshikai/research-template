"""Tests for P1 composable profiles, staging, Rust 1.100, and reference equality."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from ai_research_template.contracts import validate_japanese_markdown_structure
from ai_research_template.profiles import (
    ProfileScaffoldError,
    common_rules_path,
    generate_project,
)


def _assert_no_empty_dirs(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_dir():
            assert any(path.iterdir()), f"Empty directory found: {path}"


def test_python_uv_profile_generates_real_lock_and_runs_isolated_uv_checks(
    tmp_path: Path,
) -> None:
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        pytest.skip("uv not available on PATH")

    dest = tmp_path / "py_study"
    result = generate_project(dest, "py_study", ["python-uv"], allow_root=tmp_path)
    assert result.profiles == ("python-uv",)
    _assert_no_empty_dirs(dest)

    rules_ref = json.loads((dest / "docs" / "common-rules-ref.json").read_text("utf-8"))
    expected_sha = sha256(common_rules_path().read_bytes()).hexdigest()
    assert rules_ref["sha256"] == expected_sha
    assert not (dest / "Cargo.toml").exists()
    assert not (dest / "lean").exists()

    py_lock = result.toolchain_report["python_lock"]
    if py_lock["lock_status"] != "generated_real_lock":
        # 生成元の uv キャッシュに依存が無い環境では、仕様どおり pending を返す。
        assert py_lock["lock_status"] == "pending", py_lock
        assert py_lock.get("reason")
        assert not (dest / "uv.lock").exists()
        pytest.skip(
            "offline uv lock cannot resolve from this machine's uv cache: "
            + str(py_lock.get("reason", ""))[:160]
        )
    assert py_lock["lock_status"] == "generated_real_lock", py_lock
    lock_file = dest / "uv.lock"
    assert lock_file.is_file()
    assert py_lock["lock_sha256"] == sha256(lock_file.read_bytes()).hexdigest()
    py_pin = (dest / ".python-version").read_text("utf-8").strip()
    if platform.python_version().startswith("3.13."):
        assert py_pin == platform.python_version()

    clean_env = dict(os.environ)
    clean_env.pop("VIRTUAL_ENV", None)
    for cmd in (
        [uv_bin, "sync", "--locked", "--offline"],
        [
            uv_bin,
            "run",
            "--locked",
            "--offline",
            "ruff",
            "format",
            "--check",
            "src",
            "tests",
        ],
        [uv_bin, "run", "--locked", "--offline", "ruff", "check", "src", "tests"],
        [uv_bin, "run", "--locked", "--offline", "ty", "check"],
        [uv_bin, "run", "--locked", "--offline", "pytest", "-q"],
    ):
        proc = subprocess.run(
            cmd,
            cwd=dest,
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 and "wasn't found in the cache" in (proc.stderr or ""):
            pytest.skip(
                "offline uv needs downloads missing from this machine's cache: "
                + " ".join(cmd[1:])
            )
        assert proc.returncode == 0, f"{cmd}: {proc.stdout}\n{proc.stderr}"
    assert (dest / ".venv").is_dir()


def test_python_uv_records_pending_without_fake_lock_when_uv_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_tools = {
        name: {"available": False, "path": None, "version": None}
        for name in ("uv", "rustc", "cargo", "maturin", "lean", "lake", "elan")
    }
    monkeypatch.setattr(
        "ai_research_template.profiles.detect_local_toolchains",
        lambda: fake_tools,
    )
    dest = tmp_path / "py_no_uv"
    result = generate_project(dest, "py_no_uv", ["python-uv"], allow_root=tmp_path)
    py_lock = result.toolchain_report["python_lock"]
    assert py_lock["lock_status"] == "pending"
    assert not (dest / "uv.lock").exists()


def test_docs_only_profile_has_no_code_deps_and_valid_markdown(tmp_path: Path) -> None:
    dest = tmp_path / "docs_study"
    result = generate_project(dest, "docs_study", ["docs-only"], allow_root=tmp_path)
    assert result.profiles == ("docs-only",)
    _assert_no_empty_dirs(dest)
    assert not (dest / "pyproject.toml").exists()
    assert not (dest / "Cargo.toml").exists()

    note = (dest / "docs" / "records" / "0001_initial_note.md").read_text("utf-8")
    md_check = validate_japanese_markdown_structure(note)
    assert md_check.ok, md_check.errors


def test_rust_cargo_profile_locked_test_build_info_and_python_reference_equality(
    tmp_path: Path,
) -> None:
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.skip("cargo not available on PATH")

    dest = tmp_path / "rust_study"
    result = generate_project(dest, "rust_study", ["rust-cargo"], allow_root=tmp_path)
    assert result.profiles == ("rust-cargo",)
    _assert_no_empty_dirs(dest)

    lock_info = result.toolchain_report["rust_lock"]
    assert lock_info["lock_status"] == "generated_real_lock"
    assert (dest / "Cargo.lock").is_file()
    assert len(lock_info["lock_sha256"]) == 64

    test_proc = subprocess.run(
        [cargo, "test", "--locked"],
        cwd=dest,
        capture_output=True,
        text=True,
        check=False,
    )
    assert test_proc.returncode == 0, test_proc.stdout + test_proc.stderr

    run_proc = subprocess.run(
        [cargo, "run", "--locked", "--quiet", "--", "4"],
        cwd=dest,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run_proc.returncode == 0, run_proc.stdout + run_proc.stderr
    rust_out = json.loads(run_proc.stdout)

    # Compare against Python reference implementation on n=4 (16 states)
    py_dest = tmp_path / "py_ref"
    generate_project(py_dest, "py_ref", ["python-uv"], allow_root=tmp_path)
    py_code = (
        "import json, sys; sys.path.insert(0, 'src'); "
        "from py_ref.reference import compute_boolean_cycle_summary; "
        "print(json.dumps(compute_boolean_cycle_summary(4)))"
    )
    py_proc = subprocess.run(
        [sys.executable, "-c", py_code],
        cwd=py_dest,
        capture_output=True,
        text=True,
        check=True,
    )
    py_out = json.loads(py_proc.stdout)

    assert rust_out["n_nodes"] == py_out["n_nodes"] == 4
    assert rust_out["total_states"] == py_out["total_states"] == 16
    assert rust_out["fixed_points"] == py_out["fixed_points"] == 0
    assert rust_out["hamming_sum"] == py_out["hamming_sum"]
    assert rust_out["transitions"] == py_out["transitions"]
    assert rust_out["build_info"]["crate"] == "rust_study_core"
    assert rust_out["build_info"]["rustc"].startswith("rustc ")


def test_python_rust_ffi_and_lean4_profiles_disclose_unverified_tools(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "combo_study"
    result = generate_project(
        dest,
        "combo_study",
        ["python-rust-ffi", "lean4-lake"],
        allow_root=tmp_path,
    )
    assert result.profiles == (
        "lean4-lake",
        "python-rust-ffi",
        "python-uv",
        "rust-cargo",
    )
    _assert_no_empty_dirs(dest)

    ffi_status = json.loads((dest / "ffi" / "profile-status.json").read_text("utf-8"))
    if shutil.which("maturin") is None:
        assert ffi_status["ffi_smoke_status"] == "pending"
        assert ffi_status["maturin_available"] is False

    lean_status = json.loads(
        (dest / "lean" / "toolchain-status.json").read_text("utf-8")
    )
    assert lean_status["verification_status"] == "unverified_template"
    assert not (dest / "lean" / "lake-manifest.json").exists()

    cargo = shutil.which("cargo")
    if cargo is not None:
        proc = subprocess.run(
            [cargo, "test", "--locked"],
            cwd=dest / "rust",
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr


def test_profile_conflicts_existing_target_and_failed_staging_leave_target_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Profile conflict: docs-only + python-uv
    with pytest.raises(ProfileScaffoldError):
        generate_project(
            tmp_path / "conflict", "conflict_proj", ["docs-only", "python-uv"]
        )

    # 2. Existing directory refused without modifying its content
    existing = tmp_path / "existing_dir"
    existing.mkdir()
    sentinel = existing / "keep.txt"
    sentinel.write_text("original", encoding="utf-8")
    with pytest.raises(ProfileScaffoldError):
        generate_project(existing, "existing_dir", ["docs-only"])
    assert sentinel.read_text(encoding="utf-8") == "original"
    assert sorted(p.name for p in existing.iterdir()) == ["keep.txt"]

    # 3. Path traversal refused
    with pytest.raises(ProfileScaffoldError):
        generate_project(
            tmp_path / "sub" / ".." / "escape", "escape_proj", ["docs-only"]
        )

    # 4. Simulated mid-generation error leaves no destination or stray staging dirs
    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("simulated mid-scaffold failure")

    monkeypatch.setattr("ai_research_template.profiles._emit_python_uv", boom)
    target = tmp_path / "atomic_fail"
    with pytest.raises(RuntimeError, match="simulated"):
        generate_project(target, "atomic_fail", ["python-uv"], allow_root=tmp_path)
    assert not target.exists()
    assert not list(tmp_path.glob(".scaffold-atomic_fail-*"))
