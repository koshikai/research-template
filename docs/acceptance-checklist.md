# 受入条件と判定条件一覧（vNext MVP）

本一覧は、縦断 MVP の完了判定条件を項目ごとに定義し、ローカル CPU 実測結果を記録する。環境不足や範囲外で未実行の項目は未達のまま `pending` / 未検証として明示する。

## 1. 先行設計とガバナンス

- [x] 設計 ADR（`docs/decisions/0001-vnext-architecture.md`）、固定インターフェース仕様（`docs/specs/interfaces-v2.md`）、ロードマップ（`docs/roadmap.md`）、本一覧をコード実装より先にコミットした（`a754a86496ed133bbfcb31ffe7b961501dab099a`）。
- [x] 作業開始前・初回書き込み前・各コミット前に `owner.json`（`active=true`、owner 一致、`expires_utc` 有効、ブランチ一致）を確認した。
- [x] `amend` / `reset` / `rebase` / `push` を行わず、マイルストーン単位でクリーンにコミットした。

## 2. P0: Run 不変性と後方互換

- [x] 既存の 3 テスト（`tests/test_utils.py`）が変更なしで引き続き通過する。
- [x] 全サポート書き込み経路（`save_params`, `save_results`, `save_artifact`, `setup_logger`, 保持済み `setup_logger` ハンドラの後続 `emit()`, `complete_run`, `fail_run`）が完了済み run への書き込みを同一 run ロック下で拒否する。
- [x] `handle()` と `complete_run()` のロック順を `run_lock -> handler.lock` に統一し、ABBA デッドロック回帰テストおよび親プローブを通過した。
- [x] `run_provenance` が明示 `repository` 引数または呼び出し `cwd` 探索で実行コード SHA を取得し、`__file__` 基準でライブラリ側 SHA を誤記録せず、`source_sha` と `executing_commit` を分離する。
- [x] 二重完了、未完了・失敗 run の `latest` 非反映、`output_root` 外への `latest` 非更新、パス脱出・symlink 拒否、並行ライター/完了処理の競合テストが通過する。
- [x] `manifest.json` が宣言成果物の SHA-256 を記録し、自身を自己ハッシュせず、v2 manifest 構造矛盾（`run_state`, `run_id`, フィールド型）を拒否する。
- [x] `config`, `seeds`, `code`, `lock`, `inputs`, `backend`, `runtime`, `aggregation_parents` で `missing` と `unknown` を区別する。
- [x] v1 マニフェストの読み取り専用ロードが破壊的移行せず、より強い証拠へ誤ラベルしない。
- [x] 読み取り専用 `verify_run` CLI と最小 CPU 計算サンプル（`scripts/run_cpu_example.py`）が動作し、改ざん検知テストが通過する。

## 3. P0: 文書・主張契約

- [x] `document_state`, `decision_state`, `run_state`, `evidence_class`, `layer`（探索/確認）, `record_category`（コーパス収容区分）の 6 軸が分離され、検証器とフィクスチャがテストされる。
- [x] 主張ローカル ID、出典、`source_sha` と `executing_commit` のフィールド分離（同一コミット記録での同値・別コミットでの異値の両正常系を受理）、自己 SHA 禁止、混合主張の一括 `exact` 禁止、lint による証拠昇格禁止がテストされる。
- [x] `lean_checked` / `paper_proof` / `finite_exhaustive` / `empirical` / `hypothesis` から旧区分 `exact` / `empirical` / `exploratory` への明示マップが動作する。

## 4. P1: 合成可能プロファイルと実測検証

