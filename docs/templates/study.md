# 研究の題名

問いへの答えを冒頭の一段落にまとめる。主要な値には単位と分母を添え、証拠の区分と結論が成り立つ条件を書く。計画段階では、何を確かめるかを書く。

## 問い

- ラインカードと関連する判断へのリンク
- メタデータ契約の 6 軸:
  - `document_state`: `draft` / `review` / `approved` / `superseded` / `archived`
  - `decision_state`: `proposed` / `accepted` / `rejected` / `superseded` / `not_applicable`
  - `run_state`: `incomplete` / `failed` / `completed` / `not_applicable`
  - `evidence_class`: `lean_checked` / `paper_proof` / `finite_exhaustive` / `empirical` / `hypothesis`（旧区分 `exact` / `empirical` / `exploratory` との対応は主張ごとに記す。混合主張へ一括 `exact` は付けない）
  - `layer`: `exploration` / `confirmation`
  - `record_category`: `research`
- 比較対象、対象範囲、評価指標、単位、分母
- 設定、独立 seed、停止条件、判定条件。該当しない項目は理由を書く

## 結果

表の前に、主な結果を一文で書く。

| 主張 ID | 指標 | 値 | 単位・分母 | 証拠区分 | run ID と保存先 |
| --- | --- | --- | --- | --- | --- |

計画との差、失敗や打ち切り、検定していない比較（観測された差）を明記する。

## 意味

結果から言えることと、次の判断への影響を書く。

## 限界

有限範囲、未形式化、未検定、サンプル数などの制約を書く。

## 再現方法

実行コマンド、設定ファイル、依存ロック、`executing_commit`（40 桁 SHA）を記す。

## 出典

参照した文書・データの `source_sha`（40 桁 SHA。同一コミット記録なら `executing_commit` と同値でよい）と固定リンクを書く。MathKB で照合できる文書の引用には `<repo>/<path>@<sha>:L<開始行>-L<終了行>` を使う。自己 SHA は本文に埋め込まない。

## 判断

結果を受けた次の作業と、判断を記した文書へのリンクを書く。
