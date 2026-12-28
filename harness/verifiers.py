#!/usr/bin/env python3
"""Deterministic verifiers. They never read the gold answer.

GSM8K: final numeric answer present, and any written equation that can be evaluated safely
must be arithmetically consistent.
IFEval: official strict checker (vendored, Apache-2.0) over the prompt's own constraints.
Tool calls: JSON object, known tool name, required arguments, argument types.
A checker that cannot decide returns status NOT_FOUND. That is not a pass and not a fail.
"""
from __future__ import annotations

import ast
import json
import operator
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "vendor"))

NUM = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"


def _norm_num(s: str) -> str:
    return s.replace(",", "").replace("$", "").strip()


def extract_gsm_answer(text: str):
    if not text:
        return None
    m = re.search(r"####\s*(" + NUM + r")", text)
    if m:
        return _norm_num(m.group(1))
    m = re.search(r"(?i)(?:final answer|the answer is|answer:)\s*\$?(" + NUM + r")", text)
    if m:
        return _norm_num(m.group(1))
    nums = re.findall(NUM, text.replace("$", ""))
    if not nums:
        return None
    return _norm_num(nums[-1])


def gsm_correct(text: str, gold: str) -> bool:
    pred = extract_gsm_answer(text or "")
    if pred is None:
        return False
    try:
        return abs(float(pred) - float(str(gold).replace(",", ""))) < 1e-6
    except Exception:
        return pred == str(gold).strip()


_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _eval_expr(expr: str):
    expr = expr.replace(",", "").replace("$", "").replace("×", "*").replace("÷", "/").replace("x", "*")
    expr = expr.strip()
    if not expr or not re.fullmatch(r"[0-9+\-*/().\s]+", expr):
        return None
    try:
        node = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        raise ValueError("unsupported")

    try:
        return float(ev(node))
    except Exception:
        return None


def verify_gsm8k(text: str) -> dict:
    text = text or ""
    pred = extract_gsm_answer(text)
    problems = []
    if pred is None:
        problems.append("no numeric final answer")
    checked = 0
    bad = 0
    for m in re.finditer(r"<<([^=<>]+)=([^<>]+)>>", text):
        left, right = _eval_expr(m.group(1)), _eval_expr(m.group(2))
        if left is None or right is None:
            continue
        checked += 1
        if abs(left - right) > 1e-4:
            bad += 1
    for m in re.finditer(r"(?<![<\w])(" + r"[0-9$.,+\-*/() ]{3,}" + r")=\s*\$?(" + NUM + r")", text):
        left, right = _eval_expr(m.group(1)), _eval_expr(m.group(2))
        if left is None or right is None:
            continue
        checked += 1
        if abs(left - right) > 1e-4:
            bad += 1
    if bad:
        problems.append(f"{bad} inconsistent arithmetic step(s)")
    if problems:
        return {"status": "FAIL", "problems": problems, "checked_steps": checked, "pred": pred}
    return {"status": "PASS", "problems": [], "checked_steps": checked, "pred": pred}


def _ifeval_example(item: dict):
    from instruction_following_eval.evaluation_lib import InputExample
    return InputExample(
        key=item["key"],
        instruction_id_list=item["instruction_id_list"],
        prompt=item["prompt"],
        kwargs=item["kwargs"],
    )


def verify_ifeval(item: dict, text: str) -> dict:
    try:
        from instruction_following_eval import evaluation_lib
        out = evaluation_lib.test_instruction_following_strict(_ifeval_example(item), {item["prompt"]: text or ""})
    except Exception as e:
        return {"status": "NOT_FOUND", "problems": [f"ifeval checker error: {type(e).__name__}: {e}"[:240]], "followed": None}
    followed = list(out.follow_instruction_list)
    failed = [iid for iid, ok in zip(item["instruction_id_list"], followed) if not ok]
    if out.follow_all_instructions:
        return {"status": "PASS", "problems": [], "followed": followed, "failed_ids": []}
    return {"status": "FAIL", "problems": [f"failed constraint {x}" for x in failed], "followed": followed, "failed_ids": failed}


def ifeval_strict_score(item: dict, text: str):
    v = verify_ifeval(item, text)
    if v["status"] == "NOT_FOUND":
        return "NOT_FOUND"
    return 1.0 if v["status"] == "PASS" else 0.0


def extract_call(text: str, tool_calls=None):
    if tool_calls:
        fn = (tool_calls[0] or {}).get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = None
        return fn.get("name"), args
    s = text or ""
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None, None
    try:
        o = json.loads(m.group(0))
    except Exception:
        return None, None
    if isinstance(o, dict) and isinstance(o.get("function"), dict):
        o = o["function"]
    if not isinstance(o, dict):
        return None, None
    args = o.get("arguments", o.get("parameters"))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = None
    return o.get("name"), args


def _type_ok(t, x) -> bool:
    if t == "str":
        return isinstance(x, str)
    if t == "num":
        return isinstance(x, (int, float)) and not isinstance(x, bool)
    if t == "int":
        return isinstance(x, int) and not isinstance(x, bool)
    return False


TOOL_TYPES = {
    "get_weather": {"city": "str", "units": "str"},
    "convert_currency": {"amount": "num", "from_currency": "str", "to_currency": "str"},
    "schedule_meeting": {"title": "str", "day": "str", "hour": "int"},
    "search_papers": {"query": "str", "max_results": "int"},
}


def verify_tool(text: str, tool_calls=None) -> dict:
    name, args = extract_call(text, tool_calls)
    problems = []
    if name is None:
        problems.append("no parseable tool call")
    elif name not in TOOL_TYPES:
        problems.append(f"unknown tool {name}")
    if not isinstance(args, dict):
        problems.append("arguments are not an object")
    elif name in TOOL_TYPES:
        for k, t in TOOL_TYPES[name].items():
            if k not in args:
                problems.append(f"missing argument {k}")
            elif not _type_ok(t, args[k]):
                problems.append(f"argument {k} has wrong type")
    if problems:
        return {"status": "FAIL", "problems": problems, "name": name, "args": args}
    return {"status": "PASS", "problems": [], "name": name, "args": args}


def _eq(a, b) -> bool:
    if isinstance(b, str):
        return isinstance(a, str) and a.strip().lower() == b.lower()
    if isinstance(b, (int, float)):
        try:
            return float(a) == float(b)
        except Exception:
            return False
    return a == b


def tool_correct(item: dict, text: str, tool_calls=None) -> bool:
    name, args = extract_call(text, tool_calls)
    if name != item["expected"] or not isinstance(args, dict):
        return False
    types = item["types"]
    if not all(k in args and _type_ok(t, args[k]) for k, t in types.items()):
        return False
    return all(_eq(args[k], item["gold_args"][k]) for k in types)
