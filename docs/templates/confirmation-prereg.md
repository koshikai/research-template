# 確認実験プレレジ・検証記録（Confirmation Preregistration & Verification）

> 本ひな形は `record_category: template` です。実際の確認実験へ複製した後は `record_category: research`、`layer: confirmation` として運用します。

## 要約

事前登録した検証対象の仮説・判定条件と、実行後に得られた検証結果の要点を 1〜2 文で書く（実行前は `pending` と明記する）。

## 問い

- ラインカード: `docs/lines/<line-id>.md`
- 元となる探索メモ: `docs/studies/<exploration-note>.md`
- 関連する判断: `docs/decisions/<adr>.md`
- メタデータ契約の軸（固定値・独立管理）:
  - `document_state`: `draft` / `review` / `approved` / `superseded` / `archived`
  - `decision_state`: `proposed` / `accepted` / `rejected` / `superseded` / `not_applicable`
  - `run_state`: `incomplete` / `failed` / `completed` / `not_applicable`
  - `run_mode`: `layer` および `run_state` とは独立に記録する（過去の記録等で欠落している場合は `unknown` のまま保持し、他軸から導出しない）
  - `evidence_class`: 主張ごとに `lean_checked` / `paper_proof` / `finite_exhaustive` / `empirical` / `hypothesis` を明示（混合主張へ一括 `exact` を付けない）
  - `layer`: `confirmation`
  - `record_category`: `research`
- 探索からの昇格原則: 元の探索メモや探索 run を改変・再実行・直接確認公開してはならず、本ひな形による独立した新規の事前登録計画・新規 run を作成して元記録を参照する。

### 事前登録仕様（実行前に固定）

| 項目 | 固定内容 |
| --- | --- |
| 検証する仮説・主主張 | 実行前に文言を固定する |
| 比較対象（ベースライン / 対照群） | 同一評価条件で比較する対象 |
| 主評価指標・単位・分母 | 指標名、単位、分母 |
| 独立 seed 一覧 | 実行前に固定した seed 集合（決定論的全探索なら範囲と状態数を明記） |
| 統計検定または全探索の判定条件 | 採択・棄却・保留の閾値（未検定なら「未検定・観測された差のみ」と明記） |
| 停止条件・異常時方針 | 失敗・タイムアウト時は `fail_run` で確定し `latest` へ昇格させない |
| 事前登録固定コミット (`prereg_commit`) | `<40 桁小文字 hex SHA>` |

## 結果

| 主張 ID (`local_id`) | 指標 | 値 | 単位・分母 | 証拠区分 (`evidence_class`) | 旧区分 (`legacy_evidence`) | run ID | `verify_run` 結果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `conf-01` | 例: 遷移一致率 | `pending` | 例: `16 / 16 状態` | `finite_exhaustive` | `exact` | `outputs/<exp>/<run_id>` | `pending` |

- 事前登録からの逸脱があった場合は、項目・理由・影響範囲を明記し、逸脱後の解析は `exploration` 扱いとして分離する。
- lint や変換処理で証拠区分を上位へ昇格させない。

## 意味

事前登録の判定条件に照らした解釈と、研究ラインの次の方針への影響を記す。

## 限界

有限ドメインの範囲、モデル仮定、未検証環境、統計検出力、未形式化の範囲を明記する。

## 再現方法

- 実行コマンド: `uv run --locked ...`
- 検証コマンド: `uv run --locked python scripts/verify_run.py <run_dir>`
- 設定ファイル・依存ロック: `configs/<config>.yaml`、`uv.lock`（該当時は `Cargo.lock`）
- `executing_commit`: `<40 桁小文字 hex SHA または null>`

## 出典

- `source_sha`: `<40 桁小文字 hex SHA または null>`
- 参照リンク: `<repo>/<path>:<line>@<sha40>`
- 本文およびメタデータへ自己 SHA（`self_sha` / `document_sha256` / `blob_sha256`）を埋め込まない。

## 責務分離（実行承認・公開・独立検証）

| 区分 | 担当・状態 | 確認記録 |
| --- | --- | --- |
| 実験実行承認（Experiment Authorization） | 研究者 / `pending` | 実行前プレレジ承認者・承認日・対象コミット |
| 独立検証（Independent Verification） | 独立検証者 / `pending` | `verify_run` 実行ログ、参照実装との一致確認、別環境再現の有無 |
| 外部公開・本番反映（Publication / Integration） | 研究者 / `pending` | push / PR / Hub 反映 / 原稿採用の明示承認（自動実行しない） |
