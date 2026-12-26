# 研究プロジェクトテンプレート（vNext）

Python 3.13 + `uv` を本体とし、外部実行依存ゼロ（`dependencies = []`）を保ったまま、run 不変性・文書と主張の版付き契約・合成可能プロファイル・オフライン連携を提供する研究テンプレートです。元の `research-line-template`（`6979d9802a512925706cc6c1eb37e8f184457bcf`）の公開呼び出し形式と v1 成果物との後方互換を維持しています。

## Quickstart

テンプレートリポジトリからクローンした直後に次を実行します（Python 3.13 と `uv` が必要です）。

```bash
uv sync --locked
uv run --locked ruff format --check src scripts tests
uv run --locked ruff check src scripts tests
uv run --locked ty check
uv run --locked pytest
```

新規プロジェクト名へ切り替える場合は既存のリネームスクリプトを使います。

```bash
uv run --no-project python scripts/rename_project.py my_research
```

## 実行例

### 1. 最小 CPU 実験サンプルと読み取り専用 run 検証

```bash
uv run --locked python scripts/run_cpu_example.py --output-root outputs --n-nodes 3
uv run --locked python scripts/verify_run.py outputs/cpu_boolean_example/latest
```

### 2. 文書・主張契約と日本語表現チェック

```bash
uv run --locked python scripts/validate_docs.py \
  --contract docs/examples/contracts/valid_same_commit.json \
  --markdown docs/examples/contracts/sample_study.md \
  --prose-dir docs
```

### 3. 合成可能プロファイルによる新規プロジェクト生成

```bash
# Pure Python/uv（実測 .python-version + 実 uv.lock 生成 + 独立 uv sync --locked 検証）
uv run --locked python scripts/scaffold_project.py /tmp/demo_py demo_py --profile python-uv

# Pure Rust/Cargo（実 Cargo.lock 生成 + cargo test --locked + 参照同値比較）
uv run --locked python scripts/scaffold_project.py /tmp/demo_rs demo_rs --profile rust-cargo

# docs-only（Python/Rust/Lean を要求しない）
uv run --locked python scripts/scaffold_project.py /tmp/demo_docs demo_docs --profile docs-only

# Python + Rust 任意 FFI + 未検証 Lean4 テンプレート
uv run --locked python scripts/scaffold_project.py /tmp/demo_combo demo_combo \
  --profile python-rust-ffi --profile lean4-lake
```

### 4. オフライン連携（Hub マニフェスト検証 / MathKB 互換 JSONL / 静的 Web ビュー）

```bash
uv run --locked python scripts/export_offline.py validate-hub \
  --manifest docs/examples/hub/manifest.json
```

### 5. Sandbox でローカルコマンドを試す

