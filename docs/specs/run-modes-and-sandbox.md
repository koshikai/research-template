# 実行モード・承認境界・隔離 Sandbox 仕様（vNext Stage 2）

本仕様は [ADR-0001](../decisions/0001-vnext-architecture.md) および [固定インターフェース仕様](interfaces-v2.md) を拡張し、`run_mode` の分離、Exploration / Confirmation / Promotion の運用境界、MathKB / Research Hub の共通受入判定、オフライン静的 Web ビュー、およびカーネル隔離型 Sandbox の契約を定める。

## 1. 軸の直交分離

`run_mode` は次の既存軸と完全に独立した別軸として扱う。

| 軸 | 値 | 責務 |
| --- | --- | --- |
| `run_mode` | `sandbox` / `exploration` / `confirmation` / `unknown` | 実行手続きと隔離・事前凍結の区分 |
| `run_state` | `incomplete` / `failed` / `completed` / `not_applicable` | 実行ライフサイクル状態 |
| `layer` | `exploration` / `confirmation` | 研究文書の知識層 |
| `evidence_class` | `lean_checked` / `paper_proof` / `finite_exhaustive` / `empirical` / `hypothesis` | 個別主張の証拠区分 |
| 技術プロファイル | `python-uv` / `rust-cargo` / `docs-only` / `python-rust-ffi` / `lean4-lake` | プロジェクト構成 |

### 後方互換と非自動昇格原則

- v1 および `run_mode` 未記入の旧 v2 成果物は `run_mode = "unknown"` として読み取る。
- `layer`（例: `confirmation`）から `run_mode` を推測・自動付与しない。
- 旧記録の自動再ラベル付け、証拠区分の自動昇格、既存ファイルの書き換えを行わない。
- 不正な `run_mode` 値や偽装マーカーを含むマニフェスト・メタデータは検証・受入段階で拒否する。

## 2. Exploration / Confirmation / Promotion 契約

### 2.1 Exploration（`run_mode = "exploration"`）

- 軽量な研究探索記録として、問い（`question`）、試行条件（`conditions`）、比較対象（`comparator`）、シード（`seeds`）、入力ソース（`input_source`）、および失敗を含む結果・指標（`outcome`, `metrics`, `failure_reason`）を不変 run ディレクトリに記録する。
- 失敗・未決定の結果も消去せず保存し、完了済み run 不変性に従う。

### 2.2 Confirmation（`run_mode = "confirmation"`）

- 既存の厳格な来歴（`run_provenance`）、v2 マニフェスト・SHA-256 検証（`verify_run`）を用いる。
- 実行前に次を事前凍結（pre-freeze）する:
  1. `question`（問い）
  2. `population`（対象集合・領域）
  3. `comparison`（比較対照・条件）
  4. `metrics`（単位 `unit`・分母 `denominator` を伴う指標一覧）
  5. `decision_rule`（事前登録の判定規則）
  6. `code_ref`（固定 40 桁 `executing_commit`、かつ `git_dirty == false`）
  7. `input_refs`（固定パスと 64 桁 SHA-256 の一覧）
  8. `authorization`（`run_mode` とは独立した明示承認: `authorized_by`, `authorized_utc`, `policy_id`）
- `run_mode == "confirmation"` から承認を推測しない。
- 権威ある実験ポリシーが `frozen` または `denied` の場合は常に拒否する。
- 信頼された外部ポリシー権威アダプタが未接続のオフライン環境では、呼び出し側が構築した `ExperimentPolicy`（既定 `authoritative=False`）や `ConfirmationAuthorization`（既定 `approved=False`）を信頼された権威とはみなさず、実行は明示ラベル付き合成フィクスチャ専用（`allow_fixture_only=True`, `is_synthetic_fixture=True`, `execution_scope="synthetic_fixture_only"`）に限定する。
- 同一プロセス内の `verify_run` は整合性チェック（`in_process_integrity_check_only_not_independent_review`）であり、独立レビュー/独立検証レシートとは区別する。

### 2.3 Promotion（昇格計画生成）

