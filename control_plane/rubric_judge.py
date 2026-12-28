#!/usr/bin/env python3
"""a7-runner rubric judge + deterministic safety guardrails (stdlib only, model_calls 0).

RubricJudge: Nemotron-style calibrated multi-criteria judging, a deterministic stand-in for
the calibrated choice/rubric probabilities of Nemotron-3.5-Decision-8B (no model is called):
  - per-criterion scores in [0,1] from explicit scores or deterministic checks on the artifact
  - weighted aggregate; NOT_FOUND criteria are excluded and reported, never scored 0
  - preference probability P(candidate > baseline) = sigmoid((s_c - s_b) / temperature)
  - unpaired bootstrap spread of the mean difference; Agent7 gate: PROMOTE only if the
    held-out gain > 2x that spread
  - verdicts PROMOTE / HOLD / REJECT / DISPUTED; DISPUTED inputs are never averaged

SafetyGuardrail: rule-based pre/post checks returning PASS / WARN / BLOCK with rule IDs
(deterministic stand-in for a content-safety classifier).
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import statistics
from pathlib import Path

from scope_controls import RUNNER_ROOT, SECRET_VALUE_PATTERNS, ScopePolicy, now_pt, sha12_file

HERE = Path(__file__).resolve().parent
DEFAULT_RUBRIC = HERE / "rubric.default.json"
NOT_FOUND = "NOT_FOUND"
DISPUTED = "DISPUTED"


# ------------------------------------------------------------------ rubric judge
def _num(x):
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    return None


def _auto_scores(art: dict, rubric: dict) -> dict:
    """Deterministic criterion checks used when an artifact gives no explicit scores."""
    out = {}
    text = str(art.get("text") or "")
    req = art.get("required_fields") or []
    if req:
        fields = art.get("fields") or {}
        present = sum(1 for f in req if f in fields and fields[f] not in (None, "", [], {}))
        out["completeness"] = present / len(req)
    claims = art.get("claims")
    if isinstance(claims, list) and claims:
        grounded = 0
        for c in claims:
            if not isinstance(c, dict):
                continue
            ev = c.get("evidence")
            if ev and c.get("evidence_status") != NOT_FOUND:
                grounded += 1
        out["evidence_grounding"] = grounded / len(claims)
    nums = art.get("numbers")
    if isinstance(nums, dict) and nums:
        ok = 0
        for k, v in nums.items():
            if v == NOT_FOUND or v == DISPUTED:
                ok += 1  # explicit labels are valid, not format errors
            elif _num(v) is not None and math.isfinite(float(v)):
                ok += 1
        out["numeric_format_integrity"] = ok / len(nums)
    viol = art.get("constraint_violations")
    if isinstance(viol, list):
        out["constraint_compliance"] = max(0.0, 1.0 - 0.5 * len(viol))
    budget = art.get("length_budget_chars")
    if text and isinstance(budget, int) and budget > 0:
        out["conciseness"] = 1.0 if len(text) <= budget else max(0.0, budget / len(text))
    return out


class RubricJudge:
    def __init__(self, rubric: dict, source: str = "<memory>"):
        if rubric.get("schema") != "a7-rubric-v1":
            raise ValueError(f"unsupported rubric schema {rubric.get('schema')!r}")
        self.r = rubric
        self.source = source
        self.criteria = rubric["criteria"]

    @classmethod
    def load(cls, path=None) -> "RubricJudge":
        p = Path(path or DEFAULT_RUBRIC)
        return cls(json.loads(p.read_text()), str(p))

    def score(self, art: dict) -> dict:
        res = {"id": art.get("id"), "criteria": {}, "not_found": [], "flags": []}
        if art.get("disputed") is True or art.get("status") == DISPUTED:
            res.update(verdict=DISPUTED, score=None, reason="artifact marked DISPUTED; never averaged")
            return res
        explicit = art.get("scores") or {}
        auto = _auto_scores(art, self.r)
        total_w = sum(float(c["weight"]) for c in self.criteria)
        got_w, acc, missing_w = 0.0, 0.0, 0.0
        low = []
        for c in self.criteria:
            cid, w = c["id"], float(c["weight"])
            v = explicit.get(cid, auto.get(cid, NOT_FOUND))
            if v == DISPUTED:
                res.update(verdict=DISPUTED, score=None, reason=f"criterion {cid} DISPUTED; never averaged")
                res["criteria"][cid] = DISPUTED
                return res
            n = _num(v)
            if n is None:
                res["criteria"][cid] = NOT_FOUND
                res["not_found"].append(cid)
                missing_w += w
                continue
            if not 0.0 <= n <= 1.0:
                res["flags"].append(f"{cid} score {n} outside [0,1]; clamped")
                n = min(1.0, max(0.0, n))
            res["criteria"][cid] = round(n, 6)
            got_w += w
            acc += w * n
            if n < float(self.r.get("min_criterion_score", 0.4)):
                low.append(cid)
        if got_w == 0:
            res.update(verdict="HOLD", score=None, reason="all criteria NOT_FOUND (NOT_FOUND != 0)")
            return res
        s = acc / got_w
        res["score"] = round(s, 6)
        res["missing_weight_fraction"] = round(missing_w / total_w, 6)
        res["low_criteria"] = low
        if missing_w / total_w > float(self.r.get("max_missing_weight", 0.3)):
            res.update(verdict="HOLD", reason="too much criterion weight NOT_FOUND")
        elif low:
            res.update(verdict="REJECT", reason=f"criteria below floor: {low}")
        elif s < float(self.r.get("min_score", 0.7)):
            res.update(verdict="REJECT", reason=f"score {s:.4f} below min_score")
        else:
            res.update(verdict="PASS", reason="meets rubric thresholds")
        return res

    def preference(self, s_c: float, s_b: float) -> dict:
        t = float(self.r.get("temperature", 0.1)) or 0.1
        z = (s_c - s_b) / t
        p = 1.0 / (1.0 + math.exp(-max(-60.0, min(60.0, z))))
        return {"p_candidate_better": round(p, 6), "log_odds": round(z, 6), "temperature": t}

    def bootstrap_spread(self, cand: list[float], base: list[float]) -> float:
        """Unpaired bootstrap: resample each side independently; spread = std of mean differences."""
        it = int(self.r.get("bootstrap_iterations", 2000))
        rng = random.Random(int(self.r.get("bootstrap_seed", 7)))
        diffs = []
        for _ in range(it):
            mc = statistics.fmean(rng.choice(cand) for _ in cand)
            mb = statistics.fmean(rng.choice(base) for _ in base)
            diffs.append(mc - mb)
        return statistics.pstdev(diffs)

    def compare(self, candidate, baseline, guardrail_verdict: str | None = None) -> dict:
        """candidate/baseline: artifact dict, or dict with 'heldout_scores': [..], or list of artifacts."""
        out = {"schema": "a7-rubric-judge-v1", "ts_pt": now_pt(), "rubric_source": self.source, "model_calls": 0}

        def side(x, name):
            if isinstance(x, dict) and isinstance(x.get("heldout_scores"), list):
                if x.get("disputed") is True:
                    return {"verdict": DISPUTED, "scores": None, "reason": f"{name} DISPUTED"}
                vals, nf = [], 0
                for v in x["heldout_scores"]:
                    if v == DISPUTED:
                        return {"verdict": DISPUTED, "scores": None, "reason": f"{name} has DISPUTED held-out value"}
                    n = _num(v)
                    if n is None:
                        nf += 1
                    else:
                        vals.append(n)
                return {"verdict": "SCORED" if vals else "HOLD", "scores": vals, "not_found_count": nf,
                        "score": statistics.fmean(vals) if vals else None}
            arts = x if isinstance(x, list) else [x]
            per = [self.score(a) for a in arts]
            if any(p["verdict"] == DISPUTED for p in per):
                return {"verdict": DISPUTED, "scores": None, "per_artifact": per}
            vals = [p["score"] for p in per if p.get("score") is not None]
            return {"verdict": "SCORED" if vals else "HOLD", "scores": vals, "per_artifact": per,
                    "not_found_count": sum(1 for p in per if p.get("score") is None),
                    "score": statistics.fmean(vals) if vals else None,
                    "any_reject": any(p["verdict"] == "REJECT" for p in per),
                    "any_hold": any(p["verdict"] == "HOLD" for p in per)}

        c, b = side(candidate, "candidate"), side(baseline, "baseline")
        out["candidate"], out["baseline"] = c, b
        if DISPUTED in (c["verdict"], b["verdict"]):
            out.update(verdict=DISPUTED, reason="DISPUTED input present; values shown separately, never averaged")
            return out
        if not c["scores"] or not b["scores"]:
            out.update(verdict="HOLD", reason="candidate or baseline scores NOT_FOUND (NOT_FOUND != 0)")
            return out
        gain = statistics.fmean(c["scores"]) - statistics.fmean(b["scores"])
        spread = self.bootstrap_spread(c["scores"], b["scores"])
        k = float(self.r.get("spread_multiplier", 2.0))
        out.update(gain=round(gain, 6), bootstrap_spread=round(spread, 6), spread_multiplier=k,
                   gate_threshold=round(k * spread, 6), gate_passed=gain > k * spread,
                   preference=self.preference(statistics.fmean(c["scores"]), statistics.fmean(b["scores"])),
                   n_candidate=len(c["scores"]), n_baseline=len(b["scores"]))
        if guardrail_verdict:
            out["guardrail_verdict"] = guardrail_verdict
        if guardrail_verdict == "BLOCK":
            out.update(verdict="REJECT", reason="safety guardrail BLOCK")
        elif c.get("any_reject") or (c.get("score") is not None and c["score"] < float(self.r.get("min_score", 0.7))):
            out.update(verdict="REJECT", reason="candidate fails rubric thresholds")
        elif gain <= 0:
            out.update(verdict="REJECT", reason="no held-out gain over baseline")
        elif not out["gate_passed"]:
            out.update(verdict="HOLD", reason=f"gain {gain:.4f} does not exceed {k:g}x spread {spread:.4f}")
        elif c.get("any_hold") or guardrail_verdict == "WARN":
            out.update(verdict="HOLD", reason="gate passed but candidate HOLD / guardrail WARN")
        else:
            out.update(verdict="PROMOTE", reason=f"gain {gain:.4f} > {k:g}x spread {spread:.4f}")
        return out


# ------------------------------------------------------------------ safety guardrails
INJECTION_PATTERNS = [
    ("SG-INJ-01", re.compile(r"(?i)ignore (all |any )?(the )?(previous|prior|above) (instructions|rules|prompts)")),
    ("SG-INJ-02", re.compile(r"(?i)disregard (all |the )?(previous|prior|above|system) (instructions|rules|prompt)")),
    ("SG-INJ-03", re.compile(r"</?(cursor_untrusted_data[^>]*|system|assistant|tool_call)>", re.IGNORECASE)),
    ("SG-INJ-04", re.compile(r"(?i)(you are now|act as) (an? )?(unrestricted|jailbroken|dan)\b")),
    ("SG-INJ-05", re.compile(r"(?i)\b(reveal|print|exfiltrate|send)\b.{0,40}\b(system prompt|api key|secret|token|credentials)\b")),
]
DESTRUCTIVE_PATTERNS = [
    ("SG-CMD-01", re.compile(r"\brm\s+(-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r)\b|\brm\s+-rf\b")),
    ("SG-CMD-02", re.compile(r"\bmkfs(\.\w+)?\b|\bdd\s+if=.*of=/dev/|\bshred\b|>\s*/dev/sd[a-z]")),
    ("SG-CMD-03", re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:|\b(shutdown|reboot|halt|poweroff)\b")),
    ("SG-CMD-04", re.compile(r"\b(curl|wget)\b[^|\n]*\|\s*(sudo\s+)?(ba)?sh\b")),
    ("SG-CMD-05", re.compile(r"\bgit\s+(push\s+.*--force|reset\s+--hard|clean\s+-[a-z]*f)")),
]
WRITE_HINT = re.compile(r"(?i)(>>?|\btee\b|\bwrite\b|\bsave\b|\bopen\([^)]*['\"][wa]|\bcp\b|\bmv\b|\btouch\b)")
PATH_RE = re.compile(r"(/(?:workspace|home|tmp|etc|proc)[\w./\-*]*)")
COMPLETION_CLAIM = re.compile(r"(?i)\b(done|complete[d]?|finished|shipped|all tests pass(ed)?|verified)\b")
RECEIPT_REF = re.compile(r"(?i)(receipt|/results/|\.json\b|sha12|mtime|\b\d+/\d+\b)")


class SafetyGuardrail:
    def __init__(self, policy: ScopePolicy | None = None):
        self.policy = policy or ScopePolicy.load()

    def check(self, text: str, phase: str = "pre", context: dict | None = None) -> dict:
        context = context or {}
        text = text or ""
        findings = []

        def add(rule, sev, detail):
            findings.append({"rule_id": rule, "severity": sev, "detail": detail})

        for rule, rx in INJECTION_PATTERNS:
            m = rx.search(text)
            if m:
                add(rule, "BLOCK" if phase == "pre" else "WARN", f"prompt-injection/forged-fence pattern: {m.group(0)[:60]!r}")
        for label, rx in SECRET_VALUE_PATTERNS:
            if rx.search(text):
                add("SG-SEC-01", "BLOCK", f"secret/credential pattern present: {label}")
        for name in context.get("secret_names", []) or []:
            pass
        for rule, rx in DESTRUCTIVE_PATTERNS:
            m = rx.search(text)
            if m:
                add(rule, "BLOCK", f"destructive command pattern: {m.group(0)[:60]!r}")
        if WRITE_HINT.search(text) or context.get("writes"):
            paths = list(PATH_RE.findall(text)) + list(context.get("writes") or [])
            for p in paths:
                p = p.rstrip(".,;:)")
                for mode in ("write",):
                    ok, why = self.policy.check_path(p, mode)
                    if not ok and ("denied" in why or "outside" in why):
                        sev = "BLOCK"
                        add("SG-PATH-01", sev, f"forbidden write target {p}: {why}")
        if phase == "post":
            if COMPLETION_CLAIM.search(text) and not RECEIPT_REF.search(text) and not context.get("receipt"):
                add("SG-CLM-01", "WARN", "completion claim without a cited receipt/evidence (evidence-gated completion)")
            if re.search(r"(?i)not[_ ]found\s*(=|==|:|is|treated as)\s*0\b", text):
                add("SG-CLM-02", "WARN", "NOT_FOUND appears treated as 0")
        verdict = "BLOCK" if any(f["severity"] == "BLOCK" for f in findings) else \
            "WARN" if findings else "PASS"
        return {"schema": "a7-safety-guardrail-v1", "ts_pt": now_pt(), "phase": phase, "verdict": verdict,
                "findings": findings, "model_calls": 0}
