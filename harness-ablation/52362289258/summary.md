# Harness ablation receipt

- run: https://github.com/ThatLife4U/a7-feeds/actions/runs/52362289258
- n requested per benchmark: 24
- verdict harness vs raw Bolt-E4B: **HOLD**
- kept: False

| Arm | GSM8K | IFEval strict | Tool-call | Composite | tok/s | retries | quality/min |
|---|---|---|---|---|---|---|---|
| bolt-raw | 0.7917 | 0.8333 | 1.0 | 0.875 | 6.342 | 0 | 0.02303 |
| bolt-harness | 0.8333 | 0.875 | 1.0 | 0.9028 | 7.207 | 12 | 0.02257 |
| qwen-raw | 0.5833 | 0.2917 | 1.0 | 0.625 | 26.131 | 0 | 0.06944 |

NOT_FOUND is excluded from means and is never scored 0.