- `promote_run_to_plan` は、不変な元 run ディレクトリまたは軽量 Sandbox 記録 JSON を一切変更せず（バイト同一を維持）、元 `run_id`・利用可能な固定参照（`executing_commit`, `source_sha`, `manifest_sha256` または `record_sha256`, 成果物ハッシュ）・元 `run_mode` を参照する**新規の計画ドラフト**（Markdown + JSON）を原子的・排他的（一時ファイル + `os.link`）に作成する。
- Sandbox 記録からの昇格は `Sandbox -> Exploration` ドラフトのみ許可し、コマンド文字列・生出力・内部メタデータは一切転載しない。
- Promotion はコード実行・公開・自動承認・証拠昇格を一切行わない。

## 3. オフライン MathKB / Research Hub 共通受入判定と静的 Web ビュー

### 3.1 共通受入判定（`check_corpus_admission`）

MathKB JSONL 出力、読み取り専用モック MCP、Research Hub マニフェスト/ビュー（`entry`, `recent_changes`, `proof_states`, `sources`, `selected_aggregates`, `experiments` の入れ子構造を含む再帰検査）、および静的 Web ビュー生成は、新規候補の本文読み取り・要約・出力・検索索引投入の**前**に共通受入判定を実行する。

- `run_mode == "sandbox"` はいかなる場合も拒否する（`approved=true` や `record_category="research"` の偽装・入れ子タグを含む）。
- 厳格な新規 Confirmation チャネル（`export_confirmation_mathkb_jsonl` / `target_corpus="confirmation_strict"`）は `run_mode == "confirmation"`、明示承認、固定 40 桁 `commit_sha`、必須 64 桁 `blob_sha256`、および独立プロセスの検証レシート（`verification_receipt`）をすべて必須とする。
- 旧記録（`run_mode` 欠落）は `run_mode = "unknown"` として明確に区別された互換経路（`corpus_tier="legacy_compat"`）にのみ保持し、`confirmation` へ再分類したり `layer` から `run_mode` を推測したりしない。
- 承認済み `exploration` 記録は、固定 40 桁 `commit_sha` + 検証済み `blob_sha256` + 明示承認を満たす場合に限り、`confirmation` とは**明示的に分離された**成果物・索引・ビューへ収容する。
- 本番 MathKB / Hub への接続・変更は行わない。

### 3.2 オフライン静的 Web ビュー（`static_view.py`）

- 完全にオフラインで表示可能な読み取り専用 HTML を生成する（外部ネットワーク参照なし、認証なし実行エンドポイントなし、`<script>` 不使用の厳格 CSP `default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; script-src 'none'`）。
- すべての表示テキストを HTML エスケープし、`confirmation` と承認済み `exploration` を分離表示する。
- Sandbox・生ログ・生出力・フィクスチャ・未承認項目は受入判定で除外し描画しない。

## 4. カーネル隔離型 Sandbox 契約（`sandbox.py`）

### 4.1 設計原則

