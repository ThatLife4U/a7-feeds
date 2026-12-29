#!/usr/bin/env python3
"""Offline tests for the opt-in code harness, BFCL scoring and unchanged promotion gate."""
import contextlib
import io
import json
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import code_eval as e
from code_math import FENCE, execute
import aggregate

results = []


def check(name, condition):
    results.append(bool(condition))
    print(("PASS" if condition else "FAIL"), name)


def block(code):
    return FENCE + "python\n" + code + "\n" + FENCE


class Fake:
    def __init__(self, text=None, fail=False):
        self.text = text
        self.fail = fail
        self.calls = []

    def __call__(self, *args, **kwargs):
        return self

    def generate(self, messages, max_tokens, timeout=900):
        self.calls.append(messages)
        if self.fail:
            raise TimeoutError("offline simulated timeout")
        text = self.text
        if text is None:
            prompt = messages[-1]["content"]
            if e.CODE_INSTRUCTION in prompt:
                text = block("answer = 2 * 9")
            elif messages[0]["role"] == "system":
                text = "[]"
            else:
                text = "#### 18"
        return {"text": text, "output_tokens": len(text.split()), "seconds": 0.001}


def main():
    ex = lambda c: execute(c)
    check("bounded enumeration", ex("answer = sum(1 for k in range(1, 197) if 196 % k == 0)").get("answer") == "9")
    check("exact fractions", ex("from fractions import Fraction\nanswer = Fraction(1, 3) + Fraction(1, 6)").get("answer") == "1/2")
    check("functions and loops", ex("def f(n):\n x=1\n for i in range(1,n+1):\n  x*=i\n return x\nanswer=f(5)").get("answer") == "5".replace("5", "120"))
    check("math imports", ex("import math\nanswer=math.comb(5,2)").get("answer") == "10")
    check("printed result fallback", ex("print(7)").get("answer") == "7")
    check("reject filesystem import", ex("import os\nanswer=1")["status"] == "FAILED")
    check("reject file builtin", ex("answer=open('/etc/passwd').read()")["status"] == "FAILED")
    check("reject private attributes", ex("answer=(1).__class__")["status"] == "FAILED")
    check("reject nonnumeric result", ex("answer='unknown'")["status"] == "FAILED")
    check("division by zero recorded", ex("answer=1/0")["status"] == "FAILED")
    check("infinite loop bounded", ex("while True:\n pass")["status"] == "FAILED")
    check("truncated code not extracted", e.extract_code(FENCE + "python\nanswer=3") is None)
    check("fraction parsing", e.rational(chr(92) + "frac{3}{2}") == Fraction(3, 2))

    gold = [{"f": {"x": [1], "opt": ["", True]}}, {"g": {"y": ["New York"]}}]
    item = {"id": "bfcl-test", "bench": "bfcl", "prompt": "Use tools", "functions": [], "gold": gold}
    calls = [{"name": "g", "arguments": {"y": "new york"}}, {"name": "f", "arguments": {"x": 1}}]
    check("parallel calls unordered and optional omitted", e.bfcl_score(item, json.dumps(calls)) == 1)
    check("missing parallel call fails", e.bfcl_score(item, json.dumps(calls[:1])) == 0)
    check("wrong argument fails", e.bfcl_score(item, json.dumps([calls[0], {"name": "f", "arguments": {"x": 2}}])) == 0)
    check("boolean differs from integer", e.bfcl_score(item, json.dumps([calls[0], {"name": "f", "arguments": {"x": True}}])) == 0)
    irr = dict(item, gold=[])
    check("irrelevance requires abstention", e.bfcl_score(irr, "[]") == 1 and e.bfcl_score(irr, json.dumps(calls)) == 0)
    check("unexpected argument fails", e.bfcl_score(item, json.dumps([calls[0], {"name": "f", "arguments": {"x": 1, "z": 2}}])) == 0)

    rows = [{"id": str(i), "prompt": p} for i, p in enumerate(["old", "Old", "duplicate seen", "new a", "new a", "new b"])]
    picked = e.choose(rows, 2, 1, ["0"], ["duplicate seen"])
    check("fresh selection excludes ids and duplicate prompts", {r["prompt"] for r in picked} == {"new a", "new b"})
    check("sampling deterministic", picked == e.choose(rows, 2, 1, ["0"], ["duplicate seen"]))

    guard = e.SafetyGuardrail(e.ScopePolicy.load(HERE.parent / "control_plane" / "policy.default.json"))
    math_item = {"id": "m", "bench": "math500", "prompt": "What is 2 times 9?", "gold": "18"}
    fake = Fake(block("answer=2*9"))
    r = e.evaluate(fake, math_item, guard, True)
    check("code candidate single generation", r["score"] == 1 and len(fake.calls) == 1 and r["retries"] == 0)
    changed = dict(math_item, gold="999")
    check("prompts never depend on gold", e.prompts(math_item, "code") == e.prompts(changed, "code") and "999" not in json.dumps(e.prompts(changed, "code")))
    fake = Fake(block("answer=1/0\n# 18"))
    r = e.evaluate(fake, math_item, guard, True)
    check("failed code is wrong without retry", r["score"] == 0 and len(fake.calls) == 1)
    check("backend failure remains NOT_FOUND", e.evaluate(Fake(fail=True), math_item, guard)["score"] == "NOT_FOUND")
    check("raw math scoring", e.evaluate(Fake("#### 18"), math_item, guard)["score"] == 1)

    items = [
        dict(math_item, id="m0"),
        {"id": "g0", "bench": "gsm8k", "prompt": "Compute", "gold": "18"},
        {"id": "i0", "bench": "ifeval", "prompt": "Write without commas.", "key": 1,
         "instruction_id_list": ["punctuation:no_comma"], "kwargs": [{}]},
        dict(irr, id="b0", category="irrelevance"),
    ]
    saved_load, saved_backend, saved_argv = e.load_suite, e.LlamaBackend, sys.argv
    try:
        with tempfile.TemporaryDirectory() as td:
            backend = Fake()
            e.load_suite = lambda *a: items
            e.LlamaBackend = backend
            for sh in range(2):
                sys.argv = ["code_eval.py", "run", "--n", "1", "--shard", str(sh), "--shards", "2", "--out", td]
                with contextlib.redirect_stdout(io.StringIO()):
                    e.main()
            report = e.build_report(td, "offline")
            check("sharded end-to-end scoring", not report["completeness_problems"] and report["arms"]["bolt-code"]["composite"] == 1)
            check("unchanged tasks share one response", len(backend.calls) == 6 and report["arms"]["bolt-code"]["output_tokens"] > 0)
            check("no gain does not promote", not report["comparison"]["kept"] and not report["default_enabled"])
            original = aggregate.BENCHES
            check("legacy aggregate benchmarks restored", original == ("gsm8k", "ifeval", "tool"))
            p = Path(td) / "codeeval-shard1.json"
            d = json.loads(p.read_text())
            d["arms"]["bolt-code"][0]["score"] = "NOT_FOUND"
            p.write_text(json.dumps(d))
            missing = e.build_report(td, "offline")
            check("missing score recorded as missing", bool(missing["completeness_problems"]) and missing["arms"]["bolt-code"]["n_not_found"] == 1 and not missing["comparison"]["kept"])

            for sh in range(2):
                p = Path(td) / f"codeeval-shard{sh}.json"
                d = json.loads(p.read_text())
                for row in d["arms"]["bolt-raw"]:
                    row["score"] = 0
                for row in d["arms"]["bolt-code"]:
                    row["score"] = 1
                p.write_text(json.dumps(d))
            gain = e.build_report(td, "offline")
            check("same gate promotes complete clear gain", gain["comparison"]["verdict"] == "PROMOTE")
            (Path(td) / "codeeval-shard1.json").unlink()
            partial = e.build_report(td, "offline")
            check("missing shard blocks promotion", not partial["comparison"]["kept"] and "missing shards" in partial["completeness_problems"])
    finally:
        e.load_suite, e.LlamaBackend, sys.argv = saved_load, saved_backend, saved_argv

    print(f"SELFTEST {sum(results)}/{len(results)}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
