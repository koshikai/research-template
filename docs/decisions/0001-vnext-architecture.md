# ADR-0001: research-template vNext 本体設計と版付き契約

| 項目 | 記入内容 |
| --- | --- |
| 日付 | 2026-12-04 |
| ライン | research-template vNext |
| 状態 | 採用（MVP 実装前確定） |
| 基点コミット | `1e59eed68ff4932ad03b12ef6230a36837c94bef` |
| 元テンプレート参照 | `research-line-template@6979d9802a512925706cc6c1eb37e8f184457bcf` |

## 背景と選択肢

従来の `research-template`（v1）は最小の Python/uv 構造と `complete_run` による排他的な `manifest.json` 公開を提供しているが、非公開の実研究リポジトリ群（実験記録型・探索/確認分離型・図表検証型・計算基盤型・横断索引型）および外部の知識ベースの運用で顕在化した次の課題を十分に防げない。

1. **完了後上書きの抜け道**: `complete_run` は `manifest.json` を排他作成するが、`save_params` / `save_results` / `setup_logger` は完了済みディレクトリへの書き込みを拒否しない。未完了・失敗状態の明示、成果物ハッシュ検証、並行書き込み調停、symlink・パス脱出拒否も未実装である。
2. **文書・主張・証拠区分の混同**: 文書状態・ADR 判断・run 状態・証拠クラス・知識層の軸が分離されておらず、出典コミット SHA と実行コミット SHA の区別や、混合主張に対する一括 `exact` 付与の抑止が仕組み化されていない。
3. **複数言語・成果物形態への合成性不足**: Pure Python/uv 以外の Pure Rust/Cargo、docs-only、Python+Rust（任意 FFI）、将来の Lean4/Lake を不要な依存なしで組み合わせる手順がない。
4. **オフライン連携とエージェント運用の境界不足**: MathKB 向け JSONL や Research Hub マニフェストの出力時にテンプレート・生ログ・秘密情報が混入する危険があり、単一 writer とオーナー権限・タスク契約のルールも分散している。

検討した選択肢は次の 2 つである。

- **選択肢 A（不採用）: 外部フレームワーク依存の統合 CLI へ全面刷新**
  - Pydantic / JSONSchema / Typer / Rust 必須ツール等を本体依存に加える案。
  - 却下理由: テンプレート本体の `dependencies = []` 原則を壊し、docs-only や軽量 Python 研究への導入障壁を上げる。既存 3 テストや旧呼び出しとの互換維持コストも高い。
- **選択肢 B（採用）: 依存ゼロ本体 + 版付き契約 + 合成可能プロファイル + オフライン連携アダプタ**
  - Python 3.13 標準ライブラリのみで本体を実装し、既存公開 API と v1 成果物を非破壊で維持する。
  - 新機能は版付きスキーマ（run manifest v2、document/claim v1、offline export/hub v1）と軽量バリデータ、プロファイル生成器、読み取り専用検証器として提供する。

## 判断と理由

### 1. 本体の依存ゼロ維持と後方互換

- `pyproject.toml` の `dependencies = []` を維持し、新規の外部実行依存を追加しない（`dev` の `pytest`, `ruff`, `ty` のみ）。
- `src/ai_research_template/utils.py` の既存公開関数（`current_timestamp`, `update_latest_symlink`, `prepare_output_dir`, `setup_logger`, `run_provenance`, `complete_run`, `save_results`, `save_params`）の呼び出し形式を維持する。
- v1 マニフェストの読み取り時は破壊的移行を行わず、`schema_version == 1` のまま読み込み、v2 相当の強い証拠へ自動昇格させない。

### 2. P0: run 不変性と状態機械

