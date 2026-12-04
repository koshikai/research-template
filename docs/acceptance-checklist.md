# 受入条件と判定条件一覧（vNext MVP）

本一覧は、縦断 MVP の完了判定条件を項目ごとに定義する。すべての判定条件はローカル CPU 環境で実行・確認し、環境不足で未実行の項目は `pending` / 未検証として明示する。

## 1. 先行設計とガバナンス

- [ ] 設計 ADR（`docs/decisions/0001-vnext-architecture.md`）、固定インターフェース仕様（`docs/specs/interfaces-v2.md`）、ロードマップ（`docs/roadmap.md`）、本受入条件をコード実装より先にコミットする。
- [ ] 作業開始前・初回書き込み前・各コミット前に `owner.json`（`active=true`、owner 一致、`expires_utc` 有効、ブランチ一致）を確認する。
- [ ] `amend` / `reset` / `rebase` / `push` を行わず、マイルストーン単位でクリーンにコミットする。

## 2. P0: Run 不変性と後方互換

- [ ] 既存の 3 テスト（`tests/test_utils.py`）が変更なしで引き続き通過する。
- [ ] 全サポート書き込み経路（`save_params`, `save_results`, `save_artifact`, `setup_logger`, 保持済み `setup_logger` ハンドラの後続 `emit()`, `complete_run`, `fail_run`）が完了済み run への書き込みを拒否する。
- [ ] `run_provenance` が明示 `repository` 引数または呼び出し `cwd` 探索で実行コード SHA を取得し、`__file__` 基準でライブラリ側 SHA を誤記録せず、`source_sha` と `executing_commit` を分離する。
- [ ] 二重完了（double completion）、未完了・失敗 run の `latest` 非反映、パス脱出・symlink 拒否、並行ライター/完了処理の競合テストが通過する。
- [ ] `manifest.json` が宣言成果物の SHA-256 を記録し、自身を自己ハッシュしない。
- [ ] `config`, `seeds`, `code`, `lock`, `inputs`, `backend`, `runtime`, `aggregation_parents` で `missing` と `unknown` を区別する。
- [ ] v1 マニフェストの読み取り専用ロードが破壊的移行せず、より強い証拠へ誤ラベルしない。
- [ ] 読み取り専用 `verify_run` CLI と最小 CPU 計算サンプル（`scripts/run_cpu_example.py`）が動作し、改ざん検知テストが通過する。

## 3. P0: 文書・主張契約

- [ ] `document_state`, `decision_state`, `run_state`, `evidence_class`, `layer` が分離され、検証器とフィクスチャ（正常系・異常系）がテストされる。
- [ ] 主張ローカル ID、出典、`source_sha` と `executing_commit` のフィールド分離（同一コミット記録での同値・別コミットでの異値の両正常系を受理）、自己 SHA 禁止、混合主張の一括 `exact` 禁止、lint による証拠昇格禁止がテストされる。
- [ ] `lean_checked` / `paper_proof` / `finite_exhaustive` / `empirical` / `hypothesis` から旧区分 `exact` / `empirical` / `exploratory` への明示マップが動作する。

## 4. P1: 合成可能プロファイルと実測検証

- [ ] `python-uv`, `rust-cargo`, `docs-only`, `python-rust-ffi`, `lean4-lake` をサポートし、競合・既存先上書き・パス脱出・空ディレクトリ生成を拒否し、失敗時に既存ターゲットを汚さない。
- [ ] 生成した `python-uv` で `uv run` 相当のテストまたは `pytest` が通り、`docs-only` で Python/Rust/Lean なしで検証が通る。
- [ ] 生成した `rust-cargo`（および `python-rust-ffi` の Rust 部分）で `rustc`/`cargo 1.100.0` による `cargo test --locked`・ビルドメタデータ確認・Python 参照実装との結果一致テストが実際に通る。
- [ ] `maturin` および `lean`/`lake` が未導入であることを実測記録し、FFI ビルドは `pending`、Lean4 テンプレートは未検証（`sorry`/axiom/import 信頼境界明記）と明示する。偽の lock や偽の証明済み表記を一切含めない。

## 5. P1: オフライン連携（MathKB / Research Hub）

- [ ] MathKB 互換 JSONL 出力が固定 40 桁 SHA allowlist と承認済み記録のみを出力し、不正 `source_sha`・不正 `blob_sha256`・template/example/raw/log/secret/generated 混入を拒否し、運用カタログと研究コーパスを分離する。
- [ ] 読み取り専用モック MCP が検索・文書取得・証明依存取得の形状を提供し、`bodyHash` および `evidence={start, end, quote}` の不一致を拒否する。
- [ ] Hub source/figure マニフェスト契約と小規模フィクスチャ・データデモが、正本（MD/CSV/JSON/TeX/Lean）と派生 HTML の境界を検証する。

## 6. P1/P2: エージェント運用・移行計画・品質基準

- [ ] 簡潔な `AGENTS.md`、オフライン固定参照の `docs/common-rules.md`、タスク契約検証、失効 `owner.json` による自動再開停止テストが通る。
- [ ] T3 運用文書が観測済み機能のみを記し、テスト内でモデル API を一切呼ばない。
- [ ] 既存 5 研究リポジトリの読み取り専用ギャップ分析、段階移行計画、バージョン/タグ戦略案を文書化する（実リポジトリ変更・タグ作成なし）。
- [ ] `uv run --locked ruff format --check src scripts tests`、`uv run --locked ruff check src scripts tests`、`uv run --locked ty check`、`uv run --locked pytest` がすべて成功する。
- [ ] 最小デフォルト CI と明示的な任意プロファイル CI を整備する（リモート CI 実行済みとは主張しない）。
- [ ] README に Quickstart、実行例、スキーマ、ディレクトリ一覧、拡張ポイント、ADR、ロードマップ、移行計画、チェックポイントを揃える。
- [ ] 日本語文書が自然で簡潔であり、利用可能な文章チェックまたは未導入ツール（`textlint` 不在）を明記する。
- [ ] コミット対象はスコープ内のソース・テスト・文書のみとし、`outputs/` / `.venv` / キャッシュを含めない。
