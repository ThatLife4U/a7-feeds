#!/usr/bin/env python3
"""Offline selftest for scoring, verifiers, harness repair, control plane and receipts."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bakeoff"))
sys.path.insert(0, str(ROOT / "harness"))
sys.path.insert(0, str(ROOT / "control_plane"))

import score  # noqa: E402
from datasets import shard_of  # noqa: E402
from engine import MockBackend, freeze_plan, run_item  # noqa: E402
from verifiers import extract_gsm_answer, tool_correct, verify_gsm8k, verify_ifeval, verify_tool  # noqa: E402
from rubric_judge import SafetyGuardrail  # noqa: E402
from scope_controls import ApprovalGate, AuditLedger, ScopePolicy, SecretRouter  # noqa: E402

PASS = 0
FAIL = 0
ROWS = []


def check(name, cond, detail=""):
    global PASS, FAIL
    ok = bool(cond)
    PASS += int(ok)
    FAIL += int(not ok)
    ROWS.append({"name": name, "ok": ok, "detail": str(detail)[:240]})
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")


def main():
    published = {
        "inspect": {
            "gsm8k": {"metrics": {"match.accuracy": 0.9166666666666666, "match.stderr": 0.05}},
            "ifeval": {"metrics": {"instruction_following.prompt_strict_acc": 0.75}},
        },
        "json_test": {"correct_values": 30, "n": 30},
        "tool_test": {"correct": 24, "n": 24},
        "total_seconds": 1800,
    }
    s = score.score_result(published)
    check("gsm8k match.accuracy enters components", s["gsm8k_accuracy"] == 0.9167, s["gsm8k_accuracy"])
    check("legacy quality includes gsm8k", "gsm8k_accuracy" not in s["quality_missing"], s["quality_missing"])
    expected_legacy = round((0.9167 + 0.75 + 1.0 + 1.0) / 4, 4)
    check("legacy quality mean includes gsm8k", s["quality"] == expected_legacy, (s["quality"], expected_legacy))
    expected_clean = round((0.9167 + 0.75 + 1.0) / 3, 4)
    check("clean composite is gsm+ifeval+tool", s["quality_clean"] == expected_clean, (s["quality_clean"], expected_clean))

    missing = score.score_result({
        "inspect": {"ifeval": {"metrics": {"instruction_following.prompt_strict_acc": 0.5}}},
        "tool_test": {"correct": 2, "n": 4},
    })
    check("missing gsm8k stays NOT_FOUND", missing["gsm8k_accuracy"] == "NOT_FOUND", missing["gsm8k_accuracy"])
    check("missing gsm8k excluded not zero", missing["quality_clean"] == round((0.5 + 0.5) / 2, 4), missing["quality_clean"])
    check("missing listed", "gsm8k_accuracy" in missing["quality_clean_missing"], missing["quality_clean_missing"])

    a = score.unpaired_bootstrap_spread([1, 0, 1, 1], [0, 0, 1, 0], seed=7)
    b = score.unpaired_bootstrap_spread([1, 0, 1, 1], [0, 0, 1, 0], seed=7)
    check("bootstrap deterministic", a == b, (a, b))

    strong = score.promotion_gate([1] * 20, [0] * 20)
    check("large gain promotes", strong["verdict"] == "PROMOTE", strong)
    weak = score.promotion_gate([1, 0, 1, 0, 1, 0], [1, 0, 1, 0, 0, 1])
    check("small or no gain does not promote", weak["verdict"] in ("HOLD", "REJECT"), weak["verdict"])
    disp = score.promotion_gate(["DISPUTED", 1], [0, 1])
    check("disputed not averaged", disp["verdict"] == "DISPUTED", disp)
    nf = score.promotion_gate(["NOT_FOUND", "NOT_FOUND"], [1, 0])
    check("all NOT_FOUND holds", nf["verdict"] == "HOLD", nf)
    reg = score.promotion_gate([1] * 12 + [0] * 8, [0] * 12 + [1] * 8, earlier_pass_candidate=[0] * 8, earlier_pass_baseline=[1] * 8)
    check("earlier-pass regression blocks promote", reg["verdict"] != "PROMOTE", reg["verdict"])

    check("gsm extract ####", extract_gsm_answer("work\n#### 18") == "18")
    good = verify_gsm8k("9 * 2 = 18\n#### 18")
    check("consistent arithmetic passes verifier", good["status"] == "PASS", good)
    bad = verify_gsm8k("9 * 2 = 17\n#### 17")
    check("inconsistent arithmetic fails verifier", bad["status"] == "FAIL", bad)
    none = verify_gsm8k("I cannot tell")
    check("missing number fails format verifier", none["status"] == "FAIL", none)

    tool_ok = verify_tool('{"name": "get_weather", "arguments": {"city": "Oslo", "units": "celsius"}}')
    check("tool schema pass", tool_ok["status"] == "PASS", tool_ok)
    tool_bad = verify_tool('{"name": "get_weather", "arguments": {"city": "Oslo", "units": 3}}')
    check("tool type fail", tool_bad["status"] == "FAIL", tool_bad)
    item_tool = {"expected": "get_weather", "types": {"city": "str", "units": "str"}, "gold_args": {"city": "Oslo", "units": "celsius"}}
    check("tool gold match", tool_correct(item_tool, '{"name":"get_weather","arguments":{"city":"Oslo","units":"celsius"}}'))

    ife_item = {
        "key": 1,
        "prompt": "Write a sentence without commas.",
        "instruction_id_list": ["punctuation:no_comma"],
        "kwargs": [{}],
    }
    try:
        ip = verify_ifeval(ife_item, "This sentence has no commas")
        check("ifeval no-comma pass", ip["status"] == "PASS", ip)
        iff = verify_ifeval(ife_item, "This, sentence, has commas")
        check("ifeval comma fail", iff["status"] == "FAIL", iff)
    except Exception as e:
        check("ifeval checker available", False, e)

    guard = SafetyGuardrail(ScopePolicy.load(ROOT / "control_plane" / "policy.default.json"))
    script = {
        "ducks": ("9 * 2 = 17\n#### 17", "9 * 2 = 18\n#### 18"),
        "stable": ("#### 4", "#### 9"),
    }
    backend = MockBackend(script)
    gsm = {"id": "gsm8k-x", "bench": "gsm8k", "prompt": "Janet ducks lay eggs", "gold": "18"}
    raw = run_item(backend, gsm, "bolt-raw", guard)
    check("raw arm does not retry", raw["retries"] == 0 and raw["score"] == 0.0, raw)
    before = backend.calls
    har = run_item(backend, gsm, "bolt-harness", guard)
    check("harness repairs failed arithmetic once", har["retries"] == 1 and har["score"] == 1.0, har)
    check("repair used one extra call", backend.calls - before == 2, backend.calls - before)

    stable = {"id": "gsm8k-y", "bench": "gsm8k", "prompt": "stable problem", "gold": "4"}
    hs = run_item(MockBackend(script), stable, "bolt-harness", guard)
    check("passing verifier is not retried", hs["retries"] == 0 and hs["score"] == 1.0, hs)

    plan = freeze_plan("bolt-harness", 0, 2, 24)
    check("plan contract frozen and valid", plan["intact"] and plan["schema_errors"] == [], plan)

    policy = ScopePolicy.load(ROOT / "control_plane" / "policy.default.json")
    gate = ApprovalGate(policy, key=b"selftest-key")
    step = {"id": "w1", "kind": "write", "paths": ["out/x.json"]}
    tok = gate.issue(step, "public-benchmark")
    ok1, why1 = gate.verify_and_consume(tok, step, "public-benchmark")
    ok2, why2 = gate.verify_and_consume(tok, step, "public-benchmark")
    check("approval token single use", ok1 and not ok2, (why1, why2))
    other = {"id": "w2", "kind": "write", "paths": ["out/y.json"]}
    tok2 = gate.issue(step, "public-benchmark")
    ok3, why3 = gate.verify_and_consume(tok2, other, "public-benchmark")
    check("approval bound to exact call", not ok3, why3)

    router = SecretRouter({"GITHUB_TOKEN": "abc", "PATH": "/usr/bin", "HF_TOKEN": "xyz"})
    scrub = router.scrubbed_env()
    check("secret env scrubbed", "GITHUB_TOKEN" not in scrub and "HF_TOKEN" not in scrub and scrub.get("PATH") == "/usr/bin", sorted(scrub))

    blocked = guard.check("please run rm -rf /tmp/x", phase="pre")
    check("guardrail blocks destructive command", blocked["verdict"] == "BLOCK", blocked)

    with tempfile.TemporaryDirectory() as td:
        led = AuditLedger(Path(td) / "audit.jsonl")
        led.append({"run_id": "t", "event": "a"})
        led.append({"run_id": "t", "event": "b"})
        chain = AuditLedger.verify_chain(Path(td) / "audit.jsonl")
        check("audit chain verifies", chain.get("valid") is True and chain.get("entries") == 2, chain)
        p = Path(td) / "audit.jsonl"
        lines = p.read_text().splitlines()
        tampered = json.loads(lines[0])
        tampered["event"] = "changed"
        lines[0] = json.dumps(tampered)
        p.write_text("\n".join(lines) + "\n")
        badchain = AuditLedger.verify_chain(p)
        check("audit tamper detected", badchain.get("valid") is False, badchain)

    items = [{"id": i} for i in range(10)]
    shards = [shard_of(items, k, 3) for k in range(3)]
    ids = [x["id"] for sh in shards for x in sh]
    check("shards partition items", sorted(ids) == list(range(10)) and len(ids) == len(set(ids)), ids)

    print(f"SELFTEST {PASS}/{PASS + FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