- 状態は `incomplete` / `failed` / `completed` を明示する。`latest` シンボリックリンクは `completed` になった run だけを指す。
- 完了済み run（`manifest.json` 存在）に対し、`save_params`, `save_results`, `save_artifact`, `setup_logger`, `complete_run`, `fail_run` など全サポート書き込み経路が例外を送出して拒否する。
- **保持済み logger handler 経路の封鎖**: `setup_logger` は run ディレクトリロックと完了状態を毎回の `emit()` 時に再検証する専用ハンドラ（`RunGuardedFileHandler`）を返し、同一プロセス内の管理ハンドラを追跡する。`complete_run` はロック取得後に管理ハンドラを flush・閉鎖・封印してから成果物ハッシュを計算して `manifest.json` を公開する。完了後に保持済み logger / handler へ `emit()` しても追記できず `RunImmutabilityError` で拒否される。
- **`run_provenance` のコード出自探索**: インストール済みパッケージ経由で `__file__.parents[2]` を参照するとライブラリ側 SHA を誤記録するため、明示的な `repository` 引数を最優先し、未指定時は呼び出し時の `cwd` から上位へ `.git` を探索する。`git` 管理外なら `code` を `missing` / `unknown` として明示し、`source_sha`（参照出典スナップショット）と `executing_commit`（実行コード SHA）を別フィールドに分離する。
- ディレクトリレベルのアドバイザリロック（`fcntl.flock`）と一時ファイル＋`os.replace` / `os.link` により、並行ライターと完了処理の競合で完了済み成果物が壊れないようにする。
- シンボリックリンク経由の出力先・成果物パスおよびディレクトリ脱出（`..` 等）を拒否する。
- v2 マニフェストは宣言された成果物（`params.json`, `metrics.json`, `artifacts/**`, 任意ログ）の相対パス・バイト数・SHA-256 を記録し、`manifest.json` 自身はハッシュ対象に含めない。
- `config`, `seeds`, `code`（`git_commit`, `git_dirty`）, `lock`, `inputs`, `backend`, `runtime`, `aggregation_parents` の各来歴フィールドは、`missing`（未指定/ファイルなし）と `unknown`（取得不能/分類不能）を明示的に区別して記録する。
- 再開（resume）は安全な未完了 run に限り明示許可するか、あるいは完了済み・失敗済み run を変更せず `parent_run_id` で連結した新しい run を作成する。
- **限界の明示**: 本機能が保証するのは「API 経由の改変防止と事後ハッシュ検証による検知」であり、OS 権限や root によるディスク上の直接改変まで防ぐものではない。

### 3. P0: 文書・主張契約

- 日本語 Markdown を正本とする。標準節は「要約・問い・結果・意味・限界・再現方法・出典」を基本とする。
- メタデータ契約では次の 5 軸を分離する:
  1. `document_state`: `draft` / `review` / `approved` / `superseded` / `archived`
  2. `decision_state`: `proposed` / `accepted` / `rejected` / `superseded` / `not_applicable`
  3. `run_state`: `incomplete` / `failed` / `completed` / `not_applicable`
  4. `evidence_class`: `lean_checked` / `paper_proof` / `finite_exhaustive` / `empirical` / `hypothesis`
  5. `layer`: `theory` / `specification` / `experiment` / `synthesis` / `operations`
- 旧区分（`exact` / `empirical` / `exploratory`）との対応を明示マップで定義し、lint や変換処理で証拠区分を上位へ昇格させることを禁止する。
- 複数の証拠区分が混在する文書・主張集合には一括の `exact` ラベル付与を禁止し、主張ローカル ID（`local_id`）ごとに `evidence_class` と出典（`sources`）を保持させる。
- 文書出典の `source_sha`（収穫・参照元の固定 Git SHA）と、計算を実行した `executing_commit` は別フィールドとし、文書ファイル自身に自己 SHA を書き込まない（エクスポート時に外部から付与する）。

### 4. P1: 合成可能プロファイルとスキャフォールド

