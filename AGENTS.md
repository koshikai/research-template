# AGENTS.md

[README](README.md)、[共通研究ルール](docs/common-rules.md)、および該当するラインカードを読み、現在の問い、作業範囲、関連する判断を確認する。
研究の進め方は [README](README.md#実験) と [エージェント運用仕様](docs/specs/agent-operations.md) を参照する。

- 共有する研究ロジックは `src/`、実行 CLI は `scripts/`、設定は `configs/` に置く。
- 完了済み run（`manifest.json` 公開済み）へ API 経由で書き込まない。再試行は別 run ID または `resume_or_branch_run` で派生させる。
- 指標には単位と分母を添え、証拠区分（`lean_checked` / `paper_proof` / `finite_exhaustive` / `empirical` / `hypothesis` と旧区分 `exact` / `empirical` / `exploratory`）を明記する。混合主張へ一括 `exact` を付けず、lint による証拠昇格を行わない。検定していない比較は観測された差として報告する。
- 計画、結果、判断を記す文書では、出典の `source_sha` と実行時の `executing_commit` を独立して記録し、個別の run ID を参照する。
- 新しく書く研究文書と更新中の索引は、[共通研究ルール](docs/common-rules.md#2-文書主張証拠区分)の構造規約（冒頭 1 段落要約、`##` の役割＋主題見出し、1 段落 1 論点、表直前の要点 1 文と巨大セル回避、`Status` への後続決定リンク）に従う。凍結済みの過去記録は書き直さない。
- MathKB を使う研究では、過去の判断・実験結果・run 履歴・設計理由を調べるときに `research_search` を先に呼ぶ。必要な箇所を `research_get` で読み、夜間同期より新しい変更や数値は作業ツリーで確認する。文書の配置と引用形式は [README の MathKB の節](README.md#mathkb-で検索する)を参照する。
- 1 worktree につき実装 writer は 1 つとし、開始・書き込み・コミット前に `owner.json` の有効性を確認する。科学的判断と `push` / 本番反映は研究者が所有する。
- 未導入ツール（`maturin`, `lean`, `lake` 等）は未検証・`pending` と明記し、偽の lock・偽の証明済み表記・偽の計測値を書かない。
- コード変更後は `uv run --locked ruff format --check src scripts tests`、`uv run --locked ruff check src scripts tests`、`uv run --locked ty check`、`uv run --locked pytest` を実行する。整形は `uv run --locked ruff format src scripts tests` を使う。