- 計画・レビュー・テスト・Lean 不要で、任意の 1 ローカル CLI コマンド（`argv`）を隔離実行できる。
- dirty worktree でも実行可能だが、リポジトリ全体・`$HOME`・`.git/config` 等を自動マウントしない。明示指定された非秘密の通常ファイル（非シンボリックリンク・非ディレクトリ・非ソケット・非デバイス）のみを読み取り専用マウント（`/inputs/<name>`）する。
- 最小 allowlist OS ランタイム（`/usr/bin`, `/usr/lib`, 任意 `/usr/lib64` およびシンボリックリンク。`/usr/local`, `/etc`, `/home`, `/run`, `/mnt`, `/var` は除外）と `bwrap --remount-ro /` によりルートを読み取り専用化する。無制限 tmpfs を作る `bwrap --dev /dev` は使用せず、読み取り専用 `/` 上の `/dev` に検証済みの最小文字デバイスノード（`/dev/null`, `/dev/zero`, `/dev/urandom`）と stdio シンボリックリンクのみを配置し、書き込み可能な通常ファイル領域は単一のカーネル強制 tmpfs（`TemporaryFileSystem=/dev/shm:size=...,nr_inodes=...` を `/work`, `/tmp`, `/dev/shm` の 3 箇所へ同一マウントとしてバインド、ホスト `/tmp` 入力と競合しない）のみに限定する。
- `systemd-run --user --expand-environment=no` と `bwrap --clearenv` により、引数内 `$VAR` 展開・環境変数・資格情報・ホストソケット・FD の継承を遮断する。
- 既定で外向き通信を遮断し（`bwrap --unshare-net` により独立 loopback のみ・経路ゼロ）、`RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK`、`SystemCallFilter=~io_uring_setup io_uring_enter io_uring_register`、`LockPersonality=yes`、`RestrictRealtime=yes`、`SystemCallArchitectures=native` により不要なアドレスファミリ（`AF_VSOCK` 等）および `io_uring` 等の不要経路を削減する（ただしカーネル全 syscall に対する VM 級の完全隔離までは主張しない）。
- 信頼済み事前プローブ（`probe_sandbox_backend(..., verify_live=True)`）は、実起動した transient unit 上でカーネル cgroup v2 実ファイル（`cpu.max`, `memory.max`, `memory.swap.max`, `pids.max`）、systemd ユニット属性（`RuntimeMaxUSec`, `KillMode`, `OOMPolicy`）、`/work`・`/tmp`・`/dev/shm` の単一上限付き tmpfs、`/`・`/dev`・`/proc` への 1 バイト書き込み拒否、`/proc/self/mountinfo` の `rw` マウント許可一覧、経路ゼロ、`AF_VSOCK` 拒否、および終了確認を実測検証する。
- さらに各実行のペイロード起動前に、同一 transient unit 内の信頼済みラッパで当該 run の `cpu.max` / `memory.max` / `memory.swap.max` / `pids.max` と `/dev/shm` tmpfs オプションを検証し、`bwrap` 内でも `/proc/self/mountinfo` の `/` 読み取り専用および許可済み `rw` マウント集合（`/work`, `/tmp`, `/dev/shm`, `/proc`, `/dev/null`, `/dev/zero`, `/dev/urandom`）と tmpfs 上限を再確認する。その後 `set -eu` 下で run 固有ノンス付きの正の開始マーカーを専用 FD 3 へ書き込み（書き込み失敗時はペイロードを起動せず異常終了）、`exec 3>&-` で FD 3 を閉じてから `exec` する。systemd 失敗・cgroup 不一致・マウント不一致・bwrap 失敗は固定理由コードで `command_executed=false`（`status="refused"`）、開始有無が不確定な場合は `status="unknown"` とする（`command_executed=true` は `exec` 到達を意味し、実行成功 `ok=true` とは区別する）。なお `RuntimeMaxUSec` と `AF_VSOCK` / `io_uring` フィルタは事前プローブで検証する構成であり、毎実行の独立再確認までは行っていないため、厳格な任意コマンド本番合格は独立レビュー待ち・保留として扱う。
- ホスト側 supervisor は stdout/stderr を上限 64 KiB で並行ドレイン・破棄し、大量出力による無制限バッファ増大を防ぐ。
- 全 CLI 実行は永続するユーザー専用の総量制御台帳（`$XDG_STATE_HOME/ai-research-template/sandbox/admission` または `~/.local/state/ai-research-template/sandbox/admission`、非シンボリックリンク・同一 UID・`0700`、ファイルサイズ上限 64 KiB・最大 64 件）を共有し、起動前に `unit_name`・`boot_id`・`launch_state="reserved_pre_launch"` を記録する。初回初期化は `.ledger-initialized` で区別し、初期化後の `active_runs.json` 欠落・破損 JSON・非有限値（`NaN`/`Inf`）・ロック異常はすべて fail-closed で拒否する（欠落を空台帳とみなさない）。
- 台帳解放は起動前中止（`abort_pre_launch`）と終了証拠検証付き解放（`release_after_verified_stop` + `StopEvidence`）に責務分離し、壊れた/欠けた証拠は拒否する。起動後の中断・監督異常（`supervisor_error`）・停止未確認（`unconfirmed_stop`）・再起動時は `acquire()` で自動回収せず枠を保持する。
- 残留枠の回収は利用者向け明示 CLI `scripts/sandbox_run.py reclaim [--admission-dir ...] [--sandbox-id ...] [--dry-run] [--stop-first]` のみで行う。同一 `boot_id` で起動進捗が未確認（`reserved_pre_launch`）の場合や、`LoadState=not-found` / 空 `ControlGroup` のみの単発不在では回収しない（別 `boot_id` かつ `systemctl` 非活性確認、または同一ブートで `launch_state="launched"` かつ `LoadState="loaded"` の停止状態・cgroup 消滅/空確認が得られた場合にのみ回収する）。ユーザー単位 CLI 範囲の制御であり、共有デーモン/システム全体マネージャは変更しない。
- オーバーヘッド計測は `run_sandbox` の外側の実壁時計（記録書き込み完了を含む完全コスト）で測定し、cold（個別値）と warm（中央値・p95）を分離報告する。

