# Harness ablation receipt

- run: https://github.com/ThatLife4U/a7-feeds/actions/runs/52363659775
- n requested per benchmark: 100
- verdict harness vs raw Bolt-E4B: **HOLD**
- kept: False

| Arm | GSM8K | IFEval strict | Tool-call | Composite | tok/s | retries | quality/min |
|---|---|---|---|---|---|---|---|
| bolt-raw | 0.93 | 0.9 | 1.0 | 0.9433 | 8.947 | 0 | 0.00983 |
| bolt-harness | 0.94 | 0.9 | 1.0 | 0.9467 | 7.286 | 31 | 0.00681 |
| qwen-raw | 0.6 | 0.33 | 0.94 | 0.6233 | 24.25 | 0 | 0.0152 |

NOT_FOUND is excluded from means and is never scored 0.
