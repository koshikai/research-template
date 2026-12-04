# 有限状態空間の周期遷移確認（サンプル記録）

## 要約

3 ノードのシフト反転写像について全 8 状態を網羅計算し、不動点が 0 個であることを確認した。

## 問い

`n = 3` のシフト反転写像 `next_0 = 1 - x_2, next_1 = x_0, next_2 = x_1` に不動点は存在するか。

## 結果

| 指標 | 値 | 単位・分母 | 証拠区分 |
| --- | --- | --- | --- |
| 不動点数 | 0 | 状態数 / 全 8 状態 | `finite_exhaustive`（旧区分: `exact`） |
| 1 ステップ平均ハミング距離 | 1.5 | bit / 全 8 状態 | `finite_exhaustive`（旧区分: `exact`） |

## 意味

シフト反転写像は有限集合 `{0,1}^3` 上の全単射であり不動点を持たないため、すべての状態は長さ 2 以上の周期軌道に属する。

## 限界

`n = 3` の有限状態空間（全 8 状態）に対する計算結果であり、一般の `n` に対する形式証明ではない。

## 再現方法

```bash
uv run --locked python scripts/run_cpu_example.py --output-root outputs --n-nodes 3
uv run --locked python scripts/verify_run.py outputs/cpu_boolean_example/latest
```

## 出典

- 実行実装: `scripts/run_cpu_example.py`
- 契約検証: `docs/examples/contracts/valid_same_commit.json`
