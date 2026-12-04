# 統合メモ（Synthesis Memo）

> 本ひな形は `record_category: template` です。複数 run・複数ラインの知見を統合する正本メモとして複製した後は `record_category: research` として運用します。

## 要約

複数の実験・証明・調査記録を統合して言えることと、未解決のまま残る点を 1〜2 文で書く。

## 問い

- 対象ラインカード一覧: `docs/lines/<line-a>.md`, `docs/lines/<line-b>.md`
- 関連する判断: `docs/decisions/<adr>.md`
- メタデータ契約の軸（固定値・独立管理）:
  - `document_state`: `draft` / `review` / `approved` / `superseded` / `archived`
  - `decision_state`: `proposed` / `accepted` / `rejected` / `superseded` / `not_applicable`
  - `run_state`: `completed` / `not_applicable`（参照する親 run の状態と分離して記す）
  - `run_mode`: `layer` および `run_state` とは独立に記録する（過去の親 run 等で `run_mode` が欠落している場合は `unknown` のまま保持し、他軸から導出しない）
  - `evidence_class`: 各主張行に個別記載（混合主張へ文書レベルの一括 `exact` は禁止）
  - `layer`: `exploration` / `confirmation`（探索と確認が混在する場合は弱い側を明示し、主張表で層を分離する）
  - `record_category`: `research`
- 統合元の親 run 一覧（`aggregation_parents`）:
  - `run_id_1`（`layer`: ..., `run_state`: ..., `run_mode`: ... または `unknown`）
  - `run_id_2`（`layer`: ..., `run_state`: ..., `run_mode`: ... または `unknown`）

## 結果

| 主張 ID (`local_id`) | 要旨 | 単位・分母 | 証拠区分 (`evidence_class`) | 旧区分 (`legacy_evidence`) | 根拠 run ID / 文書 | `executing_commit` | `source_sha` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `syn-01` | 例: 有限範囲での一致 | 例: `16 / 16 状態` | `finite_exhaustive` | `exact` | `<run_id>` | `<sha40>` | `<sha40>` |
| `syn-02` | 例: 実測時間の差（未検定） | 例: `ms / 1 run` | `empirical` | `empirical` | `<run_id>` | `<sha40>` | `<sha40>` |

- 異なる `evidence_class` を含む統合メモでは、文書全体へ一括 `exact`（`blanket_legacy_evidence: "exact"`）を付けてはならない。
- 統計検定を行っていない数値差は「観測された差」として記す。

## 意味

統合した知見が研究計画・設計方針・次期確認実験へ与える影響を整理する。

## 限界

統合対象外とした run・失敗 run、証拠強度のばらつき、未検証の一般化範囲を明記する。

## 再現方法

- 集計・検証コマンド: `uv run --locked python scripts/validate_docs.py ...`
- 各親 run の検証: `uv run --locked python scripts/verify_run.py <run_dir>`
- `executing_commit`: `<40 桁小文字 hex SHA または null>`

## 出典

- `source_sha`: `<40 桁小文字 hex SHA または null>`
- 参照リンク一覧: `<repo>/<path>:<line>@<sha40>`
- 本文およびメタデータへ自己 SHA（`self_sha` / `document_sha256` / `blob_sha256`）を埋め込まない。

## 責務分離（実行承認・公開・独立検証）

| 区分 | 担当・状態 | 備考 |
| --- | --- | --- |
| 実験実行承認（Experiment Authorization） | 研究者 / `not_applicable` | 統合メモ自体は新規実験を実行しない（追加実験は別承認） |
| 独立検証（Independent Verification） | 独立検証者 / `pending` | 参照した親 run の整合性と引用範囲の独立確認 |
| 外部公開・本番反映（Publication / Integration） | 研究者 / `pending` | Hub マニフェストや外部公開物への反映は研究者が明示承認する |
