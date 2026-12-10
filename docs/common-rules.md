# 共通研究ルール（オフライン固定参照版）

- rules_version: `1.0.0`
- effective_date: `2026-12-04`
- scope: `research-template vNext` および合成プロファイル生成プロジェクト

## 1. 実行と記録

1. 完了済み run（`manifest.json` 公開済み）は API 経由で変更しない。再試行は新しい run ID で行い、必要なら `parent_run_id` で連結する。
2. 指標には単位と分母を必ず添える。統計検定を行っていない比較は「観測された差」として報告する。
3. 未完了または失敗した run は `latest` に昇格させない。

## 2. 文書・主張・証拠区分

1. 正本は日本語 Markdown とし、要約・問い・結果・意味・限界・再現方法・出典を明記する。
2. `document_state`, `decision_state`, `run_state`, `evidence_class`, `layer`（`exploration` / `confirmation`）, `record_category`（`research` / `template` / `operations` / `generated` / `raw` / `secret`）を分離する。
3. 混合した証拠区分を持つ主張一覧に一括で `exact` を付与しない。lint や変換処理で証拠区分を上位へ昇格させない。
4. `source_sha`（出典スナップショット SHA）と `executing_commit`（実行コード SHA）は別フィールドとして記録し、文書本文に自己 SHA を埋め込まない。
5. 新しく書く研究文書・更新中の索引は、検索と引用の精度を保つため次の構造規約に従う（凍結済みの過去記録は書き直さない）。
   - 冒頭に問いへの答えを 1 段落で置き、結論・主要数値（単位と分母）・証拠区分・主な前提をまとめる。
   - 節の見出しは `##` にし、「決定：…」「結果：…」「制約・前提：…」「反例・失敗例：…」のように役割と主題を入れる。
   - 1 段落・1 箇条書きに 1 つの論点だけを書く。
   - 表の直前に要点を 1 文で書く。長くなる項目を表の 1 マスに詰め込まず、表の後に `###` 節と箇条書きで展開する。
   - 方針や決定が置き換わったときは、先頭付近の `Status`（および機械可読状態）に後続の決定へのリンクを書く。

## 3. ツールチェーンと可搬コマンド

- Python 検査: `uv run --locked ruff format --check src scripts tests && uv run --locked ruff check src scripts tests && uv run --locked ty check && uv run --locked pytest`
- Rust 検査（Rust プロファイルのみ）: `cargo test --locked`
- 未導入ツール（`maturin`, `lean`, `lake` 等）は未検証・`pending` と明記し、偽のロックや偽の検証済み表記を行わない。

## 4. エージェント運用境界

1. 1 worktree につき実装 writer は 1 つとし、開始前・書き込み前・コミット前に `owner.json` の有効性を確認する。
2. 科学的判断、本番デプロイ、push/PR/main 統合は研究者の明示承認を必要とする。
