#!/usr/bin/env python3
"""Run one ablation arm on one shard. Writes out/<arm>-shard<k>.json and an audit ledger."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "control_plane"))
sys.path.insert(0, str(ROOT / "bakeoff"))

from datasets import load_gsm8k, load_ifeval, load_tools, shard_of  # noqa: E402
from engine import LlamaBackend, MockBackend, append_receipt, freeze_plan, run_item  # noqa: E402
from rubric_judge import RubricJudge, SafetyGuardrail  # noqa: E402
from scope_controls import AuditLedger, ScopePolicy  # noqa: E402


def sha12(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arm", required=True, choices=["bolt-raw", "bolt-harness", "qwen-raw", "qwen-harness"])
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--n", type=int, default=24)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--out", default="out")
    ap.add_argument("--cache", default=os.path.expanduser("~/.cache/a7-feeds"))
    args = ap.parse_args()

    cache = Path(args.cache)
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    items = []
    errors = {}
    for name, loader in (
        ("gsm8k", lambda: load_gsm8k(cache, args.n, args.seed)),
        ("ifeval", lambda: load_ifeval(cache, args.n, args.seed)),
        ("tool", lambda: load_tools(args.n, args.seed)),
    ):
        try:
            items.extend(shard_of(loader(), args.shard, args.shards))
        except Exception as e:
            errors[name] = f"{type(e).__name__}: {e}"[:300]

    policy = ScopePolicy.load(ROOT / "control_plane" / "policy.default.json")
    guard = SafetyGuardrail(policy)
    judge = RubricJudge.load(ROOT / "control_plane" / "rubric.default.json")
    ledger_path = outdir / f"{args.arm}-shard{args.shard}.audit.jsonl"
    if ledger_path.exists():
        ledger_path.unlink()
    ledger = AuditLedger(ledger_path)
    plan = freeze_plan(args.arm, args.shard, args.shards, args.n)
    ledger.append({"run_id": plan["plan_id"], "event": "plan_frozen", "plan": plan})

    if args.mock:
        backend = MockBackend({})
    else:
        backend = LlamaBackend(args.base_url, args.arm)

    rows = []
    t0 = time.time()
    for item in items:
        try:
            row = run_item(backend, item, args.arm, guard)
        except Exception as e:
            row = {
                "id": item["id"], "bench": item["bench"], "arm": args.arm,
                "score": "NOT_FOUND", "error": f"{type(e).__name__}: {e}"[:300],
                "retries": 0, "verifier_triggers": [], "uncertain": True,
            }
        rows.append(row)
        append_receipt(ledger, {
            "run_id": plan["plan_id"],
            "event": "item",
            "id": row["id"],
            "bench": row["bench"],
            "score": row["score"],
            "retries": row.get("retries"),
            "verifier_status": row.get("verifier_status"),
            "guardrail": row.get("guardrail"),
        })

    chain = AuditLedger.verify_chain(ledger_path)
    result = {
        "schema": "a7-harness-shard-v1",
        "arm": args.arm,
        "shard": args.shard,
        "shards": args.shards,
        "n_requested": args.n,
        "seed": args.seed,
        "items": rows,
        "errors": errors,
        "seconds": round(time.time() - t0, 2),
        "plan": plan,
        "audit": {"valid": chain.get("valid"), "entries": chain.get("entries"), "head": chain.get("head", "NOT_FOUND")},
        "judge_model_calls": 0,
        "rubric": judge.r.get("schema", "a7-rubric-v1") if hasattr(judge, "r") else "a7-rubric-v1",
    }
    dest = outdir / f"{args.arm}-shard{args.shard}.json"
    dest.write_text(json.dumps(result, indent=1))
    result["sha12"] = sha12(dest)
    dest.write_text(json.dumps(result, indent=1))
    print(json.dumps({"wrote": str(dest), "items": len(rows), "errors": errors, "audit_valid": chain.get("valid")}))


if __name__ == "__main__":
    main()
