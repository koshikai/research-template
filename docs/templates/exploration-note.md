# 探索メモ（Exploration Note）

> 本ひな形は `record_category: template` です。実際の研究記録へ複製した後は `record_category: research`、`layer: exploration` として運用します。

## 要約

この探索で試した仮説・条件と、現時点で観測された事実を 1〜2 文で書く（確認済みの結論として断定しない）。

## 問い

- ラインカード: `docs/lines/<line-id>.md`
- 関連する判断: `docs/decisions/<adr>.md`（なければ「なし」）
- メタデータ契約の軸（固定値・独立管理）:
  - `document_state`: `draft` / `review` / `approved` / `superseded` / `archived`
  - `decision_state`: `not_applicable`（探索メモ単体では方針決定を行わない）
  - `run_state`: `incomplete` / `failed` / `completed` / `not_applicable`
  - `run_mode`: `layer` および `run_state` とは独立に記録する（過去の記録等で `run_mode` が欠落している場合は `unknown` のまま保持し、`layer` や `run_state` から自動推定・導出しない）
  - `evidence_class`: `hypothesis` / `empirical` / `finite_exhaustive`（明示した有限範囲での全数検証は探索層でも `finite_exhaustive` を用いてよいが、それにより自動的に `confirmation` へ昇格しない。混合主張へ一括 `exact` は付けない）
  - `layer`: `exploration`
  - `record_category`: `research`

### 条件・独立 seed・停止条件

| 項目 | 記入内容 |
| --- | --- |
| 対象範囲・比較対象 | モデル、入力範囲、ベースライン |
| 評価指標（単位・分母） | 指標名、単位、分母を必ず明記 |
| 独立 seed 一覧 | 例: `seed = 101, 102, 103`（決定論的計算なら「該当なし（決定論的）」と明記） |
| 計算・時間予算と停止条件 | 上限ステップ、時間上限、打ち切り条件 |
| 確認層（`confirmation`）への昇格条件 | 別の新規確認計画（事前登録）を参照して独立実行する条件を記す（元の探索記録・run 自体は改変・再実行・確認扱いでの公開をしない） |

## 結果

| 主張 ID (`local_id`) | 指標 | 観測値 | 単位・分母 | 証拠区分 (`evidence_class`) | 旧区分 (`legacy_evidence`) | run ID / 保存先 |
| --- | --- | --- | --- | --- | --- | --- |
| `exp-01` | 例: 精度 | `pending` | 例: `件数 / 全 100 件` | `hypothesis` | `exploratory` | `outputs/<exp>/<run_id>` |

- 統計検定を行っていない比較は「観測された差」として報告する。
- 失敗・打ち切り・計画からの変更点を省略せず記す。
- 完了済み run（`manifest.json` 公開済み）へは上書きせず、再試行は別 run ID または `resume_or_branch_run` で派生させる。

## 意味

探索結果から得られた仮説の絞り込みと、次に確認実験へ進むか破棄するかの示唆を書く。

## 限界

探索層（`exploration`）であるため、多重比較・条件探索によるバイアス、サンプル数不足、未検定・未形式化の制約を明記する。

## 再現方法

- 実行コマンド: `uv run --locked ...`
- 設定ファイル: `configs/<config>.yaml`（または JSON）
- 依存ロック: `uv.lock`（および該当する場合の `Cargo.lock`）
- `executing_commit`: `<40 桁小文字 hex SHA または null>`

## 出典

- `source_sha`: `<40 桁小文字 hex SHA または null>`（同一コミットで記録した場合は `executing_commit` と同値でよい）
- 参照リンク: `<repo>/<path>:<line>@<sha40>`
- 本文およびメタデータへ自己 SHA（`self_sha` / `document_sha256` / `blob_sha256`）を埋め込まない。

## 責務分離（実行承認・公開・独立検証）

| 区分 | 担当・状態 | 備考 |
| --- | --- | --- |
| 実験実行承認（Experiment Authorization） | 研究者 / `pending` | 計算資源・外部実行を伴う場合は実行前に承認を得る |
| 外部公開・本番反映（Publication / Integration） | 研究者 / `pending` | 探索記録は研究者の明示承認がある場合に限り、分離された Exploration チャネルでのみ共有可（確認層へ昇格する場合は別の新規計画・新規 run を作成し、元の探索記録・run を改変・再実行・確認公開しない） |
| 独立検証（Independent Verification） | 未実施 / `pending` | 確認層へ昇格する際に別コマンド・別担当者で再現確認する |
