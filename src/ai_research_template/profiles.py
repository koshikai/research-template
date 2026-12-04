"""Composable project profile scaffolding with atomic staging and real locks."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

COMMON_RULES_VERSION = "1.0.0"
VALID_PROFILES = frozenset(
    {"python-uv", "rust-cargo", "docs-only", "python-rust-ffi", "lean4-lake"}
)
_PROJECT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")


class ProfileScaffoldError(ValueError):
    """Raised when profile composition, destination, or safety checks fail."""


@dataclass(frozen=True)
class ScaffoldResult:
    """Summary of an atomically materialized project scaffold."""

    destination: Path
    project_name: str
    profiles: tuple[str, ...]
    files: tuple[str, ...]
    common_rules_sha256: str
    toolchain_report: dict[str, Any]


def common_rules_path() -> Path:
    return Path(__file__).resolve().parents[2] / "docs" / "common-rules.md"


def compute_common_rules_ref() -> dict[str, Any]:
    """Read the offline common rules file and return its version and SHA-256."""
    rules_file = common_rules_path()
    digest = sha256(rules_file.read_bytes()).hexdigest()
    return {
        "schema_version": 1,
        "rules_version": COMMON_RULES_VERSION,
        "source_path": "docs/common-rules.md",
        "sha256": digest,
        "portable_commands": {
            "python_check": (
                "uv run --locked ruff format --check src tests && "
                "uv run --locked ruff check src tests && "
                "uv run --locked ty check && uv run --locked pytest"
            ),
            "rust_check": "cargo test --locked",
        },
    }


def detect_local_toolchains() -> dict[str, Any]:
    """Probe local PATH for toolchains without installing anything."""
    tools: dict[str, dict[str, Any]] = {}
    for name in ("uv", "rustc", "cargo", "maturin", "lean", "lake", "elan"):
        found = shutil.which(name)
        version: str | None = None
        if found is not None:
            proc = subprocess.run(
                [found, "--version"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                version = proc.stdout.strip().splitlines()[0]
        tools[name] = {
            "available": found is not None,
            "path": found,
            "version": version,
        }
    return tools


def validate_profile_combination(profiles: Iterable[str]) -> tuple[str, ...]:
    """Validate and canonicalize requested profile combinations."""
    ordered: list[str] = []
    for raw in profiles:
        if raw not in VALID_PROFILES:
            raise ProfileScaffoldError(
                f"Unknown profile: {raw!r} (valid: {sorted(VALID_PROFILES)})"
            )
        if raw not in ordered:
            ordered.append(raw)
    if not ordered:
        raise ProfileScaffoldError("At least one profile must be specified")

    profile_set = set(ordered)
    if "docs-only" in profile_set and len(profile_set) > 1:
        raise ProfileScaffoldError(
            "Profile conflict: 'docs-only' cannot be combined with code profiles"
        )
    if "python-rust-ffi" in profile_set:
        for implied in ("python-uv", "rust-cargo"):
            if implied not in profile_set:
                ordered.append(implied)
    return tuple(sorted(ordered))


def _validate_destination(destination: Path, *, allow_root: Path | None = None) -> Path:
    raw_str = str(destination)
    if not raw_str or "\x00" in raw_str:
        raise ProfileScaffoldError(f"Invalid destination path: {destination!r}")
    if ".." in destination.parts:
        raise ProfileScaffoldError(
            f"Path traversal is not allowed in destination: {destination}"
        )
    if destination.exists() or destination.is_symlink():
        raise ProfileScaffoldError(
            f"Destination already exists; refusing to overwrite: {destination}"
        )

    parent = destination.parent
    if not parent.exists():
        raise ProfileScaffoldError(
            f"Destination parent directory does not exist: {parent}"
        )
    if parent.is_symlink():
        raise ProfileScaffoldError(
            f"Destination parent must not be a symlink: {parent}"
        )
    resolved_target = parent.resolve() / destination.name
    if allow_root is not None:
        canonical_root = allow_root.resolve()
        try:
            resolved_target.relative_to(canonical_root)
        except ValueError as exc:
            raise ProfileScaffoldError(
                f"Destination escapes allowed root {canonical_root}: {destination}"
            ) from exc
    return resolved_target


def _write_text(base: Path, rel_path: str, content: str) -> None:
    target = base / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _detect_python_pin() -> str:
    ver = platform.python_version()
    return ver if ver.startswith("3.13.") else "3.13"


def _clean_uv_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    return env


def _emit_python_uv(
    stage: Path,
    pkg: str,
    *,
    toolchains: dict[str, Any],
) -> dict[str, Any]:
    kebab = pkg.replace("_", "-")
    py_pin = _detect_python_pin()
    _write_text(stage, ".python-version", f"{py_pin}\n")
    _write_text(
        stage,
        "pyproject.toml",
        f"""[project]