Linux のユーザー用 systemd、cgroup v2、bubblewrap が必要です。計画やレビューの作成は不要です。Sandbox はユニットごとに資源上限と隔離を照合し、確認できない場合はコマンドの実行を拒否します。[Sandbox の仕様](docs/specs/run-modes-and-sandbox.md#4-カーネル隔離型-sandbox-契約sandboxpy)

```bash
# 組み込みの合成コマンドで隔離を確認
uv run --locked python scripts/sandbox_run.py probe

# 記録を残さずに 1 コマンド実行
uv run --locked python scripts/sandbox_run.py run --no-record -- /usr/bin/echo '$HOME'

# 停止を確認できる枠を表示
uv run --locked python scripts/sandbox_run.py reclaim --dry-run

# 同じ監督プロセスで記録あり・なしを各 20 回反復測定
records=$(mktemp -d)
uv run --locked python scripts/sandbox_run.py benchmark \
  --record-dir "$records" --warm-samples 20 -- /usr/bin/true
```

### 6. 不変 run / Sandbox 記録からの昇格計画ドラフト生成

```bash
uv run --locked python scripts/promote_run.py \
  --source-run <immutable-run-dir-or-sandbox-json> \
  --dest-dir docs/plans \
  --plan-id draft_001 \
  --question "確認したい問い" \
  --population "対象集合" \
  --comparison "比較対象" \
  --decision-rule "判定規則" \
  --metrics-json '[{"name":"metric","unit":"ms","denominator":"10 runs"}]'
```

## 研究ラインと実験

[ラインカード](docs/templates/research-line.md)を `docs/lines/<line-id>.md` にコピーして運用します。複数のリポジトリにまたがるラインでは、カードの正本を一つに決め、各 README からリンクします。

置き場所によって、MathKB で検索するときの文書種別（`kind`）が決まります。

| 記録 | 置き場 | MathKB の種別 |
| --- | --- | --- |
| ラインカード | `docs/lines/` | `doc` |
| 研究計画と結果 | [ひな形](docs/templates/study.md)を `docs/studies/` にコピー | `study` |
| 計画・実験報告を分ける場合 | 計画は `docs/plans/`、実験報告は `docs/experiments/` | `plan` / `experiment` |
| 方針と判断理由 | [ひな形](docs/templates/decision.md)を `docs/decisions/` にコピー | `adr` |

実験設定は `configs/`、実装は [src/](src/)、実行 CLI は [scripts/](scripts/) に置きます。

### 状態と置き換えの書き方

判断の記録とラインカードは、先頭の `---` の間に状態を書きます。テンプレートの文書検証ではこの欄を読みます。

| 記録 | 欄 |
| --- | --- |
| 判断（`docs/decisions/`） | `decision_state`（`proposed` / `accepted` / `rejected` / `superseded`）、`date`、`line`、`supersedes`（置き換える判断。一部の節だけなら `<path>#<見出し>`）、`superseded_by` |
| ラインカード（`docs/lines/`） | `line_state`（`active` / `closed`）、`updated`、`closed_by`。終了したラインは再開せず、新しいラインカードを作って元の終了判断を参照する。置き場所は既存分野のリポジトリを原則とし、収まらないときだけ新設する |

判断を置き換えるときは、新しい判断の `supersedes` に旧文書のパス（例 `["docs/decisions/0001-example.md"]`）、旧文書の `superseded_by` に新文書のパスを書き、同じコミットに入れます。旧文書全体が置き換わったときは、旧文書の `decision_state` を `superseded` にします。一部の節を置き換えるときは、両方のパスの末尾に `#旧文書の対象節名` を添え、変更の範囲を本文に書きます。

MathKB の自動抽出には、同じリポジトリ内にあり、どちらも索引に収録される文書のパスを使います。別リポジトリの判断を置き換える場合は、本文にコミットを固定したリンクを置き、検索結果への反映は同期の担当者に伝えます。

新しい研究リポジトリで、下記のテンプレート由来の設計文書を取り除いたら、冒頭の項目と同じリポジトリ内の参照先を次のコマンドで確認できます。

```bash
uv run --locked python scripts/validate_docs.py --records .
```

### 新しい研究リポジトリを作るとき

GitHub の Use this template で作ると、このテンプレート自身の設計文書（`docs/decisions/0001-vnext-architecture.md`、`docs/specs/`、`docs/releases/`、`docs/roadmap.md`、`docs/acceptance-checklist.md`、`docs/examples/`）も複製されます。研究の記録と混ざって検索基盤に取り込まれるので、最初のコミットで消します。`docs/templates/` と `docs/common-rules.md` は残します。

### 実験

1. 実行前に、問い、比較対象、指標、単位・分母、判定条件を研究計画に書きます。
2. [run 記録用の関数](src/ai_research_template/utils.py)を使い、`prepare_output_dir` → `setup_logger` / `run_provenance` → `save_params` / `save_results` / `save_artifact` → `complete_run`（異常時は `fail_run`）の順で記録します。
3. 完了済み run への後続書き込み（保持済み logger handler からの `emit()` を含む）は同一 run ロック下で拒否されます。再試行は別 run ID または `resume_or_branch_run` で派生させます。
4. `outputs/` は Git 追跡対象外です。`latest` は明示作成された `output_root` の内側にある完了済み run のみを指します。
5. 本体の不変性は API 経由の改変防止と事後 SHA-256 検証（`api_enforced_not_os_root`）を保証するものであり、OS/root によるディスク上の直接改変まで防ぐものではありません。

## MathKB で検索する

新しいリポジトリを索引に載せるときは、同期の担当者に対象ブランチと収録する文書のパスを伝えます。同期側でリポジトリとパスを登録してから、対象ブランチに入ったコミットの文書が夜間同期で反映されます。現行の書き出しは、前後の空白を除いて 200 文字未満の Markdown を除外します。登録時に `docs/templates/` は収録範囲から外します。

検索結果に表示するライン状態（`active` / `closed`）は、同期側でリポジトリごとに設定します。ラインカードを更新するときに検索結果の表示も変える場合は、同期の担当者に伝えます。

実験報告には run ID、実行コードのコミット、指標の単位と分母、成果物の保存先を記します。MathKB で run を検索するには、同期側で run を収穫対象に加え、overview の `kb/runs.jsonl` に反映する必要があります。

同期後は `research_search` に `repo` と `kind` を指定して検索し、`research_get` に `docKey`（`<repo>:<path>`）と `commitSha` を渡して、登録した版の本文を確認します。run を検索するときは `kind=run` を明示します。本文の引用には `<repo>/<path>@<sha>:L<開始行>-L<終了行>` を使い、`research_verify_citations` で照合できます。

同期の仕様は [overview の書き出しスクリプト](https://github.com/koshikai/edge-removal-transfer-overview/blob/317c2a1157c7597757416aad156222c914aad93c/scripts/export_rag_corpus.py)と [MathKB の MCP 仕様](https://github.com/koshikai/mathkb/blob/14fae84755586d78fa39a39e42394de26aa67ed0/docs/mcp.md)を参照してください。

## スキーマと契約一覧

| 契約 | 版 | 実装 | 主な責務 |
| --- | --- | --- | --- |
| Run Manifest | v1（読み取り互換）/ v2 | [run_integrity.py](src/ai_research_template/run_integrity.py) | 完了後不変性、成果物 SHA-256（非自己ハッシュ）、`missing`/`unknown` 分離、`source_sha` と `executing_commit` 分離 |
| 文書・主張契約 | v1 | [contracts.py](src/ai_research_template/contracts.py) | 6 軸分離（`document_state`, `decision_state`, `run_state`, `evidence_class`, `layer`, `record_category`）、証拠昇格禁止、混合主張の一括 `exact` 禁止 |
| プロファイル合成 | v1 | [profiles.py](src/ai_research_template/profiles.py) | 原子的ステージング、競合/上書き/脱出拒否、共通ルール SHA-256 埋め込み、実測 lock のみ生成 |
| オフライン連携 | v1 | [integrations.py](src/ai_research_template/integrations.py) | 共通受入判定（Sandbox 永久除外・Exploration 分離・厳格 Confirmation 独立検証レシート・旧 `unknown` 互換）、`proofGraph` 検証、Hub 再帰検査 |
| 静的 Web ビュー | v1 | [static_view.py](src/ai_research_template/static_view.py) | オフライン読み取り専用・厳格 CSP・HTML エスケープ済み Confirmation / Exploration 分離ビュー |
| 実行モード・昇格 | v1 | [modes.py](src/ai_research_template/modes.py) | `run_mode` 分離、Exploration 軽量記録、Confirmation 事前凍結（権威アダプタ不在時は synthetic fixture-only）、原子的排他 Promotion |
| 隔離 Sandbox | v1 | [sandbox.py](src/ai_research_template/sandbox.py) | `systemd-run --user` cgroup v2 + `bwrap` 隔離、deny-by-default 秘匿記録、総量制御、fail-closed 拒否、エンドツーエンド計測 |
| エージェント運用 | v1 | [agent_ops.py](src/ai_research_template/agent_ops.py) | タスク契約検証、失効/取消済み `owner.json` での自動再開停止 |

## ディレクトリ一覧

```text
.github/workflows/
  ci.yml                      # 最小デフォルト CI（Python 3.13 + uv locked）
  ci-optional-profiles.yml    # 明示的 opt-in の Rust / FFI / Lean プロファイル CI
docs/
  common-rules.md             # オフライン固定参照の共通研究ルール（版・SHA-256 対象）
  roadmap.md                  # 実装ロードマップと MVP 境界
  acceptance-checklist.md     # 受入条件と判定条件一覧
  decisions/
    0001-vnext-architecture.md # 設計 ADR
  specs/
    interfaces-v2.md          # 固定インターフェース仕様
    agent-operations.md       # エージェント運用と T3 Code 観測範囲仕様
    migration-plan.md         # 既存 5 リポジトリ ギャップ分析と段階移行計画
  templates/                  # ラインカード・研究記録・判断のひな形
  examples/                   # 契約フィクスチャと Hub データデモ
scripts/
  rename_project.py           # プロジェクト名変更 CLI（既存互換）
  run_cpu_example.py          # 最小 CPU 計算サンプル CLI
  verify_run.py               # 読み取り専用 run 検証 CLI
  validate_docs.py            # 文書契約 + 簡易日本語表現チェック CLI
  scaffold_project.py         # プロファイル合成スキャフォールド CLI
  export_offline.py           # オフライン MathKB / Hub CLI
src/ai_research_template/     # 依存ゼロ本体モジュール群
tests/                        # 既存 3 テスト + P0/P1 回帰・並行・参照同値テスト
```

## 拡張ポイント

- 計算バックエンド追加: テンプレート本体は `dependencies = []` を維持し、研究リポジトリ側で任意依存（例: 独自の Rust 拡張パッケージ）を追加します。実行時は `ProvenanceOptions(backend=..., external_dependencies=...)` に `build_info()` と wheel ハッシュを記録します。
- **新規プロファイル追加**: [profiles.py](src/ai_research_template/profiles.py) の `VALID_PROFILES` とステージング出力関数を追加し、空ディレクトリ禁止・原子的移動・実測 lock 原則に従います。
- 未検証・`pending` 機能の扱い: 外部関数連携（FFI）は、テンプレート単体の合成した 1〜12 ノードの全 8,190 状態（8,190 / 8,190 状態）で確認済みです（`docs/releases/v0.1.0.md:27,33`）。既存の研究リポジトリへの適用は未実施で、他のプラットフォームも未検証です。wheel のハッシュはビルドごとに変わり、ビット単位の再現性は主張しません。`lean`/`lake`/`elan` による `lake build` 検証は `pending` のまま残します。本番 MathKB や Research Hub への接続は別段の承認のもとで拡張します。

## 設計文書・計画・チェックポイント

- 設計 ADR: [docs/decisions/0001-vnext-architecture.md](docs/decisions/0001-vnext-architecture.md)
- 固定インターフェース仕様: [docs/specs/interfaces-v2.md](docs/specs/interfaces-v2.md)
- ロードマップ: [docs/roadmap.md](docs/roadmap.md)
- 受入条件と判定条件一覧: [docs/acceptance-checklist.md](docs/acceptance-checklist.md)
- 実行モード・承認境界・隔離 Sandbox 仕様: [docs/specs/run-modes-and-sandbox.md](docs/specs/run-modes-and-sandbox.md)
- エージェント運用仕様: [docs/specs/agent-operations.md](docs/specs/agent-operations.md)
- 既存 5 リポジトリ移行計画: [docs/specs/migration-plan.md](docs/specs/migration-plan.md)
- 共通研究ルール: [docs/common-rules.md](docs/common-rules.md)
- v0.1.0 仕様・文書の訂正一覧: [docs/releases/v0.1.0-corrections.md](docs/releases/v0.1.0-corrections.md)
- 作業チェックポイント（ブランチ内マイルストーン）: `1e59eed`（基点） → `a754a86`（M1 設計先行） → `ab1ef6b`（M2 P0 実装） → `d638c7d`（M3 P1 実装＋v2 構造検証） → 本コミット（M4 P2・README・CI 仕上げ）

## ライセンス

MIT License。全文は [LICENSE](LICENSE) にあります。
