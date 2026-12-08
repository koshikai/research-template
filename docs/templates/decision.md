---
decision_state: proposed
date: YYYY-MM-DD
line: docs/lines/<line-id>.md
supersedes: []
superseded_by:
---
# 判断の題名

先頭の `---` の間は、MathKB などの検索基盤が読む欄です。値は次から選び、本文と食い違わないようにします。

- `decision_state`: `proposed`（提案中）/ `accepted`（採用）/ `rejected`（却下）/ `superseded`（置換済み）
- `supersedes`: この判断が置き換える判断。`["docs/decisions/0003-x.md"]` のように並べる。一部の節だけを置き換えるときは `"docs/decisions/0003-x.md#3. 評価の手順"` のように節の見出しを `#` の後に書く。別のリポジトリの判断は `"<repo>/docs/decisions/0003-x.md"`
- `superseded_by`: この判断を置き換えた判断。`decision_state` を `superseded` にするときは必ず書く。置き換えた側の `supersedes` にもこの判断を書く

## 背景と選択肢

解決したい問題と検討した選択肢を書く。

## 判断と理由

採用した方針、対象範囲、理由を書く。根拠の run ID やコミット固定リンクを添える。

## 次の作業と見直し条件

次に行う作業と、見直し・再開の条件を書く。