name = "{kebab}"
version = "0.1.0"
description = "Generated research project (python-uv profile)"
readme = "README.md"
requires-python = ">=3.13,<3.14"
dependencies = []

[dependency-groups]
dev = [
    "pytest>=8.0.0",
    "ruff>=0.9.0",
    "ty>=0.0.17",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/{pkg}"]

[tool.uv]
managed = true
package = true

[tool.ruff]
line-length = 88
target-version = "py313"

[tool.ty.environment]
python-version = "3.13"

[tool.ty.src]
include = ["src", "tests"]
""",
    )
    _write_text(stage, f"src/{pkg}/__init__.py", f'"""{pkg} research package."""\n')
    _write_text(
        stage,
        f"src/{pkg}/reference.py",
        '''"""Dependency-free Python reference for Boolean shift-invert evaluation."""

from __future__ import annotations

from typing import Any


def compute_boolean_cycle_summary(n_nodes: int = 3) -> dict[str, Any]:
    if n_nodes < 1 or n_nodes > 12:
        raise ValueError("n_nodes must be between 1 and 12")
    total_states = 1 << n_nodes
    fixed_points = 0
    hamming_sum = 0
    transitions: list[tuple[int, int, int]] = []
    for state in range(total_states):
        msb = (state >> (n_nodes - 1)) & 1
        next_state = ((state << 1) & (total_states - 1)) | (1 - msb)
        diff = (state ^ next_state).bit_count()
        hamming_sum += diff
        if next_state == state:
            fixed_points += 1
        transitions.append((state, next_state, diff))
    return {
        "n_nodes": n_nodes,
        "total_states": total_states,
        "fixed_points": fixed_points,
        "hamming_sum": hamming_sum,
        "transitions": transitions,
    }
''',
    )
    _write_text(
        stage,
        "tests/test_reference.py",
        f"""from {pkg}.reference import compute_boolean_cycle_summary


def test_shift_invert_n3() -> None:
    res = compute_boolean_cycle_summary(3)
    assert res["total_states"] == 8
    assert res["fixed_points"] == 0
    assert res["hamming_sum"] == 12
""",
    )

    uv_bin = toolchains["uv"]["path"]
    if uv_bin is None:
        return {
            "lock_status": "pending",
            "python_version_pin": py_pin,
            "reason": "uv unavailable; no fake uv.lock emitted",
        }

    lock_file = stage / "uv.lock"
    proc = subprocess.run(
        [uv_bin, "lock", "--offline"],
        cwd=stage,
        env=_clean_uv_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and lock_file.is_file():
        return {
            "lock_status": "generated_real_lock",
            "lock_sha256": sha256(lock_file.read_bytes()).hexdigest(),
            "python_version_pin": py_pin,
            "uv_version": toolchains["uv"]["version"],
        }
    lock_file.unlink(missing_ok=True)
    return {
        "lock_status": "pending",
        "python_version_pin": py_pin,
        "reason": proc.stderr.strip() or "uv lock --offline failed",
    }


def _emit_rust_cargo(
    stage: Path,
    pkg: str,
    *,
    subdir: str | None,
    toolchains: dict[str, Any],
) -> dict[str, Any]:
    crate_root = stage / subdir if subdir else stage
    crate_name = f"{pkg}_core"
    _write_text(
        crate_root,
        "Cargo.toml",
        f"""[package]
name = "{crate_name}"
version = "0.1.0"
edition = "2021"

[dependencies]
""",
    )
    _write_text(
        crate_root,
        "build.rs",
        """use std::process::Command;

fn main() {
    let profile = std::env::var("PROFILE").unwrap_or_else(|_| "unknown".to_string());
    let target = std::env::var("TARGET").unwrap_or_else(|_| "unknown".to_string());
    let rustc = Command::new(
        std::env::var("RUSTC").unwrap_or_else(|_| "rustc".to_string())
    )
    .arg("--version")
    .output()
    .ok()
    .and_then(|o| String::from_utf8(o.stdout).ok())
    .map(|s| s.trim().to_string())
    .unwrap_or_else(|| "unknown".to_string());

    println!("cargo:rustc-env=BUILD_PROFILE={profile}");
    println!("cargo:rustc-env=BUILD_TARGET={target}");
    println!("cargo:rustc-env=BUILD_RUSTC_VERSION={rustc}");
    println!("cargo:rerun-if-changed=build.rs");
}
""",
    )
    _write_text(
        crate_root,
        "src/lib.rs",
        """/// Dependency-free finite-exhaustive Boolean shift-invert reference in Rust.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CycleSummary {
    pub n_nodes: u32,
    pub total_states: u32,
    pub fixed_points: u32,
    pub hamming_sum: u32,
    pub transitions: Vec<(u32, u32, u32)>,
}

