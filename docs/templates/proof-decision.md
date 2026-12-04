# 証明・判断記録（Proof & Decision Record）

> 本ひな形は `record_category: template` です。数学的証明・形式検証の境界確認、または研究方針の判断記録へ複製した後は `record_category: research` として運用します。

## 要約

対象の命題・設計判断の結論、適用範囲、および現在の証明・承認状態を 1〜2 文で書く。

## 問い

- ラインカード: `docs/lines/<line-id>.md`
- 置き換え対象または関連判断: `docs/decisions/<adr>.md`（なければ「なし」）
- メタデータ契約の軸（固定値・独立管理）:
  - `document_state`: `draft` / `review` / `approved` / `superseded` / `archived`
  - `decision_state`: `proposed` / `accepted` / `rejected` / `superseded` / `not_applicable`
  - `run_state`: `completed` / `not_applicable`
  - `run_mode`: `layer` および `run_state` とは独立に記録する（過去の記録等で欠落している場合は `unknown` のまま保持し、他軸から導出しない）
  - `evidence_class`: `lean_checked` / `paper_proof` / `finite_exhaustive` / `empirical` / `hypothesis`
  - `layer`: `confirmation`（仮説段階の証明スケッチや未確定案は `exploration`）
  - `record_category`: `research`

### 証明の信頼境界（Trust Boundary）

| 区分 | 条件 | 未充足時の扱い |
| --- | --- | --- |
| `lean_checked` | `toolchain_verified: true`、`sorry` ゼロ、独自 `axiom` ゼロ、依存ピン固定 | Lean ツールチェーン未導入または未ビルド時は `unverified_template` / `pending` とし、`lean_checked` を名乗らない |
| `paper_proof` | 人手査読済みの数学的証明（未形式化であることを属性保持） | 査読未了やスケッチは `hypothesis` に留める |
| `finite_exhaustive` | 明示した有限ドメイン・境界内の全数検証 | 有限範囲外へ一般化しない |

## 結果

### 命題・主張と根拠

| 主張 ID (`local_id`) | 命題・判断内容 | 適用範囲・前提 | 証拠区分 (`evidence_class`) | 旧区分 (`legacy_evidence`) | 根拠位置（1 始まり行範囲） |
| --- | --- | --- | --- | --- | --- |
| `prf-01` | 例: 有限状態の性質 | 例: `1 <= n <= 12` | `finite_exhaustive` | `exact` | `<repo>/<path>:<start>-<end>@<sha40>` |

### 検討した選択肢と判断理由

- 選択肢 A: 内容・利点・欠点
- 選択肢 B: 内容・利点・欠点
- 採用方針と理由: 根拠となる命題 ID・run ID・固定リンクを添える。

## 意味

この証明・判断が後続の実験、実装、他ラインへ与える影響と見直し条件を書く。

## 限界

未形式化部分、前提仮定の強さ、計算境界、反例探索の未実施範囲を明記する。

## 再現方法

- 検証コマンド（有限全探索または契約検証）: `uv run --locked ...`
- 形式検証コマンド（Lean 導入環境のみ）: `lake build`（未導入環境では `pending` と明記し、偽の `lake-manifest.json` を置かない）
- `executing_commit`: `<40 桁小文字 hex SHA または null>`

## 出典

- `source_sha`: `<40 桁小文字 hex SHA または null>`
- 依存命題・参照文書: `<repo>/<path>:<start>-<end>@<sha40>`
- 本文およびメタデータへ自己 SHA（`self_sha` / `document_sha256` / `blob_sha256`）を埋め込まない。

## 責務分離（実行承認・公開・独立検証）

| 区分 | 担当・状態 | 備考 |
| --- | --- | --- |
| 実験実行承認（Experiment Authorization） | 研究者 / `pending` | 証明に伴う追加計算やツール導入は別途承認を得る |
| 独立検証（Independent Verification） | 独立査読者 / `pending` | 証明の行範囲引用・依存関係・全探索スクリプトの独立確認 |
| 外部公開・本番反映（Publication / Integration） | 研究者 / `pending` | 判断の `accepted` 確定、push / PR / MathKB 反映は研究者が所有する |
