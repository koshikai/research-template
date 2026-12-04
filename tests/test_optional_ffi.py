"""Tests for optional PyO3 + maturin offline FFI build, equivalence, and checkpoints."""

from __future__ import annotations

import importlib
import json
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from ai_research_template.profiles import (
    build_and_verify_optional_ffi,
    detect_offline_maturin_runner,
    generate_project,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
OPTIONAL_FFI_DIR = REPO_ROOT / "optional_ffi"


def test_optional_ffi_standalone_wheel_build_import_and_equivalence(
    tmp_path: Path,
) -> None:
    assert (OPTIONAL_FFI_DIR / "Cargo.toml").is_file()
    assert (OPTIONAL_FFI_DIR / "Cargo.lock").is_file()
    assert (OPTIONAL_FFI_DIR / "pyproject.toml").is_file()

    # Root package remains zero-dependency
    root_pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in root_pyproject
    assert "maturin" not in root_pyproject

    runner = detect_offline_maturin_runner()
    if not runner["available"]:
        pytest.skip("maturin unavailable on PATH and in offline uv cache")

    report = build_and_verify_optional_ffi(
        OPTIONAL_FFI_DIR,
        work_dir=tmp_path / "standalone_work",
        test_n_values=(1, 2, 3, 4),
        max_jobs=2,
    )
    assert report["status"] == "verified", report
    assert report["module_name"] == "boolean_shift_invert_ffi"
    assert report["build_jobs"] == 2
    assert report["reproducible_bit_for_bit_claimed"] is False

    assert len(report["source_tree_sha256"]) == 64
    assert (
        report["cargo_lock_sha256"]
        == sha256((OPTIONAL_FFI_DIR / "Cargo.lock").read_bytes()).hexdigest()
    )
    assert report["wheel_filename"].endswith(".whl")
    assert len(report["wheel_sha256"]) == 64
    assert report["wheel_size_bytes"] > 0

    build_info = report["build_info"]
    assert build_info["crate"] == "boolean_shift_invert_ffi"
    assert build_info["pyo3_version"] == "0.24.2"
    assert build_info["profile"] == "release"
    assert build_info["rustc"].startswith("rustc ")

    eq = report["equivalence"]
    assert eq["all_exact_match"] is True
    assert eq["bounds_checked"] is True
    assert eq["fixture_n_values"] == [1, 2, 3, 4]
    assert eq["checked_states_total"] == 30
    assert eq["evidence_class"] == "finite_exhaustive"


def test_generated_python_rust_ffi_profile_builds_wheel_and_matches_generated_reference(
    tmp_path: Path,
) -> None:
    runner = detect_offline_maturin_runner()
    if not runner["available"]:
        pytest.skip("maturin unavailable on PATH and in offline uv cache")

    dest = tmp_path / "ffi_demo"
    result = generate_project(
        dest, "ffi_demo", ["python-rust-ffi"], allow_root=tmp_path
    )
    ffi_dir = dest / "ffi" / "pyo3"
    assert (ffi_dir / "Cargo.toml").is_file()
    assert (ffi_dir / "Cargo.lock").is_file()

    status = json.loads((dest / "ffi" / "profile-status.json").read_text("utf-8"))
    assert status["pyo3_crate_dir"] == "ffi/pyo3"
    assert status["pyo3_module_name"] == "ffi_demo_ffi"
    assert status["pyo3_lock_status"] == "generated_real_lock"
    assert status["build_jobs_limit"] == 2
    assert status["reproducible_bit_for_bit_claimed"] is False
    assert (
        result.toolchain_report["ffi"]["pyo3_lock_sha256"] == status["pyo3_lock_sha256"]
    )

    # Import generated Python reference directly to verify exact equivalence
    sys.path.insert(0, str(dest / "src"))
    try:
        ref_mod = importlib.import_module("ffi_demo.reference")
        gen_ref = ref_mod.compute_boolean_cycle_summary
    finally:
        sys.path.remove(str(dest / "src"))

    report = build_and_verify_optional_ffi(
        ffi_dir,
        work_dir=tmp_path / "generated_work",
        reference_fn=gen_ref,
        test_n_values=(1, 2, 3, 4),
        max_jobs=4,  # Must be clamped to <= 2
    )
    assert report["status"] == "verified", report
    assert report["module_name"] == "ffi_demo_ffi"
    assert report["build_jobs"] == 2
    assert report["equivalence"]["all_exact_match"] is True
    assert report["equivalence"]["checked_states_total"] == 30
    assert report["reproducible_bit_for_bit_claimed"] is False


def test_optional_ffi_checkpoints_pending_when_prerequisites_missing(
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

    dest = tmp_path / "ffi_no_tools"
    result = generate_project(
        dest, "ffi_no_tools", ["python-rust-ffi"], allow_root=tmp_path
    )
    assert not (dest / "ffi" / "pyo3" / "Cargo.lock").exists()
    assert result.toolchain_report["ffi"]["pyo3_lock_status"] == "pending"

    report = build_and_verify_optional_ffi(
        dest / "ffi" / "pyo3",
        work_dir=tmp_path / "pending_work",
        max_jobs=2,
    )
    assert report["status"] == "pending"
    assert report["reproducible_bit_for_bit_claimed"] is False
    missing = set(report["missing_prerequisites"])
    assert "uv" in missing
    assert "cargo" in missing
    assert "rustc" in missing
    assert "maturin (PATH or offline uv cache)" in missing
