#!/usr/bin/env python3
"""Merge shard receipts and compute raw vs harness promotion verdicts."""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bakeoff"))
from score import combine_verdicts, promotion_gate  # noqa: E402

ARMS = ("bolt-raw", "bolt-harness", "qwen-raw")
BENCHES = ("gsm8k", "ifeval", "tool")


def load_rows(indir: Path) -> dict:
    by_arm = {a: [] for a in ARMS}
    audits = {}
    for p in sorted(indir.glob("*-shard*.json")):
        if p.name.endswith(".audit.jsonl"):
            continue
        d = json.loads(p.read_text())
        arm = d.get("arm")
        if arm not in by_arm:
            by_arm[arm] = []
        by_arm[arm].extend(d.get("items") or [])
        audits.setdefault(arm, []).append(d.get("audit"))
    return by_arm, audits


def scores_for(rows, bench=None):
    vals = []
    missing = 0
    for r in rows:
        if bench and r.get("bench") != bench:
            continue
        s = r.get("score")
        if isinstance(s, (int, float)) and not isinstance(s, bool):
            vals.append(float(s))
        else:
            missing += 1
    return vals, missing


def mean_or_nf(vals):
    return round(statistics.fmean(vals), 4) if vals else "NOT_FOUND"


def paired_earlier(base_rows, cand_rows, bench=None):
    bmap = {r["id"]: r.get("score") for r in base_rows if not bench or r.get("bench") == bench}
    cmap = {r["id"]: r.get("score") for r in cand_rows if not bench or r.get("bench") == bench}
    eb, ec = [], []
    for i, bs in bmap.items():
        if bs == 1.0 or bs == 1:
            cs = cmap.get(i, "NOT_FOUND")
            eb.append(1.0)
            if isinstance(cs, (int, float)) and not isinstance(cs, bool):
                ec.append(float(cs))
            else:
                # Missing candidate score is not a pass and not a zero. Drop the pair and note it later.
                eb.pop()
    return ec, eb


