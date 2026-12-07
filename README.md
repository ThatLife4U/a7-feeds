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