pub fn build_info_json() -> String {
    format!(
        "{{\\"crate\\":\\"{}\\",\\"version\\":\\"{}\\",\\"profile\\":\\"{}\\",\\"target\\":\\"{}\\",\\"rustc\\":\\"{}\\"}}",
        env!("CARGO_PKG_NAME"),
        env!("CARGO_PKG_VERSION"),
        env!("BUILD_PROFILE"),
        env!("BUILD_TARGET"),
        env!("BUILD_RUSTC_VERSION"),
    )
}

pub fn compute_boolean_cycle_summary(n_nodes: u32) -> Result<CycleSummary, String> {
    if !(1..=12).contains(&n_nodes) {
        return Err("n_nodes must be between 1 and 12".to_string());
    }
    let total_states: u32 = 1u32 << n_nodes;
    let mask: u32 = total_states - 1;
    let mut fixed_points: u32 = 0;
    let mut hamming_sum: u32 = 0;
    let mut transitions = Vec::with_capacity(total_states as usize);
    for state in 0..total_states {
        let msb = (state >> (n_nodes - 1)) & 1;
        let next_state = ((state << 1) & mask) | (1 - msb);
        let diff = (state ^ next_state).count_ones();
        hamming_sum += diff;
        if next_state == state {
            fixed_points += 1;
        }
        transitions.push((state, next_state, diff));
    }
    Ok(CycleSummary {
        n_nodes,
        total_states,
        fixed_points,
        hamming_sum,
        transitions,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shift_invert_n3_matches_exact_values() {
        let res = compute_boolean_cycle_summary(3).expect("valid n");
        assert_eq!(res.total_states, 8);
        assert_eq!(res.fixed_points, 0);
        assert_eq!(res.hamming_sum, 12);
        assert_eq!(res.transitions[0], (0, 1, 1));
        assert_eq!(res.transitions[7], (7, 6, 1));
    }

    #[test]
    fn build_info_contains_rustc_and_profile() {
        let info = build_info_json();
        assert!(info.contains("\\"rustc\\":\\"rustc "));
        assert!(info.contains("\\"profile\\":\\""));
    }
}
""",
    )
    main_rs = """use __CRATE__::{build_info_json, compute_boolean_cycle_summary};

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.get(1).map(|s| s.as_str()) == Some("--build-info") {
        println!("{}", build_info_json());
        return;
    }
    let n: u32 = args
        .get(1)
        .and_then(|s| s.parse().ok())
        .unwrap_or(3);
    let summary = compute_boolean_cycle_summary(n).expect("valid n_nodes");
    let rows: Vec<String> = summary
        .transitions
        .iter()
        .map(|(s, ns, d)| format!("[{s},{ns},{d}]"))
        .collect();
    println!(
        "{{\\"n_nodes\\":{},\\"total_states\\":{},\\"fixed_points\\":{},\\"hamming_sum\\":{},\\"transitions\\":[{}],\\"build_info\\":{}}}",
        summary.n_nodes,
        summary.total_states,
        summary.fixed_points,
        summary.hamming_sum,
        rows.join(","),
        build_info_json(),
    );
}
""".replace("__CRATE__", crate_name)
    _write_text(crate_root, "src/main.rs", main_rs)

    cargo_bin = toolchains["cargo"]["path"]
    if cargo_bin is not None:
        proc = subprocess.run(
            [cargo_bin, "generate-lockfile", "--offline"],
            cwd=crate_root,
            capture_output=True,
            text=True,
            check=False,
        )
        lock_file = crate_root / "Cargo.lock"
        if proc.returncode == 0 and lock_file.is_file():
            return {
                "lock_status": "generated_real_lock",
                "lock_sha256": sha256(lock_file.read_bytes()).hexdigest(),
                "cargo_version": toolchains["cargo"]["version"],
            }
        return {
            "lock_status": "pending",
            "reason": proc.stderr.strip() or "cargo generate-lockfile failed",
        }
    return {
        "lock_status": "pending",
        "reason": "cargo unavailable; no fake Cargo.lock emitted",
    }


def _emit_python_rust_ffi_notice(stage: Path, toolchains: dict[str, Any]) -> None:
    maturin_avail = bool(toolchains["maturin"]["available"])
    status = {
        "profile": "python-rust-ffi",
        "ffi_smoke_status": "available_unrun" if maturin_avail else "pending",
        "maturin_available": maturin_avail,
        "maturin_version": toolchains["maturin"]["version"],
        "note": (
            "maturin is not installed on PATH; Rust pure crate and Python reference "
            "can still be tested independently, while PyO3 wheel smoke remains pending."
            if not maturin_avail
            else "Run maturin develop / build explicitly when testing PyO3 FFI."
        ),
    }
    _write_text(
        stage,
        "ffi/profile-status.json",
        json.dumps(status, indent=2, ensure_ascii=False) + "\n",
    )
    _write_text(
        stage,
        "ffi/README.md",
        """# 任意 FFI プロファイル（Python + Rust）

本プロファイルは `python-uv` と `rust-cargo` を組み合わせ、
将来の PyO3 / `maturin` 接続口を分離する。

- テンプレート本体に `maturin` を必須依存として含めない。
- `maturin` 未導入環境では FFI スモークを `pending` として記録し、
  偽の wheel や偽のビルド済み記録を作成しない。
- 純 Rust クレート（`rust/`）と Python 参照実装の数値一致は
  `cargo test --locked` と参照比較テストで独立検証できる。
""",
    )


def _emit_lean4_template(stage: Path, toolchains: dict[str, Any]) -> None:
    lean_avail = bool(
        toolchains["lean"]["available"] and toolchains["lake"]["available"]
    )
    status = {
        "profile": "lean4-lake",
        "verification_status": "unverified_template",
        "lean_available": toolchains["lean"]["available"],
        "lake_available": toolchains["lake"]["available"],
        "elan_available": toolchains["elan"]["available"],
        "trust_boundary": {
            "sorry_allowed": False,
            "custom_axioms_allowed": False,
            "mathlib_locked_here": False,
            "disclosure": (
                "Toolchain unavailable on PATH; source is an unverified template "
                "and MUST NOT be labeled lean_checked."
                if not lean_avail
                else (
                    "Not yet built by this scaffold; "
                    "run `lake build` before claiming lean_checked."
                )
            ),
        },
    }
    _write_text(
        stage,
        "lean/toolchain-status.json",
        json.dumps(status, indent=2, ensure_ascii=False) + "\n",
    )
    _write_text(
        stage,
        "lean/README.md",
        """# Lean 4 テンプレート（未検証）

- 状態: **未検証テンプレート（`unverified_template`）**
- 本環境では `lean` / `lake` / `elan` が未導入のため、型検査・証明検査は未実行。
- `sorry`・独自 `axiom`・未確認 `import` を含む状態や、
  ツールチェーン未検証のファイルを `lean_checked` として扱ってはならない。
- 偽の `lake-manifest.json` は出力しない。
""",
    )
    _write_text(
        stage,
        "lean/ShiftInvert.lean",
        """-- UNVERIFIED TEMPLATE: Not checked by lean/lake in this environment.
-- Trust boundary: no sorry, no custom axioms, no unpinned imports.

namespace ResearchTemplate

def shiftInvert3 (b0 b1 b2 : Bool) : Bool × Bool × Bool :=
  (!b2, b0, b1)

end ResearchTemplate
""",
    )


def _emit_docs_core(
    stage: Path,
    project_name: str,
    profiles: tuple[str, ...],
    rules_ref: dict[str, Any],
) -> None:
    _write_text(
        stage,
        "docs/common-rules-ref.json",
        json.dumps(rules_ref, indent=2, ensure_ascii=False) + "\n",
    )
    rules_ver = rules_ref["rules_version"]
    rules_sha16 = rules_ref["sha256"][:16]
    _write_text(
        stage,
        "AGENTS.md",
        f"""# AGENTS.md

- プロジェクト名: `{project_name}`
- 適用プロファイル: `{", ".join(profiles)}`
- 共通ルール参照版: `{rules_ver}` (`sha256:{rules_sha16}...`)
- 1 worktree につき実装 writer は 1 つとし、科学的判断と push は研究者が承認する。
""",
    )
    _write_text(
        stage,
        "README.md",
        f"""# {project_name}

合成プロファイル `{", ".join(profiles)}` により生成された研究プロジェクト。

- 共通ルール参照: [docs/common-rules-ref.json](docs/common-rules-ref.json)
- 未検証ツールや任意機能は `pending` / 未検証として明記する。
""",
    )
    if profiles == ("docs-only",):
        _write_text(
            stage,
            "docs/records/0001_initial_note.md",
            """# 初期研究メモ

## 要約

docs-only プロファイルで作成した記録の起点。

## 問い

対象とする研究の問いをここに書く。

## 結果

現時点で実験結果はまだない。

## 意味

構成のみを固定し、Python/Rust/Lean の導入を必須にしない。

## 限界

計算コードを含まない。

## 再現方法

Markdown 契約検証を実行する。

## 出典

`docs/common-rules-ref.json`
""",
        )


def _assert_no_empty_dirs(root: Path) -> None:
    for current, dirnames, filenames in os.walk(root):
        if not dirnames and not filenames:
            raise ProfileScaffoldError(f"Empty directory generated: {current}")


def generate_project(
    destination: Path,
    project_name: str,
    profiles: Iterable[str],
    *,
    allow_root: Path | None = None,
) -> ScaffoldResult:
    """Atomically generate a new project for the requested profile combination."""
    if not _PROJECT_NAME_RE.match(project_name):
        raise ProfileScaffoldError(
            f"Invalid project_name {project_name!r}: use snake_case"
        )
    normalized = validate_profile_combination(profiles)
    resolved_dest = _validate_destination(destination, allow_root=allow_root)
    rules_ref = compute_common_rules_ref()
    toolchains = detect_local_toolchains()

    stage_parent = resolved_dest.parent
    stage_dir = Path(
        tempfile.mkdtemp(prefix=f".scaffold-{resolved_dest.name}-", dir=stage_parent)
    )
    python_report: dict[str, Any] | None = None
    rust_report: dict[str, Any] | None = None
    try:
        _emit_docs_core(stage_dir, project_name, normalized, rules_ref)
        if "python-uv" in normalized:
            python_report = _emit_python_uv(
                stage_dir, project_name, toolchains=toolchains
            )
        if "rust-cargo" in normalized:
            rust_subdir = "rust" if "python-uv" in normalized else None
            rust_report = _emit_rust_cargo(
                stage_dir, project_name, subdir=rust_subdir, toolchains=toolchains
            )
        if "python-rust-ffi" in normalized:
            _emit_python_rust_ffi_notice(stage_dir, toolchains)
        if "lean4-lake" in normalized:
            _emit_lean4_template(stage_dir, toolchains)

        _assert_no_empty_dirs(stage_dir)
        files = tuple(
            sorted(
                p.relative_to(stage_dir).as_posix()
                for p in stage_dir.rglob("*")
                if p.is_file()
            )
        )
        # Atomic move onto non-existent destination (rejects race conflict)
        if resolved_dest.exists() or resolved_dest.is_symlink():
            raise ProfileScaffoldError(
                f"Destination appeared concurrently; refusing: {resolved_dest}"
            )
        os.rename(stage_dir, resolved_dest)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return ScaffoldResult(
        destination=resolved_dest,
        project_name=project_name,
        profiles=normalized,
        files=files,
        common_rules_sha256=rules_ref["sha256"],
        toolchain_report={
            "detected": toolchains,
            "python_lock": python_report,
            "rust_lock": rust_report,
        },
    )