- [x] `python-uv`, `rust-cargo`, `docs-only`, `python-rust-ffi`, `lean4-lake` をサポートし、競合・既存先上書き・パス脱出・空ディレクトリ生成を拒否し、失敗時に既存ターゲットを汚さない。
- [x] 生成した `python-uv` で実測 `.python-version`（`3.13.9`）と実 `uv lock --offline`（SHA-256 記録、偽ロックなし）を生成し、生成先の独立環境で `uv sync --locked --offline`・`ruff`・`ty`・`pytest` がすべて通り、`docs-only` で Python/Rust/Lean なしで検証が通る。
- [x] 生成した `rust-cargo`（および `python-rust-ffi` の Rust 部分）で `rustc`/`cargo 1.100.0` による実 `Cargo.lock` 生成・`cargo test --locked`・ビルドメタデータ確認・Python 参照実装との結果同値テストが実際に通る。
- [x] テンプレート単体の合成した 1〜12 ノードの全 8,190 状態（8,190 / 8,190 状態）で外部関数連携（FFI）の確認を完了した（`docs/releases/v0.1.0.md:27,33`）。wheel のハッシュはビルドごとに変わり、ビット単位の再現性は主張しない。
- [ ] `pending`: 既存の研究リポジトリへの FFI 適用と他のプラットフォームでの動作は未実施・未検証である（`maturin` 未導入環境では `ffi/profile-status.json` に `pending` を記録する）。
- [ ] `pending`: Lean 4 / `lake` / `mathlib` による形式証明の実検証（ローカル環境に `lean`/`lake`/`elan` 未導入のため `lean/toolchain-status.json` に `unverified_template` を明示。偽のロック・検証済み表記なし）。

## 5. P1: オフライン連携（MathKB / Research Hub）

- [x] MathKB 互換 JSONL 出力が固定 40 桁 SHA allowlist と承認済み記録のみを出力し、不正 `source_sha`・不正 `blob_sha256`・template/example/raw/log/secret/generated 混入を拒否し、運用カタログと研究コーパスを分離する。
- [x] 読み取り専用の模擬 MCP が検索・文書取得・証明依存取得の形状を提供する。外部の知識ベースの証明グラフ仕様（1 始まり・両端を含む行範囲、CRLF・日本語対応、`bodyHash = sha256(utf8(body))`）に照らし、行範囲や `bodyHash` の不一致を拒否する。具体的な対応関係は非公開側に置く。
- [x] Hub source/figure マニフェスト契約と小規模フィクスチャ・データ契約デモが、正本（MD/CSV/JSON/TeX/Lean）と派生 HTML の境界を検証する（本番 UI・デプロイは範囲外）。

## 6. P1/P2: エージェント運用・移行計画・品質基準

- [x] 簡潔な `AGENTS.md`、オフライン固定参照の `docs/common-rules.md`、タスク契約検証、失効 `owner.json` による自動再開停止テストが通る。
- [x] T3 運用文書が観測済み機能のみを記し、テスト内でモデル API を一切呼ばない。
- [x] 既存 5 研究リポジトリの読み取り専用ギャップ分析、段階移行計画、バージョン/タグ戦略案を文書化した（実リポジトリ変更・タグ作成なし）。
- [x] `uv run --locked ruff format --check src scripts tests`、`uv run --locked ruff check src scripts tests`、`uv run --locked ty check`、`uv run --locked pytest` がすべて成功する。
- [x] 最小の既定 CI（ワークフロー `CI`、`.github/workflows/ci.yml`）と任意プロファイル CI（ワークフロー `Optional Profiles CI`、`.github/workflows/ci-optional-profiles.yml`）を整備した。MVP 作業時点は `push` 禁止のためリモート CI 未実施だったが、後に公開済みコミット `8545792` の push で `CI`（Ruff・ty・pytest・オフライン生成確認）の成功を確認した（2026-12-04T16:07Z、結果 `success`）。現在の枝に `push` の許可は無く、`Optional Profiles CI` は未実施のまま。
- [x] README に Quickstart、実行例、スキーマ、ディレクトリ一覧、拡張ポイント、ADR、ロードマップ、移行計画、チェックポイントを揃えた。
- [ ] `pending`: `textlint` による日本語校正（ローカル環境に `textlint` 未導入のため `scripts/validate_docs.py --prose-dir` で禁止語ゼロを確認し、`textlint` 不在を明記）。
- [x] コミット対象はスコープ内のソース・テスト・文書のみとし、`outputs/` / `.venv` / キャッシュを含めない。
- [ ] 親・独立レビュー担当の責務: 最終の独立レビューおよび統合判定（本 writer 自身では完了を主張しない）。
