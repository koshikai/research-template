# 固定インターフェース仕様（vNext MVP）

本仕様は [ADR-0001](../decisions/0001-vnext-architecture.md) に基づくモジュール構成、公開 API、データ契約の一覧を定める。

## 1. パッケージとディレクトリ一覧

```text
src/ai_research_template/
  __init__.py          # 公開シンボルの再エクスポート
  utils.py             # 既存互換 API + run 不変性保護（v1/v2 連携）
  run_integrity.py     # run 状態機械、ロック、成果物ハッシュ、verify/load/resume
  contracts.py         # 文書・主張メタデータ契約、証拠区分マップ、軽量検証器
  profiles.py          # 合成可能プロファイル生成器（Python/Rust/docs/FFI/Lean）
  integrations.py      # オフライン MathKB JSONL 出力、モック MCP、Hub マニフェスト
  agent_ops.py         # タスク契約・owner 権利検証・自動再開停止判定
scripts/
  rename_project.py    # 既存リネーム CLI（互換維持）
  verify_run.py        # 読み取り専用 run 検証 CLI
  run_cpu_example.py   # 最小 CPU 実験サンプル CLI（検証可能な計算例）
  scaffold_project.py  # プロファイル合成スキャフォールド CLI
  validate_docs.py     # 文書・主張契約 + 簡易日本語表現チェック CLI
  export_offline.py    # オフライン MathKB JSONL / Hub マニフェスト生成 CLI
docs/
  common-rules.md      # オフライン参照用の共通研究ルール（版・ハッシュ対象）
  roadmap.md           # 実装ロードマップと MVP 境界
  acceptance-checklist.md # 受入条件と判定条件一覧
  decisions/           # ADR 一覧
  specs/               # インターフェース・エージェント・移行計画仕様
  templates/           # 研究ライン・研究計画・判断の Markdown ひな形
  examples/            # 検証用小規模フィクスチャと Hub データデモ契約
```

## 2. P0: Run 不変性インターフェース（`utils.py` / `run_integrity.py`）

### 既存互換 API（呼び出し形式を維持）

- `current_timestamp() -> str`
- `update_latest_symlink(latest_link: Path, target_dir: Path) -> None`
- `prepare_output_dir(experiment_name: str, output_root: Path | str = Path("outputs"), timestamp: str | None = None) -> Path`
- `setup_logger(output_dir: Path, name: str = "experiment") -> logging.Logger`
- `run_provenance(config_path: str | None = None, *, repository: Path | str | None = None, source_sha: str | None = None, ...) -> dict[str, Any]`
  - 実行コードのリポジトリ解決は `repository` 明示指定を最優先とし、未指定時は `Path.cwd()` から親方向へ `.git` を探索する（`__file__.parents[2]` によるライブラリ側 SHA の誤取得を廃止）。`source_sha`（出典 SHA）と `git_commit` / `code.executing_commit`（実行コード SHA）を別管理する。
- `complete_run(output_dir: Path, provenance: dict[str, Any]) -> None`
- `save_results(results: dict[str, Any], output_dir: Path) -> None`
- `save_params(params: dict[str, Any], output_dir: Path) -> None`

### 追加・強化契約

- `RunImmutabilityError(PermissionError)` / `RunPathError(ValueError)` / `RunVerificationError(ValueError)`
- 完了済み run への書き込み拒否対象: `save_params`, `save_results`, `save_artifact`, `setup_logger`, 保持済み `setup_logger` ハンドラの `emit()`, `complete_run`, `fail_run`（なお `mark_run_state` は未実装（仕様のみ）であり、`src/`・`scripts/`・`tests/` には存在しない）
- `RunGuardedFileHandler`: `setup_logger` が接続する専用ハンドラ。各 `emit()` ごとに run ロックを取得して完了/失敗状態を再確認し、確定済みならファイルへ書かず `RunImmutabilityError` を送出する。`complete_run` / `fail_run` 時はロック下で対象 run の管理ハンドラを flush・close・封印する。
- `save_artifact(output_dir: Path, relative_path: str | Path, data: bytes | str) -> Path`
  - `artifacts/` 配下へのアトミック書き込み。symlink・絶対パス・`..` 脱出を拒否。
