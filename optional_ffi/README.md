# 任意 PyO3 + maturin FFI クレート（`boolean_shift_invert_ffi`）

本ディレクトリは、テンプレート本体の依存ゼロ構成（ルート `pyproject.toml` / `uv.lock`）を変更せずに分離配置する任意 PyO3 + `maturin` 拡張クレートです。

## 設計方針

- ルートのデフォルト依存および `uv.lock` を変更しない。
- `maturin` はビルド専用依存（`[build-system]`）として分離する。
- `Cargo.lock` は `cargo generate-lockfile --offline` で生成した実ロックのみを保持し、偽のロックを作成しない。
- 参照実装（純 Python）を残し、決定論的な有限合成フィクスチャ（`n_nodes = 1..4`）で完全一致を検証する。
- ビルド並列数は最大 2（`CARGO_BUILD_JOBS=2`）に制限する。
- ビット単位再現性（bit-for-bit reproducible wheel）は独立検証を行わない限り主張しない。

## オフラインビルド例

```bash
CARGO_BUILD_JOBS=2 uv run --offline --no-project --with maturin \
  maturin build --release --offline --locked \
  --manifest-path optional_ffi/Cargo.toml \
  --out /tmp/optional_ffi_wheels \
  --interpreter "$(uv run --offline --locked python -c 'import sys; print(sys.executable)')"
```
