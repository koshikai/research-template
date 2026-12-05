# research-template vNext ロードマップ

基点コミット: `1e59eed68ff4932ad03b12ef6230a36837c94bef`
ブランチ: `vnext/neon-mvp-20261204`

## マイルストーン一覧

| 段階 | 範囲 | 成果物 | コミット / 状態 |
| --- | --- | --- | --- |
| M1 | 設計先行確定 | ADR-0001、固定インターフェース仕様、ロードマップ、受入条件一覧 | 完了（`a754a86496ed133bbfcb31ffe7b961501dab099a`） |
| M2 | P0 基盤実装 | run 不変性・同一 run ロック統一・ABBA デッドロック対策・v1 互換・CPU サンプル・文書主張契約 | 完了（`ab1ef6bdac615c10fd6d76c711ea4d694d05e19d`、親独立検証 19 passed + ABBA プローブ PASS） |
| M3 | P1 合成と連携 | プロファイル合成（Python/Rust/docs/FFI/Lean 未検証）、Rust 1.100 実測参照同値、オフライン MathKB JSONL・モック MCP（CRLF/日本語行範囲）・Hub マニフェスト、v2 manifest 構造矛盾検証 | 完了（`d638c7dbc1e407f81772dabe67336e541c688d84`、30 passed） |
| M4 | P2 計画・運用・仕上げ | 5 リポジトリ読み取り専用ギャップ分析、段階移行計画、タグ戦略案、エージェント運用・T3 観測範囲文書、README・CI 整備、全 CPU 検証 | 完了（最終コミット） |

## 未実装・`pending` 項目と MVP 外の範囲

- 環境未導入や未実施により `pending` / 未検証のまま残した項目:
  - 外部関数連携（FFI）の残課題: テンプレート単体の合成した 1〜12 ノードの全 8,190 状態（8,190 / 8,190 状態）での確認は済み（`docs/releases/v0.1.0.md:27,33`）。既存の研究リポジトリへの適用は未実施で、他のプラットフォームも未検証である。wheel のハッシュはビルドごとに変わり、ビット単位の再現性は主張しない（`maturin` 未導入環境では `ffi/profile-status.json` に `pending` を記録）。
  - Lean 4 / `lake` / `mathlib` の実型検査・証明検査（`lean`/`lake`/`elan` 未導入のため `lean/toolchain-status.json` に `unverified_template` を記録）
  - `textlint` による日本語校正（`textlint` 未導入のため `scripts/validate_docs.py --prose-dir` による簡易用語検査を実施し、`textlint` 不在を明示）
  - 任意ワークフロー `Optional Profiles CI`（`.github/workflows/ci-optional-profiles.yml`）の実走（未実施のまま）。なお既定ワークフロー `CI`（`.github/workflows/ci.yml`、Ruff・ty・pytest・オフライン生成確認）は MVP 作業時点では `push` 禁止のため未実施だったが、後に公開済みコミット `8545792` の push で成功を確認した（2026-12-04T16:07Z、結果 `success`）。現在の枝に `push` の許可は無い。
- **本 MVP の対象外**:
  - GitHub への `push`、`main` 統合、PR 作成、Git タグ作成
  - 本番デプロイ、MathKB 本番 DB・インデックス・認証への書き込み、Research Hub 本番 UI・HTML 公開
  - 既存 5 研究リポジトリへの書き込み・実験実行・履歴引用の書き換え
  - GPU / Colab 実行、有料 API 呼び出し、モデル・T3 設定変更や再起動
  - 最終の独立レビュー（親スレッドおよび別 Neon 読み取り専用スレッドの責務）
