# エージェント運用と T3 Code 観測範囲仕様

本仕様は、研究テンプレート上で自律エージェントが安全に協調するための境界と契約を定める。

## 1. 共通ルールとオフライン参照

- 共通研究ルールの正本は [docs/common-rules.md](../common-rules.md) とする。
- スキャフォールド生成時は `docs/common-rules-ref.json` に版（`rules_version`）と実ファイル SHA-256 を埋め込み、ネットワーク非依存で同じルールを参照する。

## 2. タスク契約（`agent_ops.validate_task_contract`）

すべての実装タスクは、作業開始前に次の項目を明示する。

| 項目 | 内容 |
| --- | --- |
| `question` | 解決したい問い |
| `scope` | 変更を許可する対象範囲（worktree・ブランチ・禁止操作） |
| `base_sha` | 固定 40 桁の基点コミット SHA |
| `owner` | 唯一の実装 writer ID |
| `worktree` | 隔離された作業ディレクトリ |
| `budget_minutes` | 1 ターンの時間上限（正の整数） |
| `stop_conditions` | 停止・チェックポイントすべき条件一覧 |
| `acceptance_criteria` | 完了の判定条件一覧 |
| `scientific_decision_owner` | 必ず `"researcher"`（科学的判断は研究者が所有する） |
| `max_writers_per_worktree` | 必ず `1`（1 worktree 1 writer） |

## 3. 単一 writer・owner 検証・引き継ぎ

1. **1 writer / 1 worktree**: 同一 worktree に複数の実装 writer を置かない。独立レビュー担当は読み取り専用 worktree または別チェックアウトで固定 SHA を検査する。
2. **owner 検証（`agent_ops.verify_owner_lock`）**: 開始前・初回書き込み前・各コミット前に `owner.json` の `active == true`、`owner` 完全一致、`branch` 一致、`expires_utc` 未期限切れを確認する。
3. **取消・失効時の停止**: `active` が `false` に変更された場合や期限切れの場合、自動再開時を含めて書き込みを禁止し、読み取り専用で停止する。
4. **チェックポイントと引き継ぎ**: マイルストーン単位でコミットし（`amend`/`reset`/`rebase`/`push` 禁止）、途中停止時は進捗記録と最新 SHA またはハッシュ付き差分を残す。

## 4. T3 Code 観測済み機能の範囲

本テンプレートが前提とする T3 Code 連携は、実際に観測された次のツール群の範囲に限定する。

- プロジェクト参照: `t3_project_list`, `t3_project_read`
- スレッド制御: `t3_thread_launch`, `t3_thread_read`, `t3_thread_send`, `t3_thread_wait`, `t3_thread_configure`
- worktree 状態確認: `t3_worktree_status`, `t3_worktree_list`
- モデル指定: 既存の `provider` / `instanceId` / `model` 識別子の参照のみ

### 禁止事項

- 新規常駐デーモン・独自オーケストレータ・認証設定変更・サーバ再起動を導入しない。
- 自動テスト（`pytest`）の中で外部モデル API や実 T3 スレッド呼び出しを一切行わない。