### 4.2 資源上限と同時実行総量制御

ホスト実測前提（論理 12 CPU、RAM 24034 MiB、cgroup v2 / systemd 259 / bubblewrap 0.11.1）に基づく保守的プロファイルと上限:

| プロファイル | CPU 上限 | RAM 上限（Swap=0） | PID 上限 | 経過時間上限 | Scratch バイト上限 | Scratch inode 上限 |
| --- | --- | --- | --- | --- | --- | --- |
| `quick`（既定） | 2 CPU（`200%`） | 2048 MiB | 64 | 300 秒（5 分） | 256 MiB | 4096 |
| `standard` | 4 CPU（`400%`） | 8192 MiB | 128 | 1800 秒（30 分） | 1024 MiB | 16384 |
| 単一実行上限 | 4 CPU | 8192 MiB | 256 | 1800 秒 | 1024 MiB | 32768 |

- 同時実行総量制御（永続 `flock` 台帳 + 自動回収禁止 + 明示 `reclaim`）: 最大同時実行 4、合計 CPU 6.0、合計 RAM 10240 MiB、合計 Scratch 2048 MiB。超過・破損/欠落台帳・非有限値・ロック異常時はペイロード起動前に拒否する。
- 全上限は exec 前の新規 transient cgroup v2（`CPUQuota`, `MemoryMax`, `MemorySwapMax=0`, `TasksMax`, `RuntimeMaxSec`, `TemporaryFileSystem=/dev/shm:size=...,nr_inodes=...`, `KillMode=control-group`, `OOMPolicy=kill`, `SendSIGKILL=yes`）で子孫プロセス全体へカーネル強制し、実行前ラッパで当該 unit の cgroup 実ファイルと `/dev/shm` tmpfs 設定、および `bwrap` 内の最終マウント構成を照合する。
- 隔離バックエンドまたはいずれかの境界・上限が利用不可の場合は**起動前に安全拒否（fail-closed）**し、素の `subprocess` へフォールバックしない。
- タイムアウトまたは親リーダー終了時に cgroup 全体（全子孫プロセス）を停止・回収し、停止証拠（`StopEvidence`）が確認できた場合にのみ総量台帳の枠を解放する（未確認・監督異常時は枠を保持して再利用を防ぐ）。

### 4.3 独立ベストエフォート記録と deny-by-default 秘匿

- `scripts/sandbox_run.py run` は `--no-record` 未指定時、永続ユーザー専用ディレクトリ（`$XDG_STATE_HOME/ai-research-template/sandbox/records` または `~/.local/state/ai-research-template/sandbox/records`, 非シンボリックリンク・`0700`）または `--record-dir` へベストエフォート最小メタデータを記録する（`--no-record` で記録無効化との比較対照を保持する）。
- 既定・明示を問わず全記録出力先で 1 ファイル上限 16 KiB・出力先あたり最大 256 ファイルの上限を強制し、上限到達時や既存ファイル衝突時は既存ファイルを削除・上書きせず警告のみでスキップする。
- 記録項目: `sandbox_id`, `run_mode="sandbox"`, `unit_name`, `started_utc`, `finished_utc`, `elapsed_ms`, 秘匿済みコマンド表現（`executable_basename` と `argc` のみ。生の引数文字列・cmdline・標準出力/エラー本文はメタデータへ永続化せず、拒否理由も固定理由コードのみとする）, 任意 Git 状態（上限時間付き、不能時は `unknown`/`missing`）, `status`, `cleanup_status`, `cleanup_error`, `returncode`, `timed_out`, 制限値, 境界内 `results_path`。
- 記録・保存失敗は警告として分離し、実行成功を失敗と誤認せず、セキュリティ境界も迂回しない。一方で unit 停止未確認（`cleanup_status != "confirmed_inactive"`）や `unknown` 状態は成功（`ok=true`）とみなさない。

### 4.4 記録 ON/OFF オーバーヘッド計測

- 同一の起動経路・隔離設定・ペイロードで `record_enabled=True` と `record_enabled=False` を比較し、cold（初回）と warm（反復サンプル）を分離してサンプル数・中央値・p95 を算出し、事前宣言目標（中央値差 50 ms 以内）と照合する。隔離バックエンド不在時は偽の成功を出さず拒否を報告する。
