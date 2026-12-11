# 研究プロジェクトテンプレート

GitHub の Use this template でリポジトリを作成し、クローン先で次を実行します。手順には Python と uv が必要です。

```bash
uv run --no-project python scripts/rename_project.py my_research
uv sync --locked
uv run --locked pytest
```

`my_research` はプロジェクトに合わせて変更します。初期設定が済んだら、この README に研究の目的とラインカードへのリンクを置きます。

## 研究ライン

[ラインカード](docs/templates/research-line.md)を `docs/lines/<line-id>.md` にコピーします。複数のリポジトリを使うラインでは、カードを置く場所を一つに決め、各 README から同じカードにリンクします。次の作業や状態を決めたときに、カードの更新日と判断へのリンクを更新します。

置き場所によって、MathKB で検索するときの文書種別（`kind`）が決まります。

| 記録 | 置き場 | MathKB の種別 |
| --- | --- | --- |
| ラインカード | `docs/lines/` | `doc` |
| 研究計画と結果 | [ひな形](docs/templates/study.md)を `docs/studies/` にコピー | `study` |
| 計画・実験報告を分ける場合 | 計画は `docs/plans/`、実験報告は `docs/experiments/` | `plan` / `experiment` |
| 方針と判断理由 | [ひな形](docs/templates/decision.md)を `docs/decisions/` にコピー | `adr` |

実験設定は `configs/`、実装は [src/](src/)、実行 CLI は [scripts/](scripts/) に置きます。

### 判断を置き換える

判断の冒頭にある `decision_state` には `proposed`（提案中）、`accepted`（採用）、`rejected`（却下）、`superseded`（置換済み）のいずれかを記します。

判断を置き換えたら、新しい判断の `supersedes` に旧文書のパス（例 `["docs/decisions/0001-example.md"]`）、旧文書の `superseded_by` に新文書のパスを書きます。MathKB の自動抽出には、同じリポジトリ内にあり、どちらも索引の収録対象となるパスを使います。別リポジトリの判断を置き換える場合は本文にコミットを固定したリンクを置き、検索結果への反映は同期の担当者に伝えます。

一部の節だけを置き換えるときは、両方のパスの末尾に `#旧文書の対象節名` を添え、本文に変更の範囲を書きます。旧文書全体が置き換わったときは、旧文書の `decision_state` を `superseded` にします。

## 実験

1. 実行前に、問い、比較対象、指標、判断基準を研究計画に書きます。
2. 実験ごとに必要な設定と実行 CLI を追加します。[run 記録用の関数](src/ai_research_template/utils.py)を使うと、出力を `outputs/<experiment>/<run_id>/` にまとめられます。
3. 実行前に `run_provenance` で実行情報を取得します。実行後に `save_params` と `save_results` で保存し、`complete_run` で完了を記録します。報告には個別の run ID と保存先を記します。未コミットの変更がある run を引用する場合は、差分も保存します。

外部の計算バックエンドを使った run では、実際に選ばれた実装と、ビルドや配布物を特定できる情報（ビルド時のコミットや wheel の SHA-256 など）を記録します。たとえば `provenance["external_dependencies"]` に入れて `complete_run` に渡すと、`manifest.json` に引き継がれます。

`outputs/` は Git の追跡対象外です。共有が必要な成果物の保管先は、研究報告に記します。再試行には別の run ID を使います。

## MathKB で検索する

新しいリポジトリを索引に載せるときは、同期の担当者に対象ブランチと収録する文書のパスを伝えます。同期側でリポジトリとパスを登録してから、対象ブランチに入ったコミットの文書が夜間同期で反映されます。現行の書き出しは、前後の空白を除いて 200 文字未満の Markdown を除外します。登録時に `docs/templates/` は収録範囲から外します。

検索結果に表示するライン状態（`active` / `closed`）は、同期側でリポジトリごとに設定します。ラインの状態を変えたときはカードと判断の記録を更新し、検索結果の表示も変える場合は同期の担当者に伝えます。

実験報告には run ID、実行コードのコミット、指標の単位と分母、成果物の保存先を記します。`outputs/` の `manifest.json` は実行記録に使います。MathKB で `kind=run` として検索するには、同期側で run を収穫対象に加え、overview の `kb/runs.jsonl` に反映する必要があります。

同期後は `research_search` に `repo` と `kind` を指定して検索し、`research_get` に `docKey`（`<repo>:<path>`）と `commitSha` を渡して、登録した版の本文を確認します。本文の引用には `<repo>/<path>@<sha>:L<開始行>-L<終了行>` を使い、`research_verify_citations` で照合できます。run を検索するときは `kind=run` を明示します。

同期の仕様は [overview の書き出しスクリプト](https://github.com/koshikai/edge-removal-transfer-overview/blob/317c2a1157c7597757416aad156222c914aad93c/scripts/export_rag_corpus.py)と [MathKB の MCP 仕様](https://github.com/koshikai/mathkb/blob/14fae84755586d78fa39a39e42394de26aa67ed0/docs/mcp.md)を参照してください。
