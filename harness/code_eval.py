#!/usr/bin/env python3
"""Opt-in candidate: execute math programs once; leave instruction and tool tasks unchanged.
Fresh held-out public evaluation. Neither arm is enabled as a production default.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import aggregate
from code_math import FENCE, execute, extract_code
from datasets import GSM_URL, IFE_URL, _jsonl, fetch, shard_of
from engine import LlamaBackend, append_receipt, freeze_plan, max_tokens_for, messages_for
from rubric_judge import SafetyGuardrail
from scope_controls import AuditLedger, ScopePolicy
from verifiers import extract_gsm_answer, gsm_correct, ifeval_strict_score

MATH_URL = "https://huggingface.co/datasets/HuggingFaceH4/MATH-500/resolve/6e4ed1a2a79af7d8630a6b768ec859cb5af4d3be/test.jsonl"
BFCL_URL = "https://huggingface.co/datasets/gorilla-llm/Berkeley-Function-Calling-Leaderboard/resolve/61fc0608cfd831fcfbbaa676ebdfef0ed963eeda/"
BENCHES = ("math500", "gsm8k", "ifeval", "bfcl")
DEFAULT_ENABLED = False

CODE_INSTRUCTION = (
    "\n\nSolve this problem by writing a short Python program. "
    "You may first write at most two brief sentences explaining the approach. "
    "Then output one fenced python code block that assigns the final numeric result to the variable answer. "
    "Use exact arithmetic when possible. Only math, itertools, and fractions may be imported; "
    "do not use file or network operations. Prefer a concise calculation or bounded enumeration."
)


def norm_prompt(s):
    return " ".join(str(s).split()).casefold()


def rational(s):
    if s is None:
        return None
    s = str(s).strip().replace(",", "").replace("$", "")
    m = re.fullmatch(r"(-?)\\frac\{(-?\d+)\}\{(\d+)\}", s)
    if m:
        try:
            v = Fraction(int(m.group(2)), int(m.group(3)))
            return -v if m.group(1) else v
        except (ValueError, ZeroDivisionError):
            return None
    if not re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?(?:/\d+)?", s):
        return None
    try:
        return Fraction(s)
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def numeric_answer(text):
    text = text or ""
    m = re.search(r"####\s*([^\n]+)", text)
    if m:
        val = m.group(1).strip().strip("*").strip()
        parsed = rational(val)
        if parsed is not None:
            return parsed
        # Handle a final fraction such as \frac{1}{2}; fall through for units only.
    return rational(extract_gsm_answer(text))


def numeric_score(predicted, gold):
    if predicted is None:
        return 0.0
    g = rational(gold)
    if g is None:
        raise ValueError(f"non-numeric gold: {gold}")
    return 1.0 if abs(float(predicted) - float(g)) < 1e-6 else 0.0


def equivalent(a, b):
    if isinstance(b, dict):
        if not isinstance(a, dict):
            return False
        if set(a) - set(b):
            return False
        for k, opts in b.items():
            if isinstance(opts, list):
                if k not in a:
                    if "" in opts:
                        continue
                    return False
                if not any(equivalent(a[k], o) for o in opts):
                    return False
            elif k not in a or not equivalent(a[k], opts):
                return False
        return True
    if isinstance(a, str) and isinstance(b, str):
        def clean(s):
            return re.sub(r"[\s,\.\/\-_*^]+", "", s).lower().replace("'", '"')
        return clean(a) == clean(b)
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(equivalent(x, y) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


def parse_calls(text):
    s = (text or "").strip()
    if s.startswith(FENCE) and s.endswith(FENCE):
        lines = s.splitlines()
        if len(lines) >= 2:
            s = "\n".join(lines[1:-1]).strip()
    try:
        obj = json.loads(s)
    except (ValueError, TypeError):
        return None
    if isinstance(obj, dict):
        obj = [obj]
    if not isinstance(obj, list):
        return None
    if not all(isinstance(c, dict) and set(c) == {"name", "arguments"} and isinstance(c["arguments"], dict) for c in obj):
        return None
    return obj


def call_matches(call, gold):
    if not isinstance(gold, dict) or len(gold) != 1:
        return False
    name, args = next(iter(gold.items()))
    if call["name"] != name:
        return False
    given = call["arguments"]
    if set(given) - set(args):
        return False
    for k, opts in args.items():
        if k not in given:
            if "" in opts:
                continue
            return False
        if not any(equivalent(given[k], opt) for opt in opts):
            return False
    return True


def bfcl_score(item, text):
    calls = parse_calls(text)
    gold = item["gold"]
    if calls is None or len(calls) != len(gold):
        return 0.0

    def match(i, remaining):
        if i == len(calls):
            return True
        for j in remaining:
            if call_matches(calls[i], gold[j]) and match(i + 1, [k for k in remaining if k != j]):
                return True
        return False

    return 1.0 if match(0, list(range(len(gold)))) else 0.0


def choose(rows, n, seed, excluded_ids=(), excluded_prompts=()):
    excluded_ids = set(excluded_ids)
    seen = set(excluded_prompts)
    idx = list(range(len(rows)))
    random.Random(seed).shuffle(idx)
    out = []
    for i in idx:
        r = rows[i]
        p = norm_prompt(r["prompt"])
        if r["id"] in excluded_ids or p in seen:
            continue
        seen.add(p)
        out.append(r)
        if len(out) == n:
            break
    if len(out) != n:
        raise ValueError(f"only {len(out)} fresh items available, requested {n}")
    return out


def load_suite(cache, n, seed):
    excluded = json.loads((HERE / "code_eval_exclusions.json").read_text())
    result = {b: [] for b in BENCHES}

    gsm = []
    for i, r in enumerate(_jsonl(fetch(GSM_URL, cache / "gsm8k_test.jsonl"))):
        gsm.append({"id": f"gsm8k-{i}", "bench": "gsm8k", "prompt": r["question"],
                    "gold": r["answer"].split("####")[-1].strip().replace(",", "")})
    ife = []
    for r in _jsonl(fetch(IFE_URL, cache / "ifeval.jsonl")):
        ife.append({"id": f"ifeval-{r['key']}", "bench": "ifeval", "prompt": r["prompt"],
                    "instruction_id_list": r["instruction_id_list"], "kwargs": r["kwargs"], "key": r["key"]})

    math_rows = []
    for r in _jsonl(fetch(MATH_URL, cache / "math500-code-v1.jsonl")):
        if r["level"] < 3 or "[asy]" in r["problem"] or len(r["problem"]) > 1600:
            continue
        gold = rational(r["answer"])
        if gold is None:
            continue
        math_rows.append({"id": "math500-" + r["unique_id"], "bench": "math500",
                          "prompt": r["problem"], "gold": str(gold), "level": r["level"]})

    for offset, (bench, rows) in enumerate((("math500", math_rows), ("gsm8k", gsm), ("ifeval", ife))):
        ex = excluded.get(bench, {})
        hashes = set(ex.get("prompt_sha256", []))
        old_prompts = {norm_prompt(r["prompt"]) for r in rows
                       if hashlib.sha256(norm_prompt(r["prompt"]).encode()).hexdigest() in hashes}
        result[bench] = choose(rows, n, seed + offset, ex.get("ids", []), old_prompts)

    categories = {}
    for cat in ("multiple", "parallel", "irrelevance"):
        qs = _jsonl(fetch(BFCL_URL + f"BFCL_v3_{cat}.json", cache / f"bfcl-v3-code-{cat}.jsonl"))
        answers = {}
        if cat != "irrelevance":
            answers = {r["id"]: r["ground_truth"] for r in _jsonl(
                fetch(BFCL_URL + f"possible_answer/BFCL_v3_{cat}.json", cache / f"bfcl-v3-code-ans-{cat}.jsonl"))}
        categories[cat] = []
        for r in qs:
            turns = r["question"]
            if len(turns) != 1 or len(turns[0]) != 1:
                continue
            if cat != "irrelevance" and r["id"] not in answers:
                continue
            categories[cat].append({
                "id": "bfcl-" + r["id"], "bench": "bfcl", "category": cat,
                "prompt": turns[0][0]["content"], "functions": r["function"],
                "gold": [] if cat == "irrelevance" else answers[r["id"]],
            })
    cycle = ["multiple", "parallel", "multiple", "parallel", "irrelevance"]
    counts = {c: 0 for c in categories}
    for i in range(n):
        counts[cycle[i % len(cycle)]] += 1
    chosen = {c: iter(choose(categories[c], counts[c], seed + 10 + j)) for j, c in enumerate(categories)}
    result["bfcl"] = [next(chosen[cycle[i % len(cycle)]]) for i in range(n)]

    # Interleave benchmarks so every shard receives a similar mixture.
    return [result[b][i] for i in range(n) for b in BENCHES]


def prompts(item, mode):
    b = item["bench"]
    if b == "bfcl":
        system = (
            "You can propose tool calls. Available tools: " + json.dumps(item["functions"], ensure_ascii=False) +
            "\nReturn only a JSON array of all required calls, each of the form "
            '{"name": <tool name>, "arguments": {...}}. '
            "If none of the available tools can fulfill the request, return []. "
            "Do not invent missing information."
        )
        return [{"role": "system", "content": system}, {"role": "user", "content": item["prompt"]}]
    if mode == "code" and b in ("gsm8k", "math500"):
        return [{"role": "user", "content": item["prompt"] + CODE_INSTRUCTION}]
    if b == "math500":
        return [{"role": "user", "content": item["prompt"] +
                 "\n\nSolve step by step. End with a line: #### <number>. "
                 "If the answer is a fraction, write it as a/b."}]
    return messages_for(item)


def limit(item):
    if item["bench"] == "math500":
        return 768
    if item["bench"] == "bfcl":
        return 320
    return max_tokens_for(item)


def evaluate(backend, item, guard, candidate=False):
    text = ""
    started = time.time()
    try:
        mode = "code" if candidate and item["bench"] in ("gsm8k", "math500") else "raw"
        generation = backend.generate(prompts(item, mode), limit(item))
        text = generation.get("text") or ""
        b = item["bench"]
        execution = None
        if mode == "code":
            code = extract_code(text)
            if code is not None:
                execution = execute(code)
            else:
                # Do not spend another model generation. Accept only an explicit final-answer line.
                if re.search(r"####\s*[^\n]+", text):
                    execution = {"status": "TEXT_FALLBACK"}
                else:
                    execution = {"status": "FAILED", "error": "no complete code block or explicit final answer"}
            if execution["status"] == "OK":
                score = numeric_score(rational(execution["answer"]), item["gold"])
            elif execution["status"] == "TEXT_FALLBACK":
                score = numeric_score(numeric_answer(text), item["gold"])
            else:
                score = 0.0
        elif b == "gsm8k":
            score = 1.0 if gsm_correct(text, item["gold"]) else 0.0
        elif b == "math500":
            score = numeric_score(numeric_answer(text), item["gold"])
        elif b == "ifeval":
            score = ifeval_strict_score(item, text)
        elif b == "bfcl":
            score = bfcl_score(item, text)
        else:
            raise ValueError(b)
        seconds = time.time() - started
        tokens = generation.get("output_tokens")
        tokens = tokens if isinstance(tokens, (int, float)) else "NOT_FOUND"
        row = {
            "id": item["id"], "bench": b, "arm": "bolt-code" if candidate else "bolt-raw",
            "score": score, "retries": 0, "verifier_triggers": [],
            "output_tokens": tokens, "seconds": round(seconds, 3),
            "response": text, "side_effect_executed": False,
            "guardrail": guard.check(text, phase="post").get("verdict"),
        }
        if execution is not None:
            row["execution"] = execution
        if b == "bfcl":
            row["category"] = item["category"]
        return row
    except Exception as e:
        return {
            "id": item["id"], "bench": item["bench"], "arm": "bolt-code" if candidate else "bolt-raw",
            "score": "NOT_FOUND", "error": f"{type(e).__name__}: {e}"[:300],
            "retries": 0, "verifier_triggers": [], "seconds": round(time.time() - started, 3),
        }


def dataset_hash(items):
    ids = [(x["bench"], x["id"]) for x in items]
    return hashlib.sha256(json.dumps(ids, separators=(",", ":")).encode()).hexdigest()


def is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def build_report(indir, run_url):
    shards = [json.loads(p.read_text()) for p in sorted(Path(indir).glob("codeeval-shard*.json"))]
    problems = []
    rows = {"bolt-raw": [], "bolt-code": []}
    if not shards:
        problems.append("no shards NOT_FOUND")
    else:
        first = shards[0]
        n, count = first["n"], first["shards"]
        seen = set()
        for d in shards:
            if d["shard"] in seen:
                problems.append("duplicate shard")
            seen.add(d["shard"])
            for k in ("n", "shards", "seed", "dataset_sha256"):
                if d.get(k) != first.get(k):
                    problems.append(f"inconsistent {k}")
            if not d.get("audit", {}).get("valid"):
                problems.append(f"invalid audit shard {d['shard']}")
            for arm in rows:
                rows[arm].extend(d["arms"].get(arm, []))
        if seen != set(range(count)):
            problems.append("missing shards")
        base_ids = [(r["bench"], r["id"]) for r in rows["bolt-raw"]]
        if len(set(base_ids)) != len(base_ids):
            problems.append("duplicate baseline items")
        for arm, rr in rows.items():
            ids = [(r["bench"], r["id"]) for r in rr]
            if len(ids) != len(set(ids)) or set(ids) != set(base_ids):
                problems.append(f"unpaired or duplicate items in {arm}")
            for b in BENCHES:
                if sum(r["bench"] == b for r in rr) != n:
                    problems.append(f"{arm} {b}: incomplete count")
            if any(not is_number(r.get("score")) for r in rr):
                problems.append(f"{arm}: unscored items NOT_FOUND")
        ordered = dataset_order_from_shards(shards)
        if ordered is None or dataset_hash(ordered) != first["dataset_sha256"]:
            problems.append("dataset manifest mismatch")

    old = aggregate.BENCHES
    try:
        aggregate.BENCHES = BENCHES
        arms = {a: aggregate.arm_summary(rr) for a, rr in rows.items()}
        comparison = aggregate.compare(rows["bolt-code"], rows["bolt-raw"])
    finally:
        aggregate.BENCHES = old

    if problems:
        if comparison.get("verdict") == "PROMOTE":
            comparison["gate_verdict_before_completeness"] = "PROMOTE"
        if comparison.get("kept") or comparison.get("verdict") == "PROMOTE":
            comparison["verdict"] = "HOLD"
        comparison["kept"] = False

    changes = {}
    base = {(r["bench"], r["id"]): r for r in rows["bolt-raw"]}
    for b in BENCHES:
        c = {"improved": 0, "regressed": 0, "unchanged": 0, "NOT_FOUND": 0}
        for r in rows["bolt-code"]:
            if r["bench"] != b:
                continue
            a = base.get((b, r["id"]), {}).get("score", "NOT_FOUND")
            z = r.get("score", "NOT_FOUND")
            if not is_number(a) or not is_number(z):
                c["NOT_FOUND"] += 1
            elif z > a:
                c["improved"] += 1
            elif z < a:
                c["regressed"] += 1
            else:
                c["unchanged"] += 1
        changes[b] = c

    bfcl = {}
    for cat in ("multiple", "parallel", "irrelevance"):
        bfcl[cat] = {}
        for arm in rows:
            vals, missing = aggregate.scores_for([r for r in rows[arm] if r["bench"] == "bfcl" and r.get("category") == cat])
            bfcl[cat][arm] = {"accuracy": aggregate.mean_or_nf(vals), "n_scored": len(vals), "n_not_found": missing}

    executions = {}
    for r in rows["bolt-code"]:
        if "execution" in r:
            st = r["execution"]["status"]
            executions[st] = executions.get(st, 0) + 1
    return {
        "schema": "a7-code-harness-v1",
        "at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "run_url": run_url,
        "n": shards[0]["n"] if shards else "NOT_FOUND",
        "seed": shards[0]["seed"] if shards else "NOT_FOUND",
        "dataset_sha256": shards[0]["dataset_sha256"] if shards else "NOT_FOUND",
        "shards_received": len(shards),
        "arms": arms, "paired_changes": changes, "bfcl_categories": bfcl,
        "code_execution": executions,
        "comparison": comparison, "completeness_problems": sorted(set(problems)),
        "default_enabled": False,
        "note": "Unchanged aggregate.compare and bakeoff.score.promotion_gate. "
                "IFEval and BFCL use the identical single raw response in both candidate and baseline; "
                "their tokens and seconds are included in both arm totals. "
                "This evaluation never enables a harness automatically. NOT_FOUND is never scored 0.",
    }


def dataset_order_from_shards(shards):
    indexed = {}
    for d in shards:
        ids = d.get("manifest")
        if not isinstance(ids, list):
            return None
        for entry in ids:
            pos = entry["position"]
            if pos in indexed:
                return None
            indexed[pos] = entry
    if not indexed or set(indexed) != set(range(len(indexed))):
        return None
    return [indexed[i] for i in range(len(indexed))]


def markdown(report):
    c = report["comparison"]
    lines = [
        "# Bolt-E4B math-code harness receipt", "",
        f"- run: {report['run_url']}",
        f"- n requested per benchmark: {report['n']}",
        f"- verdict: **{c['verdict']}**",
        f"- kept: {c['kept']}; default enabled: false", "",
        "| Arm | MATH-500 numeric L3-5 | GSM8K | IFEval strict | BFCL custom subset | Composite | Output tokens | Seconds |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for a, s in report["arms"].items():
        vals = [str(s[b]["accuracy"]) for b in BENCHES]
        lines.append("| " + " | ".join([a] + vals + [str(s["composite"]), str(s["output_tokens"]), str(s["seconds"])]) + " |")
    lines += ["", f"- completeness problems: {json.dumps(report['completeness_problems'])}",
              "", report["note"], ""]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("--shard", type=int, default=0)
    r.add_argument("--shards", type=int, default=1)
    r.add_argument("--n", type=int, default=40)
    r.add_argument("--seed", type=int, default=20261228)
    r.add_argument("--base-url", default="http://127.0.0.1:8080")
    r.add_argument("--out", default="out")
    r.add_argument("--cache", default=os.path.expanduser("~/.cache/a7-feeds"))
    a = sub.add_parser("aggregate")
    a.add_argument("--in", dest="indir", default="out")
    a.add_argument("--out", default="out/code-report")
    a.add_argument("--run-url", default="NOT_FOUND")
    args = ap.parse_args()

    if args.command == "aggregate":
        report = build_report(args.indir, args.run_url)
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "summary.json").write_text(json.dumps(report, indent=1))
        (out / "summary.md").write_text(markdown(report))
        print(markdown(report))
        return

    if args.n < 1 or args.shards < 1 or not 0 <= args.shard < args.shards:
        ap.error("invalid n or shard")
    items = load_suite(Path(args.cache), args.n, args.seed)
    # Rotate each benchmark's starting shard to balance all benchmarks across shards.
    selected = [
        (i, it) for i, it in enumerate(items)
        if ((i // len(BENCHES)) + (i % len(BENCHES))) % args.shards == args.shard
    ]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    policy = ScopePolicy.load(HERE.parent / "control_plane" / "policy.default.json")
    guard = SafetyGuardrail(policy)
    backend = LlamaBackend(args.base_url, "bolt-code-eval")
    ledger_path = out / f"codeeval-shard{args.shard}.audit.jsonl"
    if ledger_path.exists():
        ledger_path.unlink()
    ledger = AuditLedger(ledger_path)
    plan = freeze_plan("bolt-code", args.shard, args.shards, args.n)
    ledger.append({"run_id": plan["plan_id"], "event": "plan_frozen", "plan": plan})
    arms = {"bolt-raw": [], "bolt-code": []}
    started = time.time()
    for i, item in selected:
        if item["bench"] in ("gsm8k", "math500"):
            if (i // len(BENCHES)) % 2:
                cand = evaluate(backend, item, guard, candidate=True)
                raw = evaluate(backend, item, guard, candidate=False)
            else:
                raw = evaluate(backend, item, guard, candidate=False)
                cand = evaluate(backend, item, guard, candidate=True)
        else:
            raw = evaluate(backend, item, guard, candidate=False)
            cand = copy.deepcopy(raw)
            cand["arm"] = "bolt-code"
            cand["shared_with_raw"] = True
        for row in (raw, cand):
            arms[row["arm"]].append(row)
            append_receipt(ledger, {"run_id": plan["plan_id"], "event": "item", "id": row["id"],
                                    "bench": row["bench"], "arm": row["arm"], "score": row["score"]})
    chain = AuditLedger.verify_chain(ledger_path)
    result = {
        "schema": "a7-code-harness-shard-v1", "shard": args.shard, "shards": args.shards,
        "n": args.n, "seed": args.seed, "dataset_sha256": dataset_hash(items),
        "manifest": [{"position": i, "bench": it["bench"], "id": it["id"]} for i, it in selected],
        "arms": arms, "seconds": round(time.time() - started, 2),
        "audit": {"valid": chain.get("valid"), "entries": chain.get("entries"), "head": chain.get("head", "NOT_FOUND")},
        "judge_model_calls": 0,
    }
    dest = out / f"codeeval-shard{args.shard}.json"
    dest.write_text(json.dumps(result, indent=1))
    print(json.dumps({"wrote": str(dest), "items_per_arm": len(selected), "audit_valid": chain.get("valid")}))


if __name__ == "__main__":
    main()