def arm_summary(rows):
    out = {"n_items": len(rows)}
    parts = []
    missing_all = 0
    for bench in BENCHES:
        vals, missing = scores_for(rows, bench)
        out[bench] = {
            "accuracy": mean_or_nf(vals),
            "n_scored": len(vals),
            "n_not_found": missing,
        }
        if vals:
            parts.append(statistics.fmean(vals))
        missing_all += missing
    out["composite"] = round(statistics.fmean(parts), 4) if parts else "NOT_FOUND"
    out["composite_missing_benchmarks"] = [b for b in BENCHES if out[b]["accuracy"] == "NOT_FOUND"]
    out["n_not_found"] = missing_all
    secs = [r.get("seconds") for r in rows if isinstance(r.get("seconds"), (int, float))]
    toks = [r.get("output_tokens") for r in rows if isinstance(r.get("output_tokens"), (int, float))]
    out["seconds"] = round(sum(secs), 2) if secs else "NOT_FOUND"
    out["output_tokens"] = sum(toks) if toks else "NOT_FOUND"
    if secs and toks and sum(secs) > 0:
        out["tokens_per_s"] = round(sum(toks) / sum(secs), 3)
    else:
        out["tokens_per_s"] = "NOT_FOUND"
    retries = [r.get("retries") or 0 for r in rows]
    out["retries"] = sum(retries)
    out["verifier_triggers"] = sum(len(r.get("verifier_triggers") or []) for r in rows)
    billed = max(1, int((sum(secs) + 59) // 60)) if secs else "NOT_FOUND"
    out["billed_minutes_est"] = billed
    if isinstance(out["composite"], float) and isinstance(billed, int):
        out["quality_per_runner_minute"] = round(out["composite"] / billed, 5)
    else:
        out["quality_per_runner_minute"] = "NOT_FOUND"
    return out


def compare(cand_rows, base_rows):
    per = {}
    verdicts = []
    for bench in list(BENCHES) + [None]:
        label = bench or "pooled"
        c, c_nf = scores_for(cand_rows, bench)
        b, b_nf = scores_for(base_rows, bench)
        ec, eb = paired_earlier(base_rows, cand_rows, bench)
        gate = promotion_gate(c, b, earlier_pass_candidate=ec, earlier_pass_baseline=eb)
        gate["candidate_not_found_items"] = c_nf
        gate["baseline_not_found_items"] = b_nf
        per[label] = gate
        verdicts.append(gate["verdict"])
    overall = combine_verdicts(verdicts)
    # Regression keep rule can downgrade an otherwise passing pooled gate.
    pooled = per["pooled"]
    if overall == "PROMOTE" and pooled.get("verdict") != "PROMOTE":
        overall = pooled.get("verdict", "HOLD")
    kept = overall == "PROMOTE"
    return {"verdict": overall, "kept": kept, "per_benchmark": per}


def markdown(report: dict) -> str:
    lines = [
        "# Harness ablation receipt",
        "",
        f"- run: {report.get('run_url', 'NOT_FOUND')}",
        f"- n requested per benchmark: {report.get('n')}",
        f"- verdict harness vs raw Bolt-E4B: **{report['comparisons']['bolt-harness_vs_bolt-raw']['verdict']}**",
        f"- kept: {report['comparisons']['bolt-harness_vs_bolt-raw']['kept']}",
        "",
        "| Arm | GSM8K | IFEval strict | Tool-call | Composite | tok/s | retries | quality/min |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for arm, s in report["arms"].items():
        lines.append(
            f"| {arm} | {s['gsm8k']['accuracy']} | {s['ifeval']['accuracy']} | {s['tool']['accuracy']} | "
            f"{s['composite']} | {s['tokens_per_s']} | {s['retries']} | {s['quality_per_runner_minute']} |"
        )
    lines += ["", "NOT_FOUND is excluded from means and is never scored 0.", ""]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="indir", default="out")
    ap.add_argument("--out", default="out/ablation")
    ap.add_argument("--n", default="NOT_FOUND")
    ap.add_argument("--run-url", default="NOT_FOUND")
    args = ap.parse_args()
    by_arm, audits = load_rows(Path(args.indir))
    arms = {a: arm_summary(by_arm.get(a) or []) for a in by_arm}
    comparisons = {}
    if by_arm.get("bolt-harness") and by_arm.get("bolt-raw"):
        comparisons["bolt-harness_vs_bolt-raw"] = compare(by_arm["bolt-harness"], by_arm["bolt-raw"])
    else:
        comparisons["bolt-harness_vs_bolt-raw"] = {"verdict": "HOLD", "kept": False, "reason": "one or both arms NOT_FOUND"}
    if by_arm.get("bolt-raw") and by_arm.get("qwen-raw"):
        comparisons["bolt-raw_vs_qwen-raw"] = compare(by_arm["bolt-raw"], by_arm["qwen-raw"])
    report = {
        "schema": "a7-harness-ablation-v1",
        "at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "n": args.n,
        "run_url": args.run_url,
        "arms": arms,
        "audits": audits,
        "comparisons": comparisons,
        "note": "Promotion uses the seeded unpaired bootstrap: PROMOTE only if held-out gain > 2x spread, and earlier passing items do not regress beyond that gate. Paired spread is reported beside it.",
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    jp = out / "summary.json"
    mp = out / "summary.md"
    jp.write_text(json.dumps(report, indent=1))
    mp.write_text(markdown(report))
    report["sha12"] = hashlib.sha256(jp.read_bytes()).hexdigest()[:12]
    jp.write_text(json.dumps(report, indent=1))
    print(json.dumps({"verdict": comparisons["bolt-harness_vs_bolt-raw"].get("verdict"), "sha12": report["sha12"]}))


if __name__ == "__main__":
    main()
