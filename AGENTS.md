# AGENTS.md

README と該当するラインカードを読み、現在の問い、作業範囲、関連する判断を確認する。
研究の進め方は [README](README.md#実験) を参照する。

- 共有する研究ロジックは `src/`、実行 CLI は `scripts/`、設定は `configs/` に置く。
- 計画、結果、判断を記す文書では、コミットと個別の run ID を参照する。完了した run は保存し、再試行は別の run として扱う。
- 指標には単位と分母を添え、証拠を exact、empirical、exploratory のいずれかで記す。検定していない比較は観測された差として報告する。
- 保留したラインを再開するときは、ラインカードの再開条件を確認する。
- MathKB を使う研究では、過去の判断・実験結果・run 履歴・設計理由を調べるときに `research_search` を先に呼ぶ。必要な箇所を `research_get` で読み、夜間同期より新しい変更や数値は作業ツリーで確認する。文書の配置と引用形式は [README の MathKB の節](README.md#mathkb-で検索する)を参照する。
- コード変更後は `uv run --locked ty check` と `uv run --locked pytest` を実行する。整形は `uv run --locked ruff format src scripts tests` を使う。