- 次のプロファイルを合成可能にする:
  - `python-uv`（旧テンプレート本体互換、依存ゼロ）
  - `rust-cargo`（依存ゼロの最小 Rust クレート＋`Cargo.lock` 実測＋参照一致テスト）
  - `docs-only`（Markdown 契約・テンプレート・共通ルール参照のみ。Python/Rust/Lean を要求しない）
  - `python-rust-ffi`（`python-uv` + `rust-cargo` + 明示的な任意 FFI 設定。`maturin` 不在時は実ビルド済みと主張せず `pending` を記録）
  - `lean4-lake`（将来の Lean4/Lake/mathlib 向け未検証ソーステンプレート。ツールチェーン未導入、`sorry`/axiom/import の信頼境界を明示し、検証済みと主張しない）
- 生成先は新規ディレクトリのみ許可し、既存ディレクトリ上書き・パス脱出・プロファイル競合を拒否する。失敗時は既存ディレクトリを汚さない。空ディレクトリを出力しない。
- オフライン共通ルール（`docs/common-rules.md`）の版と SHA-256 を記録し、可搬なコマンドを出力する。
- 実測済みツールのみロックファイルを生成・検証し、偽の lock や偽の計測値を書かない。

### 5. P1: オフライン連携（MathKB / Research Hub）

- **MathKB 互換 JSONL 出力**:
  - `doc_key`（`<repo>:<path>`）、`repo`、`path`、`commit_sha`、`blob_sha256`、`title`（H1 見出し由来、任意の frontmatter 抽出に依存しない）、`kind`（パス由来）、`body` を出力する。
  - 明示的な固定 40 桁 SHA の allowlist に一致し、`approved` と判定された研究記録のみを出力する。不一致の `source_sha` や `blob_sha256` は拒否する。
  - `templates/`, `examples/`, `outputs/`, `raw/`, `logs/`, 秘密情報パターン、生成物カテゴリを除外し、運用テンプレートカタログと研究コーパスを分離する。
  - 本アダプタはオフライン処理のみであり、本番 MathKB DB・インデックス・実 MCP への接続・書き込みを行わない。
- **読み取り専用モック MCP 契約**:
  - 外部の知識ベースの証明グラフ仕様（`docKey`, `bodyHash`, `localId`, `evidence={start,end,quote}`, `statementId`, `proofDependency`、1 始まり・両端を含む行範囲、`bodyHash = sha256(utf8(body))`）に整合する読み取り専用の検索・取得・依存参照モックを提供する。`start`/`end` 行範囲と `quote`、`bodyHash` の厳密一致を検証し、`evidence_class` を証明グラフ仕様に混入させない。
- **Research Hub マニフェスト**:
  - Markdown / CSV / JSON / TeX / Lean を正本、HTML を派生成果物と位置づけ、選定済み集計表と図の来歴マニフェスト（`source`, `sha`, `blob_sha256`, `kind`）を扱う契約と小規模フィクスチャ・データデモを提供する（本番 UI・デプロイは対象外）。

### 6. P1: エージェント運用と P2: 移行計画

- 簡潔な `AGENTS.md`、オフライン固定参照の共通ルール、タスク契約スキーマ（問い・範囲・基点・owner・予算・停止条件・受入条件）、1 writer / 1 worktree、チェックポイント引き継ぎ、独立レビュー、科学的判断の研究者帰属を明文化する。
- T3 運用文書は実際に観測した機能（project / thread の launch・read・send・wait と provider ID）のみを記し、新規常駐や認証変更を導入しない。テストでモデル API を呼ばない。失効・取消済み owner での自動再開は必ず停止する。
- 既存 5 研究リポジトリについては読み取り専用のギャップ分析と段階移行計画・バージョン/タグ戦略案を作成し、既存ファイル移動や過去引用の書き換えは行わない。

## 次の作業と見直し条件

1. 本 ADR・固定インターフェース・ロードマップ・受入条件を先行コミットする。
2. P0 → P1 → P2 → README/CI の順で縦断 MVP を実装し、ローカル CPU で全テストを検証する。
3. スコープ変更や環境制約が生じた場合は、本 ADR の「追記」節またはチェックポイント文書に根拠と理由を残す。
4. 見直し条件: `maturin` や `lean`/`lake` が整備された環境で FFI / Lean 実検証を追加する段階、または既存リポジトリへ正式採用・タグ付けを行う段階で改訂する。