- `fail_run(output_dir: Path, provenance: dict[str, Any], reason: str, *, error_type: str | None = None) -> Path`
  - `state.json` を `failed` で確定。`latest` は更新しない。完了済み run には拒否。
- `verify_run(output_dir: Path) -> RunVerificationReport`
  - 読み取り専用。v1 / v2 マニフェスト、状態ファイル、symlink 排除、宣言成果物の存在・サイズ・SHA-256 を検証（`manifest.json` 自身は自己ハッシュしない）。
- `load_run(output_dir: Path) -> dict[str, Any]`
  - v1 成果物を破壊せず読み込む。v1 は `schema_version: 1`、`compatibility_mode: "v1_readonly"` として返し、v2 証拠に昇格させない。
- `resume_or_branch_run(source_run_dir: Path, *, allow_resume_incomplete: bool = False, output_root: Path | str | None = None, experiment_name: str | None = None) -> ResumeDecision`
  - `completed` / `failed` の既存 run は決して変更せず、`parent_run_id` を持つ新しい run ディレクトリを作成する。
  - `incomplete` のみ `allow_resume_incomplete=True` かつ安全検証通過時に再開を許可する。

### Run Manifest v2 フィールド（v1 との上位互換）

- `schema_version`: `2`（`complete_run` に v1 明示または最小 dict が渡された場合でも安全に v2 情報を付与、ただし既存テストが期待する `run_id`, `params`, `metrics`, `finished_utc` および呼び出し元の任意キーはそのまま保持する）
- `run_state`: `"completed"`
- `run_id`: `output_dir.name`
- `started_utc`, `finished_utc`
- `provenance_fields`:
  - `config`: `{status: "present"|"missing"|"unknown", path, sha256}`
  - `seeds`: `{status: "present"|"missing"|"unknown", values}`
  - `code`: `{status: "present"|"missing"|"unknown", git_commit, git_dirty}`
  - `lock`: `{status: "present"|"missing"|"unknown", path, sha256}`
  - `inputs`: `list[{name, path, sha256, status}]`
  - `backend`: `{status: "present"|"missing"|"unknown", name, details}`
  - `runtime`: `{python, platform, argv, cwd}`
  - `aggregation_parents`: `list[str]`（親 run ID または空リスト）
- `artifacts`: `list[{path, size_bytes, sha256, role}]`（`params.json`, `metrics.json`, `artifacts/**`、任意 `logs/**`。`manifest.json` は除外）
- `immutability_scope`: `"api_enforced_not_os_root"`

## 3. P0: 文書・主張契約インターフェース（`contracts.py`）

- 6 つの直交列挙:
  - `DocumentState`: `draft`, `review`, `approved`, `superseded`, `archived`
  - `DecisionState`: `proposed`, `accepted`, `rejected`, `superseded`, `not_applicable`
  - `RunState`: `incomplete`, `failed`, `completed`, `not_applicable`
  - `EvidenceClass`: `lean_checked`, `paper_proof`, `finite_exhaustive`, `empirical`, `hypothesis`
  - `ResearchLayer`: `exploration`, `confirmation`（探索/確認の実行・研究層）
  - `RecordCategory`: `research`, `template`, `operations`, `generated`, `raw`, `secret`（コーパス収容区分。`layer` と分離）
- 旧区分マップ（昇格禁止・降格のみ可）:
  - `lean_checked` -> `exact`
  - `paper_proof` -> `exact`（ただし未形式化であることを属性保持）
  - `finite_exhaustive` -> `exact`（有限範囲限定であることを属性保持）
  - `empirical` -> `empirical`
  - `hypothesis` -> `exploratory`
- 検証規則:
  - 混合 `evidence_class` を持つ主張一覧に対し、文書レベルの一括 `exact` 宣言（`blanket_legacy_evidence == "exact"`）を拒否する。
  - `source_sha`（出典スナップショット SHA）と `executing_commit`（実行コード SHA）を別フィールドで検証し、本文への自己 SHA 埋め込みを拒否する。
  - 主張は `local_id`（`^[a-zA-Z0-9_-]{1,80}$`）、`evidence_class`、`legacy_evidence`、`sources`（非空リスト）を必須とする。

## 4. P1: 合成可能プロファイル（`profiles.py`）

