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

### 4.1 コマンド実行前の隔離確認

Sandbox は、本人と管理下のエージェントが Linux 上でローカルコマンドを試すための機能である。計画やレビューを用意せずに `run` を呼び出せる。動作には cgroup v2、ユーザー用 systemd、bubblewrap、`/usr/bin/python3` が必要になる。

`systemd-run --user --expand-environment=no` で実行ごとに一時ユニットを作る。ユニット内で `RuntimeMaxUSec`、`KillMode`、`OOMPolicy`、`MemoryMax`、`MemorySwapMax`、`TasksMax`、`CPUQuotaPerSecUSec` の実効値を照合する。続けて、同じユニットの `cpu.max`、`memory.max`、`memory.swap.max`、`pids.max` と、`/dev/shm` の容量・inode 上限を読む。

bubblewrap 内ではコマンドの実行直前に次を確認する。

- `/work`、`/tmp`、`/dev/shm` が同じ tmpfs を参照し、デバイス番号、inode 番号、容量と inode の上限が一致する。ルートは読み取り専用で、書き込み可能なマウントはその tmpfs の別名、`/proc`、`/dev/null`、`/dev/zero`、`/dev/urandom` に限る。
- ネットワークインターフェースは loopback のみで、外向きの経路がない。IPv6 の loopback 宛て経路と拒否経路は許容する。`AF_VSOCK` と `AF_PACKET` のソケット生成は拒否され、`NoNewPrivs=1` と seccomp のフィルターモードを確認する。
- ファイル記述子は標準入出力（0、1、2）と開始マーカー用の 3 だけに限る。開始マーカーを書けた場合に限り、3 を閉じてからコマンドを実行する。

bubblewrap の起動時に渡す環境変数は固定の `PATH` だけとする。コマンドの実行前に、名前空間内の各プロセスの環境変数名を許可一覧と照合する。bubblewrap が作業ディレクトリから設定する `PWD=/work` も許可する。コマンドに渡す環境変数は `PATH`、`HOME`、`TMPDIR`、`LANG`、`LC_ALL` の固定値に限る。ホストのホームディレクトリ、リポジトリ、ソケットは自動でマウントしない。追加入力は利用者が指定した通常ファイルを `/inputs/<name>` へ読み取り専用でマウントする。入力の内容に秘密が含まれるかどうかは利用者が確認する。

設定値が一致しないか、照合に必要な情報を読めない場合はコマンドを実行せず、固定理由コードを返す。監督プロセスが開始の有無を確定できない場合は `status="unknown"` を返す。`command_executed=true` は開始マーカーを通過したことを示す。成功には、終了コード 0 と停止確認も必要になる。

`probe` は組み込みの合成コマンドだけを使い、同じ起動前検証と停止確認を試す。このプローブ用ユニットは同時実行の台帳に含まれない。個別に CPU 0.5 コア、RAM 128 MiB、16 タスク、作業領域 2 MiB・64 inode、実行時間 5 秒の上限を設ける。台帳に含めるかは今後の検討事項とする。`run` は起動した各ユニットで上記の検証を行う。標準出力と標準エラーはそれぞれ最大 64 KiB を保持し、超えた分は読み捨てる。Git の取得と systemd マネージャーへの事前問い合わせは、各コマンドで標準出力と標準エラーを合わせて最大 16 KiB とし、時間も制限する。Git の HEAD と作業ツリー状態の取得には合わせて 2 秒の制限時間を設定する。

### 4.2 資源上限と実行枠の回収

| プロファイル | CPU 上限 | RAM 上限（Swap=0） | PID 上限 | 経過時間上限 | Scratch バイト上限 | Scratch inode 上限 |
| --- | --- | --- | --- | --- | --- | --- |
| `quick`（既定） | 2 CPU（`200%`） | 2048 MiB | 64 | 300 秒（5 分） | 256 MiB | 4096 |
| `standard` | 4 CPU（`400%`） | 8192 MiB | 128 | 1800 秒（30 分） | 1024 MiB | 16384 |
| 単一実行上限 | 4 CPU | 8192 MiB | 256 | 1800 秒 | 1024 MiB | 32768 |

CPU の指定は 1 パーセントポイント単位、時間の指定はマイクロ秒単位で切り捨てて systemd に渡す。同時実行の上限は 4 件で、割り当ての合計は CPU 6 コア、RAM 10240 MiB、作業領域 2048 MiB までとする。枠は `$XDG_STATE_HOME/ai-research-template/sandbox/admission` または `~/.local/state/ai-research-template/sandbox/admission` の台帳で管理する。台帳を初期化した後にファイルの欠落や破損を検出した場合は、新しい起動を拒否する。

監督プロセスは送信前にユニット名を台帳に置き、送信直前に `submitting`、ユニットと cgroup の対応を確認できた時点で `acknowledged` を記録する。通常終了と時間切れは区別して返す。起動後に停止を確認できない枠は台帳に残す。

残った枠は `scripts/sandbox_run.py reclaim` で確認する。`--dry-run` は回収候補を表示し、`--stop-first` は対象ユニットの停止も試す。個別の枠を指定するには `--sandbox-id`、台帳を指定するには `--admission-dir` を使う。

| 観測した状態 | 回収時の扱い |
| --- | --- |
| 同じブートで送信前に異常終了 | `reserved_pre_launch` の枠を保持する |
| 送信開始後、応答確認前に異常終了 | `submitting` のままユニットと cgroup の対応を確認できない枠は、次のブートまで保持する。`reclaim --dry-run` で枠の状態と保持理由を確認できる |
| 応答確認後に異常終了 | 対応するユニットの停止と、cgroup の消滅または空を確認してから回収する |
| マネージャーに接続できない、または cgroup が読めない | 枠を保持し、それぞれの理由を表示する |
| 以前のブートに属する枠 | マネージャーがユニットの非活性を確認できた場合に回収する |

### 4.3 記録と出力量の上限

`run` は既定で `$XDG_STATE_HOME/ai-research-template/sandbox/records` または `~/.local/state/ai-research-template/sandbox/records` に JSON を保存する。`--record-dir` で保存先を指定し、`--no-record` で保存を省ける。保存先は同じ UID が所有する権限 `0700` のディレクトリとする。

書き込み側は同じ保存先のロックを共有する。上限は 1 件 16 KiB、ディレクトリ全体で 256 ファイルかつ 4 MiB とする。既存の通常ファイルも総量に含め、上限まで数えた時点で走査を打ち切る。保存には Linux の `O_TMPFILE` を使う。上限に達しても記録のローテーションは行わず、その実行は新規保存を省いて警告を返す。名前の衝突や保存先がこの方式に対応していない場合も、既存ファイルに手を加えず警告を返す。

拒否時に保存するのは識別子、時刻、経過時間、拒否状態、固定理由コードである。それ以外の記録では、コマンドの情報として実行ファイルのベース名と引数の個数を保存する。Git 状態は `--repo-dir` を指定した場合に取得する。実行結果とは別に、記録の成否を返す。

### 4.4 記録あり・なしの所要時間

`benchmark` は同じ Python プロセスから同じ隔離設定とコマンドを使い、記録ありと記録なしを繰り返し実行する。計測にはユニットの起動、停止確認、記録の書き込みが含まれる。バックエンドを確認した後の先行試行は `cold` の個別値、続く試行は `warm` の中央値と p95 として出力する。比較に必要な実行が拒否された場合は拒否理由を返し、所要時間の差は未計測とする。
