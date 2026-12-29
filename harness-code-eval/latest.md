# Bolt-E4B math-code harness receipt

- run: https://github.com/ThatLife4U/a7-feeds/actions/runs/52413850860
- n requested per benchmark: 40
- verdict: **HOLD**
- kept: False; default enabled: false

| Arm | MATH-500 numeric L3-5 | GSM8K | IFEval strict | BFCL custom subset | Composite | Output tokens | Seconds |
|---|---|---|---|---|---|---|---|
| bolt-raw | 0.55 | 0.925 | 0.675 | 0.9 | 0.7625 | 46089 | 6095.82 |
| bolt-code | 0.65 | 0.925 | 0.675 | 0.9 | 0.7875 | 26835 | 3851.72 |

- completeness problems: []

Unchanged aggregate.compare and bakeoff.score.promotion_gate. IFEval and BFCL use the identical single raw response in both candidate and baseline; their tokens and seconds are included in both arm totals. This evaluation never enables a harness automatically. NOT_FOUND is never scored 0.
