# 任意 PyO3 + maturin FFI 仕様（vNext Stage 2）

本仕様は、テンプレート本体の外部実行依存ゼロ構成（ルート `pyproject.toml` および一次 `uv.lock`）を変更せずに、任意プロファイル `python-rust-ffi` および独立ディレクトリ `optional_ffi/` で PyO3 + `maturin` 拡張をオフライン検証するための固定インターフェースを定める。

## 1. 境界と不変条件

1. **依存分離**:
   - ルートの `pyproject.toml`（`dependencies = []`）と一次 `uv.lock` を変更しない。
   - `maturin` は FFI クレート側の `[build-system]` にビルド専用依存として分離し、ランタイム依存へ含めない。
2. **オフライン限定・偽ロック禁止**:
   - 新規ネットワークダウンロードを行わない。
   - `Cargo.lock` は `cargo generate-lockfile --offline` が成功した場合のみ出力する。前提ツールやキャッシュが欠けている場合は `status: "pending"` と不足前提一覧を返し、偽の `Cargo.lock` や偽の wheel 記録を作成しない。
3. **ビルド並列上限**:
   - Cargo 並列ジョブ数は最大 2（`CARGO_BUILD_JOBS <= 2`）に制限し、過度な負荷を避ける。
4. **参照実装の保持と有限同値検証**:
   - 純 Python 参照実装（`compute_boolean_cycle_summary`）を常に残す。
   - ビルドした wheel を隔離したオフライン仮想環境（`uv venv --offline` + `uv pip install --offline --no-deps`）へ導入・インポートし、決定論的な有限合成フィクスチャ（既定 `n_nodes = 1, 2, 3, 4`、計 30 状態）で出力完全一致と例外境界（`n_nodes = 0, 13`）を検証する。
5. **証拠区分と再現性主張の限定**:
   - 有限同値検証の証拠区分は `finite_exhaustive` とし、検証した有限ドメイン（例: `n_nodes in {1, 2, 3, 4}`、30 状態 / 30 状態）に限定する。
   - 同一ソースからのビット単位一致（bit-for-bit reproducibility）は独立した複数回ビルド比較を行わない限り主張しない（`reproducible_bit_for_bit_claimed: false`）。

## 2. ディレクトリ構成

### 2.1 リポジトリ内蔵の独立サンプルクレート（`optional_ffi/`）

```text
optional_ffi/
  README.md          # オフラインビルド手順と境界説明
  pyproject.toml     # build-backend = "maturin"（ビルド専用依存）
  Cargo.toml         # pyo3 = "=0.24.2" (extension-module, cdylib)
  Cargo.lock         # cargo generate-lockfile --offline による実ロック
  build.rs           # 非秘匿ビルド情報（profile, target, rustc, pyo3_version）埋込
  src/lib.rs         # compute_boolean_cycle_summary / build_info
```

### 2.2 `python-rust-ffi` プロファイル生成物（`profiles.py`）

`generate_project(..., profiles=["python-rust-ffi"])` は既存の `python-uv` + `rust-cargo` に加え、次を `ffi/` 配下へ出力する。

- `ffi/README.md`: 任意 FFI の扱いとオフライン検証コマンド
- `ffi/profile-status.json`:
  - 既存互換フィールド: `profile`, `ffi_smoke_status`（`maturin` が PATH 未導入時は `"pending"`）, `maturin_available`（PATH 上の `maturin` 有無）, `maturin_version`, `note`
  - 追加フィールド: `maturin_uv_cache_available`, `maturin_uv_cache_version`, `pyo3_crate_dir`（`"ffi/pyo3"`）, `pyo3_lock_status`, `pyo3_lock_sha256`, `build_jobs_limit`（`2`）, `reproducible_bit_for_bit_claimed`（`false`）
- `ffi/pyo3/`:
  - `pyproject.toml`, `Cargo.toml`, `build.rs`, `src/lib.rs`
  - オフラインキャッシュで解決できた場合のみ実 `Cargo.lock`（解決不能時は未生成かつ `pyo3_lock_status: "pending"`）

## 3. 公開関数インターフェース（`src/ai_research_template/profiles.py`）

- `detect_offline_maturin_runner(toolchains: dict[str, Any] | None = None) -> dict[str, Any]`
  - PATH 上の `maturin` を優先確認し、未導入時は `uv run --offline --no-project --with maturin maturin --version` でローカル `uv` キャッシュ上の `maturin` を検出する（ダウンロード禁止）。
- `build_and_verify_optional_ffi(ffi_dir: Path, *, work_dir: Path, reference_fn: Callable[[int], dict[str, Any]] | None = None, test_n_values: tuple[int, ...] = (1, 2, 3, 4), max_jobs: int = 2) -> dict[str, Any]`
  - 前提（`uv`, `rustc`, `cargo`, `maturin` 実行経路、`Cargo.toml`, `pyproject.toml`, `Cargo.lock`）が揃っていればオフライン release wheel をビルドし、隔離仮想環境でインポート・`build_info()` 取得・Python 参照実装との完全一致検証を行う。
  - 戻り値には非秘匿メタデータ（各ツール版、`source_tree_sha256`, `git_source_sha`, `cargo_lock_sha256`, `wheel_filename`, `wheel_sha256`, `wheel_size_bytes`, `build_jobs`, `build_info`, `equivalence`, `reproducible_bit_for_bit_claimed: false`）を含める。
  - 前提不足時はダウンロードを試みず、`status: "pending"` と `missing_prerequisites` を返す。

## 4. 限界と未検証項目（`pending`）

- クロスプラットフォーム wheel（macOS / Windows / manylinux 複数 ABI）は本環境では未検証（`pending`）。
- wheel のビット単位再現性は未検証（`reproducible_bit_for_bit_claimed: false`）。
- 実際の研究計算バックエンド統合や PyPI / 外部公開は研究者の明示承認を必要とする。