- 対応プロファイル名: `python-uv`, `rust-cargo`, `docs-only`, `python-rust-ffi`, `lean4-lake`
- 合成規則:
  - `docs-only` とコード系プロファイル（`python-uv`, `rust-cargo`, `python-rust-ffi`）の同時指定は競合エラーとして拒否する。
  - `python-rust-ffi` は `python-uv` + `rust-cargo` を内包する明示的任意 FFI プロファイルとする。
  - 生成先は未存在ディレクトリのみ許可（既存ファイル・既存ディレクトリ上書き禁止、パス脱出拒否、空ディレクトリ作成禁止）。
  - 一時ステージングディレクトリで構築してから最終先へ移動し、途中失敗時に既存先や半端な成果物を残さない。
  - 各生成物には `docs/common-rules-ref.json`（共通ルール版・SHA-256・可搬コマンド）を含める。

## 5. P1: オフライン連携（`integrations.py`）

- MathKB 互換 JSONL 出力:
  - `export_mathkb_jsonl(allowlist, output_path, *, repo_roots)`（旧 `unknown` 互換の確認チャネル）、`export_confirmation_mathkb_jsonl(...)`（厳格な確認チャネル）、`export_exploration_mathkb_jsonl(...)`（独立した探索チャネル）
  - 出力行の形式: `{"doc_key": "<repo>:<path>", "repo", "path", "commit_sha", "blob_sha256", "title", "kind", "run_mode", "corpus_tier", "body"}`（`src/ai_research_template/integrations.py:372-385`）。`run_mode` は `"confirmation"` / `"exploration"` / `"unknown"`（`"sandbox"` は除外）、`corpus_tier` は `"confirmation"` / `"exploration"` / `"legacy_compat"` を出力する。
  - `allowlist` の各要素は `repo`, `commit_sha`（40 桁小文字 16 進必須）, `path`, `approved`（`true` 必須）, `record_category`（既定 `"research"`、`"research"` のみ許可。`"operations"` / `"template"` は `export_operations_catalog` へ分離）を指定する。必要に応じて `run_mode`、`expected_blob_sha256`（または `blob_sha256`）、厳格チャネル用の `verification_receipt` を指定する。
  - 禁止パス・パターン（`docs/templates/`, `docs/examples/`, `outputs/`, `raw/`, `logs/`, `sandbox/`, `.venv/`, `dist/`, `build/`, `.env`, 秘密パターン, 生成 HTML）と `commit_sha` / `blob_sha256` 不一致を拒否する。
- 読み取り専用モック MCP:
  - `OfflineMockMcp`: `search_documents(query, *, kind=None)`, `get_document(doc_key)`, `list_proof_statements(doc_key)`, `get_proof_dependencies(doc_key, local_id)`（`src/ai_research_template/integrations.py:727-729`）
  - `validate_proof_review(body, review)` で外部の知識ベースの証明グラフ仕様（1 始まり・両端を含む行範囲、`bodyHash = sha256(utf8(body))`）に従い、`re.split(r"\r?\n", body)` に対する `quote in "\n".join(lines[start - 1 : end])` を検証する。また重複する局所識別子（local ID）の禁止、`proves` 参照の実在、`use.evidence` が所属 `proof.evidence` 行範囲内であることを検証する。具体的な対応関係は非公開側に置く。
- Research Hub マニフェスト:
  - `validate_hub_manifest(manifest, *, mode="research")`（実装済み、`src/ai_research_template/integrations.py:934-936`）。なお `build_hub_manifest` は未実装（仕様のみ）であり、`src/`・`scripts/`・`tests/` には存在しない。
  - 正本（`md`, `csv`, `json`, `tex`, `lean`）と派生（`html`）を明示分離し、選定済み集計のみを受理する。

## 6. P1: エージェント運用契約（`agent_ops.py`）

- `validate_task_contract(contract)`: 必須項目（`question`, `scope`, `base_sha`, `owner`, `worktree`, `budget_minutes`, `stop_conditions`, `acceptance_criteria`, `scientific_decision_owner`）および `max_writers_per_worktree == 1` の検証（`src/ai_research_template/agent_ops.py:109-112,137-138`）。
- `verify_owner_lock(owner_path, *, expected_owner, expected_branch, now_utc=None)`：`active=true`・owner 完全一致・branch 一致・`expires_utc` 未期限切れを検証し、失効・取消時は書き込み・自動再開を停止させる。