## 2026-12-04 設計レビュー反映追記

独立設計レビューおよび原文再確認（外部の知識ベースの証明グラフ仕様および非公開の探索/確認分離型リポジトリの運用文書。具体的な対応関係は非公開側に置く）を受け、次を明確化する。

1. **同一 run ロック統一**: `save_params`, `save_results`, `save_artifact`, `setup_logger`, 保持済み `RunGuardedFileHandler.emit`, `complete_run`, `fail_run` の全書き込み・完了経路を同一 run ロック下で直列化する。
2. **`latest` 更新境界の厳守**: `prepare_output_dir` が記録した `output_root`（または明示指定 `output_root`）の外側へ `latest` シンボリックリンクを作成・更新しない。
3. **MathKB `proofGraph` span 実仕様の厳守**: `body.split(/\r?\n/)` による 1 始まり両端含む行番号 `start`..`end` に対し、`lines[start-1:end].join("\n")` が `quote` を含むこと、および `bodyHash == sha256(utf8(body))` を検証する。文字オフセット仕様は新設せず、CRLF・日本語フィクスチャで実仕様を検証する。
4. **`layer` と `record_category` の分離**: 既存研究の探索/確認軸である `layer`（`exploration` / `confirmation`）と、コーパス収容区分である `record_category`（`research` / `template` / `operations` / `generated` / `raw` / `secret`）は独立した別軸として扱い、混在させない。
5. **P0 最優先と未実装の明示**: P0（run 不変性・文書主張契約）を最優先で堅牢化し、未導入ツール依存の任意機能（`maturin` FFI ビルド、`lean`/`lake` 形式検証、本番 Hub UI、実 DB 接続）は未実装・`pending` と明示する。

## 2026-12-04 独立コード監査反映追記

別 Neon 読み取り専用コード監査（`@ab1ef6b`）および親の内容監査（`@d638c7d`）を受け、次を実装契約へ固定した。

1. **単一コミット点と障害回復**: `manifest.json` の排他 `os.link` を完了の単一コミット点とする。公開直後の障害で `state.json` が `incomplete` のまま残った場合は stale 警告付きで読み取り復旧を許可し、`failed` との矛盾のみ拒否する。
2. **公開成功後のハンドラ封印**: `complete_run` は事前検証と `flush_run_handlers` の後に `manifest.json` を排他公開し、公開成功後のみ管理ハンドラを封印する（事前検証失敗で未完了 run のログを永久停止させない）。
3. **直接呼び出し・symlink 抜け道封鎖**: `initialize_run_state` の既存 state 上書き禁止、`RunGuardedFileHandler.__init__` でのロック・境界・状態検証、`setup_logger` の共通ガード統一。
4. **v2 パス境界と文書契約**: `manifest.params` / `metrics` の境界検証・宣言必須化、`blanket_legacy_evidence` の全証拠レベル昇格禁止、`SELF_SHA_PATTERN` の説明文誤爆防止、Hub `research` / `fixture_demo` モード分離と研究モードからの `examples`/`templates`/`raw`/`logs`/`html` 排除。

## 訂正（2026-12-05）

このリポジトリは公開（public）であるため、本文の 13 行・83 行・102 行にあった非公開リポジトリ名、40 桁コミット識別子（SHA）、内部パスを一般的な表現へ置き換えた。公開境界を守るための訂正であり、設計の判断自体は変えていない。具体的な対応関係は非公開側に置く。

また、108 行の `maturin` FFI ビルドを `pending` とした記述は MVP 設計時点の記録として残す。その後の v0.1.0 試用候補では、テンプレート単体の合成した 1〜12 ノードの全 8,190 状態（8,190 / 8,190 状態）で FFI 遷移の一致を確認済みである（`docs/releases/v0.1.0.md:27,33`）。実研究リポジトリへの適用と他環境での動作は未検証であり、wheel のハッシュはビルドごとに変わるためビット単位の再現性は主張しない。
