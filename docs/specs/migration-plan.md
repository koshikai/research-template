# P2 既存 5 研究リポジトリ ギャップ分析と段階移行計画

本計画は既存リポジトリを読み取り専用（固定 SHA 参照）で分析した結果をまとめたものであり、既存ファイルの移動、過去引用の書き換え、実リポジトリへの書き込み、Git タグ作成は行わない。

## 1. 読み取り専用ギャップ分析一覧

| リポジトリ（参照固定 SHA） | 既存の強み | vNext との主なギャップ | 推奨対応（承認後） |
| --- | --- | --- | --- |
| `bn_edge_removal` (`4107d62f0b719c348313c1f7c4719dd059478d85`) | 日本語 `docs/README.md`、問い/判定先行、追記訂正ルール、論文/run 対応表、`docs-check` | v2 run マニフェスト（全経路書き込み拒否・成果物 SHA-256）と 6 軸契約 JSON の自動検証が未統一 | 新規実験から v2 run API を採用。過去 `experiments/` は改変せず維持 |
| `bn-transfer-edge-control` (`1f1a13ea742113d1063fb6963b13274d7d30d1c4`) | `exploration` / `confirmation` 層の明確な分離、承認と記録の分離、厳格な `result_schema.md` | 特化スキーマ自体は堅牢であり置換不要。共通契約メタデータ（`record_category`, `evidence_class`）の橋渡しのみ不足 | 特化スキーマはそのまま保持し、MathKB/Hub 出力用メタデータのみ外付けで連携 |
| `boolean-multi-agent-control` (`32aecd8533a0b073b51b1bc4c6d9efff2f26dd90`) | `experiments/`・`results/`・`verification/`・`paper/` の分離、保存済み CSV/JSON からの作図 | `verification/` と `results/` の来歴 SHA・選定済み集計マニフェストがテンプレート標準と未統合 | 新規図表から Hub マニフェスト契約を適用。既存配置は移動しない |
| `bn-core-rs` (`84c6ef08b5c0149381f5d0366ba99b551e13e95f`) | `cargo test --locked`、任意 PyO3/`maturin`、`build_info()` + wheel SHA 記録 | テンプレート本体側からの `python-rust-ffi` 合成手順・未導入時 `pending` 記録の標準化が未整備 | テンプレートの `rust-cargo` / `python-rust-ffi` プロファイル基準と整合維持 |
| `edge-removal-transfer-overview` (`25e53bd1a11e20ca28af7fc982c08c2c58567dbf`, portal `9ad1e202408ade9b9dc9f71d74eec6a9e7863585`) | `doc_key=repo:path`、固定 40 桁 SHA の `sources.yaml`、`source_sha` と実行コミットの分離 | テンプレート・運用カタログと研究コーパスの自動分離、秘密情報/生ログ混入拒否の共通化が未整備 | オフライン出力アダプタの allowlist と `record_category` 分離を段階導入 |

補足接続先: `mathkb` (`f99e59c0463aa82b916264b64851efb0e60bca98`) の `ingest_research_kb.ts` と `src/lib/proofGraph.ts:62-91` とは、オフライン JSONL および 1 始まり行範囲 span 検証で互換性を維持する。

## 2. 段階的採用手順（非破壊）

1. **第 1 段階（新規作業のみ）**: 新規に立ち上げる研究ライン・リポジトリから vNext テンプレートとプロファイル合成を採用する。既存リポジトリには一切手を加えない。
2. **第 2 段階（重要文書への外付け契約追加）**: 既存リポジトリで今後作成する重要文書・新規 run に限り、v2 run API と文書・主張契約メタデータを追加する。過去の v1 成果物や過去引用（`<repo>/<path>:<line>@<sha>`）は書き換えない。
3. **第 3 段階（個別承認後の任意再構成）**: 研究者がリポジトリ単位で明示承認した場合のみ、ディレクトリ整理やオフライン連携の自動出力を導入する。

## 3. バージョン・タグ・リリース戦略

- **テンプレート本体バージョン**: SemVer を採用する。1.0.0 より前は、利用者に影響する変更をマイナー版で行うことがある。
  - `v0.1.0`: vNext の最初の試用版。内容と制約は [`docs/releases/v0.1.0.md`](../releases/v0.1.0.md) に記す。`pyproject.toml` の `version = "0.1.0"` は以前の `main`（`1e59eed68ff4932ad03b12ef6230a36837c94bef`）と同じ値なので、版の識別にはタグとコミット SHA を使う。
  - 以前の案にあった `v1.x`（元の `research-line-template` 系統、`6979d9802a512925706cc6c1eb37e8f184457bcf`）と `v2.0.0-alpha.1` の呼び方は使わない。
  - 1.0.0 は、実際の 1 研究ラインでの試験運用、`maturin` と Lean の実測環境での確認、本番 MathKB / Hub への接続の承認を経てから判断する。
- **スキーマバージョンの独立管理**: `run_manifest` (`1` / `2`)、`document_contract` (`1`)、`hub_manifest` (`1`)、`common-rules` (`1.0.0`) はテンプレートのパッケージバージョンとは独立して版管理し、非互換変更時のみインクリメントする。
- **タグと公開の扱い**: Git タグの作成、`push`、GitHub Release の作成は本人の承認後に行う。
