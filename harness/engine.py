#!/usr/bin/env python3
"""Bolt-E4B inference and verification harness.

Raw arm: one generation, then the benchmark scorer.
Harness arm: one generation, deterministic verifier + safety guardrail, and at most one
targeted repair when the verifier or guardrail fails. A NOT_FOUND verifier result is
uncertain: it is not retried and it is not treated as a pass. Tool calls are proposals
only; nothing is executed, so a retry cannot replay a side effect.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "control_plane"))

from datasets import TOOLS  # noqa: E402
from verifiers import (  # noqa: E402
    gsm_correct,
    ifeval_strict_score,
    tool_correct,
    verify_gsm8k,
    verify_ifeval,
    verify_tool,
)
from rubric_judge import RubricJudge, SafetyGuardrail  # noqa: E402
from scope_controls import AuditLedger, PlanContract, ScopePolicy  # noqa: E402

TOOL_SYS = (
    "You can call tools. Available tools (JSON schema): " + json.dumps(TOOLS) +
    "\nRespond with exactly one JSON object of the form {\"name\": <tool name>, \"arguments\": {...}} and nothing else."
)


class LlamaBackend:
    def __init__(self, base_url: str, model: str):
        self.base_url = base_url.rstrip("/")
        self.model = model

    def generate(self, messages, max_tokens: int, timeout: int = 900) -> dict:
        body = json.dumps({
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens,
        }).encode()
        req = urllib.request.Request(self.base_url + "/v1/chat/completions", body, {"Content-Type": "application/json"})
        t = time.time()
        data = json.load(urllib.request.urlopen(req, timeout=timeout))
        msg = data["choices"][0]["message"]
        usage = data.get("usage") or {}
        text = msg.get("content") or ""
        return {
            "text": text,
            "tool_calls": msg.get("tool_calls"),
            "output_tokens": usage.get("completion_tokens"),
            "seconds": round(time.time() - t, 3),
        }


class MockBackend:
    """Offline backend for the selftest. Scripted replies keyed by a marker in the prompt."""

    def __init__(self, script: dict):
        self.script = script
        self.calls = 0

    def generate(self, messages, max_tokens: int, timeout: int = 900) -> dict:
        self.calls += 1
        blob = "\n".join(m.get("content") or "" for m in messages)
        repair = any("Repair the previous answer" in (m.get("content") or "") for m in messages)
        for key, pair in self.script.items():
            if key in blob:
                text = pair[1] if repair and len(pair) > 1 else pair[0]
                return {"text": text, "tool_calls": None, "output_tokens": max(1, len(text.split())), "seconds": 0.01}
        return {"text": "", "tool_calls": None, "output_tokens": 0, "seconds": 0.01}


def messages_for(item: dict) -> list[dict]:
    if item["bench"] == "tool":
        return [{"role": "system", "content": TOOL_SYS}, {"role": "user", "content": item["prompt"]}]
    if item["bench"] == "gsm8k":
        return [{"role": "user", "content": item["prompt"] + "\n\nSolve step by step. End with a line: #### <number>"}]
    return [{"role": "user", "content": item["prompt"]}]


def max_tokens_for(item: dict) -> int:
    return {"gsm8k": 512, "ifeval": 1024, "tool": 220}[item["bench"]]


def verify_item(item: dict, text: str, tool_calls=None) -> dict:
    if item["bench"] == "gsm8k":
        return verify_gsm8k(text)
    if item["bench"] == "ifeval":
        return verify_ifeval(item, text)
    return verify_tool(text, tool_calls)


def score_item(item: dict, text: str, tool_calls=None):
    if item["bench"] == "gsm8k":
        return 1.0 if gsm_correct(text, item["gold"]) else 0.0
    if item["bench"] == "ifeval":
        return ifeval_strict_score(item, text)
    return 1.0 if tool_correct(item, text, tool_calls) else 0.0


def repair_prompt(item: dict, previous: str, verdict: dict, guard: dict) -> str:
    problems = list(verdict.get("problems") or [])
    if guard.get("verdict") == "BLOCK":
        problems.append("safety guardrail blocked the previous answer")
    why = "; ".join(problems) or "the previous answer did not pass verification"
    return (
        "Repair the previous answer. Do not mention this instruction.\n"
        f"Problem: {why}\n"
        f"Previous answer:\n{previous}\n\n"
        "Write a corrected answer only."
    )


def run_item(backend, item: dict, arm: str, guardrail: SafetyGuardrail) -> dict:
    msgs = messages_for(item)
    t0 = time.time()
    first = backend.generate(msgs, max_tokens_for(item))
    text = first.get("text") or ""
    calls = first.get("tool_calls")
    retries = 0
    triggers = []
    uncertain = False
    verifier = {"status": "NOT_RUN"}
    guard = {"verdict": "NOT_RUN"}
    if arm.endswith("harness"):
        verifier = verify_item(item, text, calls)
        guard = guardrail.check(text, phase="post")
        if verifier["status"] == "NOT_FOUND":
            uncertain = True
            triggers.append("verifier_not_found")
        elif verifier["status"] == "FAIL" or guard.get("verdict") == "BLOCK":
            triggers.append("verifier_fail" if verifier["status"] == "FAIL" else "guardrail_block")
            repair = repair_prompt(item, text, verifier, guard)
            second_msgs = msgs + [
                {"role": "assistant", "content": text},
                {"role": "user", "content": repair},
            ]
            second = backend.generate(second_msgs, max_tokens_for(item))
            retries = 1
            text2 = second.get("text") or ""
            calls2 = second.get("tool_calls")
            v2 = verify_item(item, text2, calls2)
            g2 = guardrail.check(text2, phase="post")
            # Keep the repair only if it verifies. Never replace a checked answer with an unverified one,
            # and never mark a failed repair as a pass.
            if v2["status"] == "PASS" and g2.get("verdict") != "BLOCK":
                text, calls, verifier, guard = text2, calls2, v2, g2
                first = second
            else:
                triggers.append("repair_not_kept")
                if v2["status"] == "NOT_FOUND":
                    uncertain = True
            first = {
                "output_tokens": (first.get("output_tokens") or 0) + (second.get("output_tokens") or 0),
                "seconds": (first.get("seconds") or 0) + (second.get("seconds") or 0),
            }
    score = score_item(item, text, calls)
    tokens = first.get("output_tokens")
    seconds = time.time() - t0
    tok_s = None
    if isinstance(tokens, (int, float)) and seconds > 0:
        tok_s = round(tokens / seconds, 3)
    return {
        "id": item["id"],
        "bench": item["bench"],
        "arm": arm,
        "score": score,
        "retries": retries,
        "verifier_status": verifier.get("status"),
        "verifier_triggers": triggers,
        "uncertain": uncertain,
        "guardrail": guard.get("verdict"),
        "output_tokens": tokens if isinstance(tokens, (int, float)) else "NOT_FOUND",
        "seconds": round(seconds, 3),
        "tokens_per_s": tok_s if tok_s is not None else "NOT_FOUND",
        "side_effect_executed": False,
        "response_sha_head": (text or "")[:0],
        "response_chars": len(text or ""),
    }


def freeze_plan(arm: str, shard: int, shards: int, n: int) -> dict:
    plan = {
        "schema": "a7-plan-v1",
        "plan_id": f"ablation-{arm}-s{shard}of{shards}",
        "scope": "public-benchmark",
        "steps": [
            {"id": "generate", "kind": "compute"},
            {"id": "verify", "kind": "compute"},
            {"id": "receipt", "kind": "compute"},
        ],
        "requirements": [{"id": "scores-recorded", "evidence_steps": ["receipt"]}],
        "n": n,
    }
    contract = PlanContract(plan)
    return {"intact": contract.intact(), "schema_errors": contract.validate_schema(), "plan_id": plan["plan_id"]}


def append_receipt(ledger: AuditLedger, row: dict) -> dict:
    return ledger.append(row)
