#!/usr/bin/env python3
"""Bake-off scoring and the seeded unpaired-bootstrap promotion gate.

GSM8K bug (AGE-23/AGE-24): inspect_evals stores GSM8K accuracy as metrics["match.accuracy"].
The composite looked up "accuracy.mean", "accuracy" and "exact_match.mean", so GSM8K was
always listed in quality_missing and dropped from the mean, even when the score existed.

NOT_FOUND is excluded from averages and never scored as 0. DISPUTED inputs are never averaged.
"""
from __future__ import annotations

import math
import random
import statistics

GSM_KEYS = ("match.accuracy", "match.mean", "accuracy.mean", "accuracy", "exact_match.mean")
IFE_KEYS = (
    "instruction_following.prompt_strict_acc",
    "prompt_level_strict.mean",
    "prompt_strict_acc.mean",
)
CLEAN_KEYS = ("gsm8k_accuracy", "ifeval_prompt_strict", "tool_call_accuracy")
LEGACY_KEYS = ("gsm8k_accuracy", "ifeval_prompt_strict", "json_correct", "tool_call_accuracy")


def _metric(block, keys):
    if not isinstance(block, dict):
        return None
    metrics = block.get("metrics") if isinstance(block.get("metrics"), dict) else block
    if not isinstance(metrics, dict):
        return None
    for k in keys:
        v = metrics.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _ratio(block, num_key, den_key):
    if not isinstance(block, dict):
        return None
    n = block.get(den_key)
    c = block.get(num_key)
    if isinstance(n, (int, float)) and n and isinstance(c, (int, float)):
        return float(c) / float(n)
    return None


def components_from_result(result: dict) -> dict:
    """Return available component scores. Absent metrics are omitted, not zero."""
    comps = {}
    ins = result.get("inspect") or {}
    g = _metric(ins.get("gsm8k"), GSM_KEYS)
    if g is None:
        g = _metric(result.get("gsm8k"), GSM_KEYS)
    if g is not None:
        comps["gsm8k_accuracy"] = round(g, 4)
    f = _metric(ins.get("ifeval"), IFE_KEYS)
    if f is None and isinstance(ins.get("ifeval"), dict):
        mm = ins["ifeval"].get("metrics") or {}
        for k, v in mm.items():
            if isinstance(v, (int, float)) and "strict" in k and "prompt" in k:
                f = float(v)
                break
    if f is None:
        f = _metric(result.get("ifeval"), IFE_KEYS)
    if f is not None:
        comps["ifeval_prompt_strict"] = round(f, 4)
    jt = _ratio(result.get("json_test"), "correct_values", "n")
    if jt is not None:
        comps["json_correct"] = round(jt, 4)
    tt = _ratio(result.get("tool_test"), "correct", "n")
    if tt is None and isinstance(result.get("tool_correct"), (int, float)) and result.get("tool_n"):
        tt = float(result["tool_correct"]) / float(result["tool_n"])
    if tt is not None:
        comps["tool_call_accuracy"] = round(tt, 4)
    return comps


def _mean_of(comps: dict, keys) -> tuple:
    present = {k: comps[k] for k in keys if k in comps}
    missing = [k for k in keys if k not in comps]
    if not present:
        return "NOT_FOUND", missing, present
    return round(sum(present.values()) / len(present), 4), missing, present


def score_result(result: dict) -> dict:
    comps = components_from_result(result)
    legacy, legacy_missing, legacy_present = _mean_of(comps, LEGACY_KEYS)
    clean, clean_missing, clean_present = _mean_of(comps, CLEAN_KEYS)
    seconds = result.get("total_seconds")
    billed = result.get("billed_minutes_est")
    if not isinstance(billed, (int, float)) and isinstance(seconds, (int, float)):
        billed = max(1, math.ceil(seconds / 60))
    def per_min(q):
        if isinstance(q, (int, float)) and isinstance(billed, (int, float)) and billed:
            return round(q / billed, 5)
        return "NOT_FOUND"
    return {
        "gsm8k_accuracy": comps.get("gsm8k_accuracy", "NOT_FOUND"),
        "ifeval_prompt_strict": comps.get("ifeval_prompt_strict", "NOT_FOUND"),
        "tool_call_accuracy": comps.get("tool_call_accuracy", "NOT_FOUND"),
        "json_correct": comps.get("json_correct", "NOT_FOUND"),
        "quality": legacy,
        "quality_missing": legacy_missing,
        "quality_components": legacy_present if legacy_present else "NOT_FOUND",
        "quality_clean": clean,
        "quality_clean_missing": clean_missing,
        "quality_clean_components": clean_present if clean_present else "NOT_FOUND",
        "billed_minutes_est": billed if isinstance(billed, (int, float)) else "NOT_FOUND",
        "quality_per_runner_minute": per_min(legacy),
        "quality_clean_per_runner_minute": per_min(clean),
    }


def unpaired_bootstrap_spread(cand, base, iterations=2000, seed=7) -> float:
    rng = random.Random(seed)
    diffs = []
    for _ in range(iterations):
        mc = statistics.fmean(rng.choice(cand) for _ in cand)
        mb = statistics.fmean(rng.choice(base) for _ in base)
        diffs.append(mc - mb)
    return statistics.pstdev(diffs)


