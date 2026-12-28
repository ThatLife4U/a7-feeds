# a7-feeds

Public, keyless research collectors for an agentic-AI research scout. Runs on GitHub Actions (public repo, standard runners).
Inputs are public endpoints only; the only credential is the built-in `GITHUB_TOKEN` (GitHub API reads + pushing the `data` branch).
Stored: metadata, links and small derived stats. No full copyrighted text.

## Workflows (all also `workflow_dispatch`)
| workflow | cron (UTC) | sources |
|---|---|---|
| hourly.yml | `7 * * * *` | arXiv, HF daily papers, GitHub search, security watch (GHSA/OSV/CISA KEV), keyword ranking |
| feeds-6h.yml | `23 */6 * * *` | Hacker News (Algolia) + Lobsters, AI/agent filtered |
| feeds-daily.yml | `41 11 * * *` | SWE-bench, Aider polyglot, LMArena (HF dataset), OpenRouter models, ~45 agent repos (stars/releases), HF trending + agent models + daily papers, PyPI, npm |
| feeds-weekly.yml | `51 12 * * 1` | Semantic Scholar citations, Epoch AI notable models, OpenReview agent papers |
| security-scan.yml | `35 12 * * *` | osv-scanner SBOM of watched packages + Cisco mcp-scanner (YARA) on pinned public MCP servers |

## Data branch layout (`data`)
- `<source>/<YYYY-MM-DD>.jsonl` dated items
- `state/<source>.json` previous snapshot (diff baseline)
- `status/<source>.json` `status` ok|empty|error, `n` (`NOT_FOUND` when the fetch failed; never 0 for missing), `prev_n`, top changes
- `hourly/latest/*.json`, `hourly/rolling/*.json` (72h union), `hourly/security/*`
- `security-scan/latest/*.json`, `security-scan/<date>/`
- `digest/latest.json` (<60 KB: per-source status, n/prev_n, top changes, generated_at UTC) and `digest/latest.md`

Raw read (no token): `https://raw.githubusercontent.com/ThatLife4U/a7-feeds/data/digest/latest.json`

## Selftest
Each run fails (after the data is pushed) when a source that previously returned items now returns empty or errors.

## Custom harness ablation

`harness-ablation.yml` compares raw `Nemotron-3.5-Bolt-E4B`, the same model inside the custom verification harness, and raw `Qwen2.5-1.5B` on the same seeded public GSM8K, IFEval and synthetic tool-call items. Dispatch inputs: `n` (items per benchmark), `shards`, `seed`. Receipts go to the `data` branch under `harness-ablation/`.

The harness is one generation plus deterministic verifiers and at most one targeted repair. It does not use the gold answer when deciding to repair. Promotion requires a held-out gain greater than 2x the seeded unpaired bootstrap spread, and earlier passing items must not regress beyond that gate.

Bake-off composite fix: GSM8K accuracy is stored by inspect_evals as `match.accuracy`. The old lookup missed that key, so GSM8K was dropped from `quality`. `quality_clean` is the mean of GSM8K, IFEval prompt-strict and tool-call accuracy. Missing components are excluded, never scored 0.

Local check: `python3 harness/selftest.py` (IFEval checker needs nltk, langdetect, immutabledict, absl-py).
