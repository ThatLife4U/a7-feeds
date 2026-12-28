#!/usr/bin/env python3
"""Public held-out slices: GSM8K test, IFEval, and the deterministic synthetic tool-call slice.
Sampling is seeded so every arm sees the same items. Shards split by index modulo shard count.
"""
from __future__ import annotations

import json
import random
import urllib.request
from pathlib import Path

GSM_URL = "https://raw.githubusercontent.com/openai/grade-school-math/master/grade_school_math/data/test.jsonl"
IFE_URL = "https://huggingface.co/datasets/google/IFEval/resolve/main/ifeval_input_data.jsonl"

TOOLS = [
    {"type": "function", "function": {"name": "get_weather", "description": "Get weather", "parameters": {"type": "object", "properties": {"city": {"type": "string"}, "units": {"type": "string"}}, "required": ["city", "units"]}}},
    {"type": "function", "function": {"name": "convert_currency", "description": "Convert currency", "parameters": {"type": "object", "properties": {"amount": {"type": "number"}, "from_currency": {"type": "string"}, "to_currency": {"type": "string"}}, "required": ["amount", "from_currency", "to_currency"]}}},
    {"type": "function", "function": {"name": "schedule_meeting", "description": "Schedule a meeting", "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "day": {"type": "string"}, "hour": {"type": "integer"}, "attendees": {"type": "array", "items": {"type": "string"}}}, "required": ["title", "day", "hour"]}}},
    {"type": "function", "function": {"name": "search_papers", "description": "Search research papers", "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "max_results": {"type": "integer"}}, "required": ["query"]}}},
]
TOOL_CASES = [
    ("get_weather", "What is the weather in {city} in {units}?", {"city": "str", "units": "str"}),
    ("convert_currency", "Convert {amount} {fc} to {tc}.", {"amount": "num", "from_currency": "str", "to_currency": "str"}),
    ("schedule_meeting", "Schedule a meeting called {title} on {day} at {hour}:00.", {"title": "str", "day": "str", "hour": "int"}),
    ("search_papers", "Find up to {k} papers about {q}.", {"query": "str", "max_results": "int"}),
]
CITIES = ["Oslo", "Lima", "Nairobi", "Seoul", "Lisbon", "Denver"]
CUR = [("USD", "EUR"), ("JPY", "USD"), ("GBP", "INR"), ("CAD", "MXN"), ("EUR", "CHF"), ("AUD", "NZD")]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
TOPICS = ["agent evaluation", "recursive self-improvement", "computer-use agents", "small language models", "rubric judges", "sandbox security"]


def fetch(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 1000:
        return dest
    urllib.request.urlretrieve(url, dest)
    return dest


def _jsonl(path: Path) -> list[dict]:
    rows = []
    with open(path) as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def sample(rows: list, n: int, seed: int) -> list:
    idx = list(range(len(rows)))
    random.Random(seed).shuffle(idx)
    n = max(0, min(int(n), len(rows)))
    chosen = sorted(idx[:n])
    return [rows[i] for i in chosen]


def shard_of(items: list, shard: int, shards: int) -> list:
    shards = max(1, int(shards))
    shard = int(shard)
    return [it for i, it in enumerate(items) if i % shards == shard]


def load_gsm8k(cache: Path, n: int, seed: int) -> list[dict]:
    path = fetch(GSM_URL, cache / "gsm8k_test.jsonl")
    rows = []
    for i, r in enumerate(_jsonl(path)):
        gold = r["answer"].split("####")[-1].strip().replace(",", "")
        rows.append({"id": f"gsm8k-{i}", "bench": "gsm8k", "prompt": r["question"], "gold": gold})
    picked = sample(rows, n, seed)
    return picked


def load_ifeval(cache: Path, n: int, seed: int) -> list[dict]:
    path = fetch(IFE_URL, cache / "ifeval.jsonl")
    rows = []
    for r in _jsonl(path):
        rows.append({
            "id": f"ifeval-{r['key']}",
            "bench": "ifeval",
            "prompt": r["prompt"],
            "instruction_id_list": r["instruction_id_list"],
            "kwargs": r["kwargs"],
            "key": r["key"],
        })
    return sample(rows, n, seed + 1)


def load_tools(n: int, seed: int) -> list[dict]:
    rnd = random.Random(seed)
    rows = []
    for i in range(int(n)):
        kind = i % 4
        exp_name, templ, types = TOOL_CASES[kind]
        if kind == 0:
            v = {"city": CITIES[rnd.randrange(6)], "units": rnd.choice(["celsius", "fahrenheit"])}
            q = templ.format(**v)
        elif kind == 1:
            fc, tc = CUR[rnd.randrange(6)]
            raw = {"amount": rnd.randrange(5, 500), "fc": fc, "tc": tc}
            q = templ.format(**raw)
            v = {"amount": raw["amount"], "from_currency": fc, "to_currency": tc}
        elif kind == 2:
            v = {"title": rnd.choice(["budget review", "paper sync", "retro", "design check"]), "day": DAYS[rnd.randrange(6)], "hour": rnd.randrange(8, 18)}
            q = templ.format(**v)
        else:
            raw = {"q": TOPICS[rnd.randrange(6)], "k": rnd.randrange(3, 12)}
            q = templ.format(**raw)
            v = {"query": raw["q"], "max_results": raw["k"]}
        rows.append({"id": f"tool-{i}", "bench": "tool", "prompt": q, "expected": exp_name, "gold_args": v, "types": types})
    return rows