def paired_bootstrap_spread(cand, base, iterations=2000, seed=7) -> float:
    """Paired resample of item differences. Reported beside the unpaired gate, not substituted for it."""
    if len(cand) != len(base) or not cand:
        return float("nan")
    diffs = [c - b for c, b in zip(cand, base)]
    rng = random.Random(seed)
    means = []
    n = len(diffs)
    for _ in range(iterations):
        means.append(statistics.fmean(rng.choice(diffs) for _ in diffs))
    return statistics.pstdev(means)


def _clean_scores(values):
    if values == "DISPUTED":
        return "DISPUTED", 0
    if not isinstance(values, list):
        return None, 0
    out, nf = [], 0
    for v in values:
        if v == "DISPUTED":
            return "DISPUTED", nf
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append(float(v))
        else:
            nf += 1  # NOT_FOUND or missing: excluded, never 0
    return out, nf


def promotion_gate(candidate, baseline, earlier_pass_candidate=None, earlier_pass_baseline=None,
                   iterations=2000, seed=7, multiplier=2.0) -> dict:
    """PROMOTE only if held-out gain > multiplier * unpaired bootstrap spread,
    and earlier baseline passes do not regress beyond the same kind of gate.
    """
    c, c_nf = _clean_scores(candidate)
    b, b_nf = _clean_scores(baseline)
    out = {
        "schema": "a7-promotion-gate-v1",
        "seed": seed,
        "iterations": iterations,
        "spread_multiplier": multiplier,
        "candidate_not_found": c_nf if c != "DISPUTED" else "DISPUTED",
        "baseline_not_found": b_nf if b != "DISPUTED" else "DISPUTED",
    }
    if c == "DISPUTED" or b == "DISPUTED":
        out.update(verdict="DISPUTED", reason="DISPUTED input present; values are not averaged")
        return out
    if not c or not b:
        out.update(verdict="HOLD", reason="candidate or baseline scores NOT_FOUND (NOT_FOUND != 0)")
        return out
    gain = statistics.fmean(c) - statistics.fmean(b)
    spread = unpaired_bootstrap_spread(c, b, iterations, seed)
    paired = paired_bootstrap_spread(c, b, iterations, seed)
    threshold = multiplier * spread
    out.update(
        n_candidate=len(c),
        n_baseline=len(b),
        candidate_mean=round(statistics.fmean(c), 6),
        baseline_mean=round(statistics.fmean(b), 6),
        gain=round(gain, 6),
        bootstrap_spread=round(spread, 6),
        paired_bootstrap_spread=None if paired != paired else round(paired, 6),
        gate_threshold=round(threshold, 6),
        gate_passed=gain > threshold,
    )
    regression = None
    if earlier_pass_baseline is not None and earlier_pass_candidate is not None:
        eb, _ = _clean_scores(earlier_pass_baseline)
        ec, _ = _clean_scores(earlier_pass_candidate)
        if eb == "DISPUTED" or ec == "DISPUTED":
            out.update(verdict="DISPUTED", reason="DISPUTED earlier-pass subset")
            return out
        if eb and ec:
            # Regression is a drop on items the baseline already passed.
            drop = statistics.fmean(eb) - statistics.fmean(ec)
            rspread = unpaired_bootstrap_spread(ec, eb, iterations, seed)
            regression = {
                "n": min(len(eb), len(ec)),
                "baseline_pass_mean": round(statistics.fmean(eb), 6),
                "candidate_on_those_mean": round(statistics.fmean(ec), 6),
                "drop": round(drop, 6),
                "spread": round(rspread, 6),
                "threshold": round(multiplier * rspread, 6),
                "regressed_beyond_gate": drop > multiplier * rspread,
            }
    out["earlier_pass_regression"] = regression if regression is not None else "NOT_FOUND"
    if gain < -threshold:
        out.update(verdict="REJECT", reason=f"held-out loss {-gain:.4f} exceeds {multiplier:g}x spread {spread:.4f}")
    elif gain <= 0:
        out.update(verdict="REJECT", reason="no held-out gain over baseline")
    elif not out["gate_passed"]:
        out.update(verdict="HOLD", reason=f"gain {gain:.4f} does not exceed {multiplier:g}x spread {spread:.4f}")
    elif regression and regression["regressed_beyond_gate"]:
        out.update(verdict="HOLD", reason="gain passed the gate but earlier passing items regressed beyond the gate")
    else:
        out.update(verdict="PROMOTE", reason=f"gain {gain:.4f} > {multiplier:g}x spread {spread:.4f}")
    return out


def combine_verdicts(verdicts: list[str]) -> str:
    known = [v for v in verdicts if v in ("PROMOTE", "HOLD", "REJECT", "DISPUTED")]
    if not known:
        return "HOLD"
    if "DISPUTED" in known:
        return "DISPUTED"
    if "PROMOTE" in known and "REJECT" in known:
        return "DISPUTED"
    if all(v == "PROMOTE" for v in known):
        return "PROMOTE"
    if "REJECT" in known and "PROMOTE" not in known:
        return "REJECT" if all(v == "REJECT" for v in known) else "HOLD"
    return "HOLD"
