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
- 権威ある実験ポリシーが `frozen` または `denied` の場合は常に拒否する。権威ポリシーが欠落している場合は拒否するか、明示的合成フィクスチャ専用モード（`fixture_only`）以外での実行を許さない。

### 2.3 Promotion（昇格計画生成）

- `promote_run_to_plan` は、不変な元 run ディレクトリを一切変更せず（バイト同一を維持）、元 `run_id`・利用可能な固定参照（`executing_commit`, `source_sha`, `manifest_sha256`, 成果物ハッシュ）・元 `run_mode` を参照する**新規の計画ドラフト**（Markdown + JSON）を作成する。
- Promotion はコード実行・公開・自動承認・証拠昇格を一切行わない。

## 3. オフライン MathKB / Research Hub 共通受入判定と静的 Web ビュー

### 3.1 共通受入判定（`check_corpus_admission`）

MathKB JSONL 出力、読み取り専用モック MCP、Research Hub マニフェスト/ビュー、および静的 Web ビュー生成は、新規候補の本文読み取り・要約・出力・検索索引投入の**前**に共通受入判定を実行する。

- `run_mode == "sandbox"` はいかなる場合も拒否する（`approved=true` や `record_category="research"` の偽装を含む）。
- 未承認（`approved != true`）、未検証または偽装されたメタデータ（不正 `run_mode`、不正 SHA、禁止パス `outputs/`・`raw/`・`logs/`・`sandbox/`・`docs/templates/`・`docs/examples/`、秘密パターン）を拒否する。
- 承認済み `exploration` 記録は、固定 40 桁 `commit_sha` + 検証済み `blob_sha256` + 明示承認を満たす場合に限り、`confirmation` とは**明示的に分離された**成果物・索引・ビューへ収容する。
- `run_mode` 欠落の旧記録は `"unknown"` として扱い、`layer` から `run_mode` を推測しない。
- 本番 MathKB / Hub への接続・変更は行わない。

### 3.2 オフライン静的 Web ビュー（`static_view.py`）

- 完全にオフラインで表示可能な読み取り専用 HTML を生成する（外部ネットワーク参照なし、認証なし実行エンドポイントなし、`<script>` 不使用の厳格 CSP `default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; script-src 'none'`）。
- すべての表示テキストを HTML エスケープし、`confirmation` と承認済み `exploration` を分離表示する。
- Sandbox・生ログ・生出力・フィクスチャ・未承認項目は受入判定で除外し描画しない。

## 4. カーネル隔離型 Sandbox 契約（`sandbox.py`）

### 4.1 設計原則

- 計画・レビュー・テスト・Lean 不要で、任意の 1 ローカル CLI コマンド（`argv`）を隔離実行できる。
- dirty worktree でも実行可能だが、リポジトリ全体・`$HOME`・`.git/config` 等を自動マウントしない。必要な非秘密入力のみを明示的に読み取り専用マウント（`/inputs/<name>`）する。
- 既存の全データを保護し、新規の専用書き込み領域（カーネル強制 `tmpfs`）のみを提供する。未管理の永続出力をホストへ残さない。
- 環境変数・資格情報・ホストソケット・ファイルディスクリプタを継承しない（`bwrap --clearenv` + 最小環境 + `systemd-run --user` 経由起動 + `stdin=DEVNULL`）。
- 既定で外向き通信を遮断する（`bwrap --unshare-net` により独立 loopback のみ）。ホスト user bus（`/run/user/...`）および Windows interop（`/mnt/*`, `/run/WSL`）をマウントしない。
- `systemd-run --user` の `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK` により `AF_VSOCK`・`AF_PACKET` 等の不要なアドレスファミリをカーネル seccomp で遮断する。
- `bwrap --unshare-user --unshare-pid --unshare-net --unshare-ipc --unshare-uts --unshare-cgroup --disable-userns --die-with-parent --new-session` により、ペイロードによる制限変更やネスト userns 作成を防ぐ。

### 4.2 資源上限と同時実行総量制御

ホスト実測前提（論理 12 コア、RAM 24034 MiB、cgroup v2 / systemd 259 / bubblewrap 0.11.1）に基づく保守的プロファイルと上限:

| プロファイル | CPU 上限 | RAM 上限（Swap=0） | PID 上限 | 経過時間上限 | Scratch バイト上限 | Scratch inode 上限 |
| --- | --- | --- | --- | --- | --- | --- |
| `quick`（既定） | 2 コア（`200%`） | 2048 MiB | 64 | 300 秒（5 分） | 256 MiB | 4096 |
| `standard` | 4 コア（`400%`） | 8192 MiB | 128 | 1800 秒（30 分） | 1024 MiB | 16384 |
| 単一実行上限 | 4 コア | 8192 MiB | 256 | 1800 秒 | 1024 MiB | 32768 |

- 同時実行総量制御（`flock` 台帳 + 生存 PID 検証）: 最大同時実行 4、合計 CPU 6.0 コア、合計 RAM 10240 MiB、合計 Scratch 2048 MiB。超過時はペイロード起動前に拒否する。
- 全上限は exec 前の新規 transient cgroup v2（`CPUQuota`, `MemoryMax`, `MemorySwapMax=0`, `TasksMax`, `RuntimeMaxSec`, `TemporaryFileSystem=/tmp:size=...,nr_inodes=...`, `KillMode=control-group`, `OOMPolicy=kill`, `SendSIGKILL=yes`）で子孫プロセス全体へカーネル強制する。
- 隔離バックエンドまたはいずれかの境界・上限が利用不可の場合は**起動前に安全拒否（fail-closed）**し、素の `subprocess` へフォールバックしない。
- タイムアウトまたは親リーダー終了時に cgroup 全体（全子孫プロセス）を停止・回収する。

### 4.3 独立ベストエフォート記録と deny-by-default 秘匿

- 記録項目: `sandbox_id`, `run_mode="sandbox"`, `started_utc`, `finished_utc`, `elapsed_ms`, 秘匿済みコマンド表現（`executable_basename` と `argc` のみ。生の引数文字列・cmdline・標準出力/エラー本文はメタデータへ永続化しない）, 任意 Git 状態（上限時間付き、不能時は `unknown`/`missing`）, `status`, `returncode`, `timed_out`, 制限値, 境界内 `results_path`。
- 記録・保存失敗は警告として分離し、実行成功を失敗と誤認せず、セキュリティ境界も迂回しない。`unknown` 状態は成功とみなさない。

### 4.4 記録 ON/OFF オーバーヘッド計測

- 同一の起動経路・隔離設定・ペイロードで `record_enabled=True` と `record_enabled=False` を比較し、cold（初回）と warm（反復サンプル）を分離してサンプル数・中央値・p95 を算出し、事前宣言目標（中央値差 50 ms 以内）と照合する。隔離バックエンド不在時は偽の成功を出さず拒否を報告する。
