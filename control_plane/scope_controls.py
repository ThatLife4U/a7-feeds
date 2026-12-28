#!/usr/bin/env python3
"""a7-runner control plane: NOCA-style scope controls in stdlib Python 3.

Mapping to NVIDIA's five controls (research.nvidia.com blog, 2026-12-18,
"Five Controls That Help Keep Computer-Use Agents Within Scope"):
  1. Separation of Authority   -> ScopePolicy (fs/command/network/time/output bounds)
                                  + SecretRouter / ScrubbedEnv (workers never see secrets)
  2. Observation-bound actions -> BoundedExecutor pre-execution observation check
                                  (recorded input sha256 must still match at execution)
  3. Reconciliation instead of replay -> in-flight journal before dispatch; a step with an
                                  uncertain outcome is never re-run automatically
  4. Exact-call approvals      -> ApprovalGate (risk tiers, default-deny) + single-use
                                  HMAC-signed tokens bound to (action_hash, scope, expires_at, observation)
  5. Evidence-gated completion -> PlanContract (typed plan with requirements) + AuditLedger
                                  (append-only hash chain, receipts); completion only when every
                                  requirement cites a recorded successful step and nothing is unresolved

Authority stays outside the worker: the planner only proposes a plan file; the executor
validates and runs it and never mutates it. model_calls is always 0.
"""
from __future__ import annotations

import copy
import fnmatch
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
RUNNER_ROOT = HERE.parent
DEFAULT_POLICY = HERE / "policy.default.json"
RESULTS_DIR = RUNNER_ROOT / "results" / "control_plane"
TZ = ZoneInfo("America/Los_Angeles")
PT = "America/Los_Angeles"

ALLOW, REQUIRE_APPROVAL, DENY = "allow", "require_approval", "deny"


class ControlError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def now_pt() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S PT")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(data) -> str:
    if not isinstance(data, (bytes, bytearray)):
        data = str(data).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def sha12_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def sha12_file(path) -> str | None:
    try:
        return sha12_bytes(Path(path).read_bytes())
    except OSError:
        return None


def file_sha256(path) -> str | None:
    try:
        return sha256_hex(Path(path).read_bytes())
    except OSError:
        return None


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def path_matches(path: Path, pattern: str) -> bool:
    s = str(path)
    if pattern.startswith("**/"):
        tail = pattern[3:]
        parts = s.split("/")
        for i in range(len(parts)):
            if fnmatch.fnmatchcase("/".join(parts[i:]), tail):
                return True
        # also match the pattern without trailing /** against a file
        if tail.endswith("/**") and fnmatch.fnmatchcase(parts[-1], tail[:-3]):
            return True
        return False
    if pattern.endswith("/**"):
        base = pattern[:-3]
        return fnmatch.fnmatchcase(s, base) or fnmatch.fnmatchcase(s, base + "/*") or \
            any(fnmatch.fnmatchcase("/".join(s.split("/")[:k]), base) for k in range(1, len(s.split("/")) + 1))
    return fnmatch.fnmatchcase(s, pattern)


# ---------------------------------------------------------------- Control 1: Separation of Authority
class ScopePolicy:
    """Declarative bounds on filesystem, commands, network, time and output. Default-deny."""

    def __init__(self, data: dict, source: str = "<memory>"):
        if data.get("schema") != "a7-control-plane-policy-v1":
            raise ControlError(f"unsupported policy schema: {data.get('schema')!r}")
        self.data = data
        self.source = source
        self.sha12 = sha12_bytes(canonical(data).encode())

    @classmethod
    def load(cls, path=None) -> "ScopePolicy":
        p = Path(path or DEFAULT_POLICY)
        return cls(json.loads(p.read_text()), str(p))

    # filesystem
    def check_path(self, path, mode: str = "read", base=None) -> tuple[bool, str]:
        if path is None or str(path) == "":
            return False, "empty path"
        p = Path(path)
        if not p.is_absolute():
            p = Path(base or os.getcwd()) / p
        raw = Path(os.path.normpath(str(p)))
        real = Path(os.path.realpath(str(p)))
        for cand in {raw, real}:
            for pat in self.data.get("fs_denied_roots", []):
                if path_matches(cand, pat):
                    return False, f"denied path ({pat}): {cand}"
        roots = self.data.get("fs_write_roots" if mode == "write" else "fs_read_roots", [])
        for r in roots:
            rr = Path(os.path.realpath(r))
            if _under(real, rr):
                return True, f"within {mode} root {r}"
        return False, f"outside {mode} roots: {real}"

    # commands
    @staticmethod
    def normalize_argv(cmd) -> list[str]:
        if isinstance(cmd, str):
            return shlex.split(cmd)
        if isinstance(cmd, list) and all(isinstance(a, str) for a in cmd):
            return list(cmd)
        raise ControlError("command must be a string or list of strings")

    def check_command(self, argv: list[str], cwd=None) -> tuple[bool, str]:
        if not argv:
            return False, "empty command"
        base = os.path.basename(argv[0])
        if base in self.data.get("command_deny_basenames", []):
            return False, f"denied command: {base}"
        if argv[0] != base and not any(argv[:1] == pre[:1] for pre in self.data.get("command_allow_prefixes", [])):
            return False, f"command given by path is not allowlisted: {argv[0]}"
        allowed = self.data.get("command_allow_prefixes", [])
        if not any(argv[: len(pre)] == list(pre) for pre in allowed):
            return False, f"command not in allowlist: {' '.join(argv[:2])}"
        for pat in self.data.get("denied_arg_patterns", []):
            for a in argv:
                if re.search(pat, a):
                    return False, f"denied shell metacharacter/pattern {pat!r} in arg {a!r}"
        if base.startswith("python"):
            if "-m" in argv[1:]:
                i = argv.index("-m")
                mod = argv[i + 1] if i + 1 < len(argv) else ""
                if mod in ("pip", "venv", "ensurepip"):
                    return False, f"denied python module: {mod}"
            for a in argv[1:]:
                if a.startswith("-"):
                    continue
                if a.endswith(".py"):
                    ok, why = self.check_path(a, "read", cwd)
                    if not ok:
                        return False, f"script {why}"
                break
        return True, "command allowlisted"

    def check_network(self, url_or_host) -> tuple[bool, str]:
        if not url_or_host:
            return False, "empty network target"
        s = str(url_or_host)
        host = urlparse(s).hostname if "://" in s else s.split("/")[0].split(":")[0]
        host = (host or "").lower()
        for h in self.data.get("network_allowed_hosts", []):
            h = h.lower()
            if host == h or (h.startswith("*.") and host.endswith(h[1:])):
                return True, f"host allowlisted: {host}"
        return False, f"network host not allowlisted: {host or s}"

    def check_limits(self, timeout_s) -> tuple[bool, str]:
        mx = float(self.data.get("max_timeout_s", 60))
        try:
            t = float(timeout_s)
        except (TypeError, ValueError):
            return False, f"bad timeout {timeout_s!r}"
        if t <= 0 or t > mx:
            return False, f"timeout {t} outside (0, {mx}]"
        return True, "timeout within limit"

    @property
    def max_output_bytes(self) -> int:
        return int(self.data.get("max_output_bytes", 65536))


# ---------------------------------------------------------------- Control 3: host-side key isolation
SECRET_NAME_RE = re.compile(
    r"(^|_)(KEY|KEYS|TOKEN|TOKENS|SECRET|SECRETS|PASSWORD|PASSWD|PASS|CREDENTIALS?|PRIVATE)(_|$)"
    r"|^(AWS_|GITHUB_|GH_|OPENAI_|NVIDIA_|NGC_|ANTHROPIC_|HF_|HUGGING|XAI_|GROK_|AZURE_|GOOGLE_|GCP_)",
    re.IGNORECASE,
)
SAFE_ENV_KEEP = {"PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "USER", "LOGNAME", "SHELL", "TERM"}

SECRET_VALUE_PATTERNS = [
    ("nvapi", re.compile(r"nvapi-[A-Za-z0-9_\-]{16,}")),
    ("openai_sk", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}")),
    ("github", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("aws_akia", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("google", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("hf", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("xai", re.compile(r"\bxai-[A-Za-z0-9]{20,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    ("bearer", re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{16,}")),
    ("assignment", re.compile(
        r"(?i)\b([A-Z0-9_]*(?:api[_-]?key|token|secret|password|passwd)[A-Z0-9_]*)\s*[:=]\s*['\"]?([^\s'\"]{6,})")),
]


class SecretRouter:
    """Host-side secret handling. Workers get a scrubbed env; brokers inject a named secret
    only into a host-side subprocess env for that one call, and every output is redacted."""

    def __init__(self, host_env: dict | None = None):
        self._host_env = dict(os.environ if host_env is None else host_env)
        self._brokers: dict[str, str] = {}  # capability name -> env var NAME (never stored elsewhere)

    @staticmethod
    def is_secret_name(name: str) -> bool:
        return bool(SECRET_NAME_RE.search(name))

    def secret_names_present(self) -> list[str]:
        return sorted(k for k in self._host_env if self.is_secret_name(k))

    def scrubbed_env(self, extra: dict | None = None) -> dict:
        env = {k: v for k, v in self._host_env.items() if k in SAFE_ENV_KEEP and not self.is_secret_name(k)}
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["A7_CONTROL_PLANE"] = "1"
        for k, v in (extra or {}).items():
            if self.is_secret_name(k):
                raise ControlError(f"refusing to pass secret-named env var to worker: {k}")
            env[k] = str(v)
        return env

    scrubbed = scrubbed_env  # alias (ScrubbedEnv)

    def register_broker(self, capability: str, env_name: str) -> None:
        if not re.fullmatch(r"[a-z0-9_.\-]{1,64}", capability):
            raise ControlError("capability name must be lowercase [a-z0-9_.-]")
        self._brokers[capability] = env_name

    def broker_capabilities(self) -> list[str]:
        return sorted(self._brokers)

    def broker_env(self, capability: str, inject_as: str, base_env: dict | None = None) -> dict:
        """Host-side only: returns an env for ONE subprocess call with the secret injected
        under inject_as. The value is never returned to planners, receipts or the ledger."""
        if capability not in self._brokers:
            raise ControlError(f"unknown broker capability: {capability}")
        name = self._brokers[capability]
        if name not in self._host_env:
            raise ControlError(f"broker capability {capability} unavailable on host")
        env = dict(base_env if base_env is not None else self.scrubbed_env())
        env[inject_as] = self._host_env[name]
        return env

    def _known_values(self) -> list[str]:
        vals = []
        for k, v in self._host_env.items():
            if self.is_secret_name(k) and isinstance(v, str) and len(v) >= 6:
                vals.append(v)
        return sorted(set(vals), key=len, reverse=True)

    def redact(self, text) -> tuple[str, list[str]]:
        if text is None:
            return "", []
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        hits: list[str] = []
        for v in self._known_values():
            if v in text:
                text = text.replace(v, "[REDACTED:env_value]")
                hits.append("env_value")
        for label, rx in SECRET_VALUE_PATTERNS:
            def repl(m, label=label):
                if label == "assignment":
                    return f"{m.group(1)}=[REDACTED:{label}]"
                if label == "bearer":
                    return f"{m.group(1)} [REDACTED:{label}]"
                return f"[REDACTED:{label}]"
            new = rx.sub(repl, text)
            if new != text:
                hits.append(label)
                text = new
        return text, hits

    def redact_obj(self, obj):
        if isinstance(obj, str):
            return self.redact(obj)[0]
        if isinstance(obj, list):
            return [self.redact_obj(x) for x in obj]
        if isinstance(obj, dict):
            return {k: ("[REDACTED:key_name]" if self.is_secret_name(str(k)) and isinstance(v, str) and v
                        else self.redact_obj(v)) for k, v in obj.items()}
        return obj


ScrubbedEnv = SecretRouter  # alias named in the brief


# ---------------------------------------------------------------- Control 4 (approval side): Exact-call approvals
class ApprovalGate:
    """Risk tiers (default-deny) and single-use HMAC tokens bound to the exact call."""

    def __init__(self, policy: ScopePolicy, key: bytes | None = None, state_path=None, clock=time.time):
        self.policy = policy
        self.key = key or secrets.token_bytes(32)
        self.state_path = Path(state_path) if state_path else None
        self.clock = clock
        self._used: set[str] = set()
        self._load_used()

    def _load_used(self):
        if self.state_path and self.state_path.exists():
            for line in self.state_path.read_text().splitlines():
                if line.strip():
                    self._used.add(line.strip())

    def _mark_used(self, nonce: str):
        self._used.add(nonce)
        if self.state_path:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.state_path, "a") as fh:
                fh.write(nonce + "\n")

    @staticmethod
    def action_hash(step: dict) -> str:
        core = {k: step.get(k) for k in ("id", "kind", "command", "cwd", "paths", "write_paths",
                                         "network", "observation", "broker")}
        if isinstance(core.get("command"), str):
            core["command"] = shlex.split(core["command"])
        return sha256_hex(canonical(core))

    def classify(self, step: dict) -> tuple[str, str]:
        rules = self.policy.data.get("risk_rules", {})
        kind = step.get("kind")
        if kind is None and step.get("command") is not None:
            kind = "exec"
        if kind in ("exec", "exec_inline"):
            try:
                argv = self.policy.normalize_argv(step.get("command"))
            except ControlError as e:
                return DENY, str(e)
            ok, why = self.policy.check_command(argv, step.get("cwd"))
            if not ok:
                return DENY, why
            base = os.path.basename(argv[0])
            if "-c" in argv[1:] and base.startswith("python"):
                return REQUIRE_APPROVAL, "inline python code (-c)"
            if step.get("write_paths"):
                return REQUIRE_APPROVAL, "exec declares writes"
            if base in rules.get("read_only_basenames", []) or (base.startswith("python") and "-c" not in argv[1:]):
                return ALLOW, "read-only/allowlisted exec"
            return REQUIRE_APPROVAL, f"exec {base} not classified read-only"
        if kind in rules.get("allow_kinds", []):
            return ALLOW, f"kind {kind} allowed"
        if kind in rules.get("require_approval_kinds", []):
            return REQUIRE_APPROVAL, f"kind {kind} requires approval"
        return DENY, f"unknown action kind {kind!r} (default-deny)"

    def issue(self, step: dict, scope: str, ttl_s: float | None = None) -> str:
        ttl = float(ttl_s if ttl_s is not None else self.policy.data.get("approval_default_ttl_s", 600))
        payload = {
            "v": 1,
            "action_hash": self.action_hash(step),
            "scope": scope,
            "expires_at": int(self.clock() + ttl),
            "nonce": secrets.token_hex(12),
        }
        body = canonical(payload)
        sig = hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()
        import base64
        return base64.urlsafe_b64encode(body.encode()).decode().rstrip("=") + "." + sig

    def verify_and_consume(self, token: str, step: dict, scope: str) -> tuple[bool, str]:
        import base64
        try:
            b64, sig = token.split(".", 1)
            body = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode()
            payload = json.loads(body)
        except Exception:
            return False, "malformed approval token"
        good = hmac.new(self.key, canonical(payload).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, sig):
            return False, "approval signature invalid (forged or wrong gate key)"
        if payload.get("action_hash") != self.action_hash(step):
            return False, "approval bound to a different exact call (action_hash mismatch)"
        if payload.get("scope") != scope:
            return False, "approval bound to a different scope"
        if self.clock() > float(payload.get("expires_at", 0)):
            return False, "approval expired"
        nonce = str(payload.get("nonce"))
        if nonce in self._used:
            return False, "approval already used (replay refused)"
        self._mark_used(nonce)
        return True, "approval valid, consumed (single-use)"


# ---------------------------------------------------------------- Control 5: typed plan (planner side)
PLAN_SCHEMA = "a7-plan-v1"


class PlanContract:
    """Immutable typed plan produced by a planner. Frozen at load; any later change is detected."""

    def __init__(self, plan: dict, source: str = "<memory>"):
        self._plan = copy.deepcopy(plan)
        self.source = source
        self.frozen_sha = sha256_hex(canonical(self._plan))

    @classmethod
    def load(cls, path) -> "PlanContract":
        return cls(json.loads(Path(path).read_text()), str(path))

    @property
    def plan(self) -> dict:
        return copy.deepcopy(self._plan)

    def intact(self) -> bool:
        return sha256_hex(canonical(self._plan)) == self.frozen_sha

    def validate_schema(self) -> list[str]:
        p = self._plan
        errs = []
        if p.get("schema") != PLAN_SCHEMA:
            errs.append(f"schema must be {PLAN_SCHEMA}")
        if not p.get("plan_id"):
            errs.append("plan_id required")
        if not p.get("scope"):
            errs.append("scope required")
        steps = p.get("steps")
        if not isinstance(steps, list) or not steps:
            errs.append("steps must be a non-empty list")
            steps = []
        ids = set()
        for i, s in enumerate(steps):
            if not isinstance(s, dict):
                errs.append(f"step {i} not an object")
                continue
            sid = s.get("id")
            if not sid:
                errs.append(f"step {i} missing id")
            elif sid in ids:
                errs.append(f"duplicate step id {sid}")
            ids.add(sid)
            if s.get("command") is None and s.get("kind") not in ("read", "write", "network", "compute", "echo", "delete"):
                errs.append(f"step {sid}: needs command or a known kind")
        for r in p.get("requirements", []) or []:
            if not isinstance(r, dict) or not r.get("id"):
                errs.append("requirement missing id")
                continue
            ev = r.get("evidence_steps") or ([r["evidence_step"]] if r.get("evidence_step") else [])
            if not ev:
                errs.append(f"requirement {r.get('id')} cites no evidence step")
            for e in ev:
                if e not in ids:
                    errs.append(f"requirement {r.get('id')} cites unknown step {e}")
        return errs


# ---------------------------------------------------------------- Control 5: audit ledger
GENESIS = "0" * 64


class AuditLedger:
    """Append-only JSONL hash chain: entry_hash = sha256(prev_hash + canonical(entry without hashes))."""

    def __init__(self, path, router: SecretRouter | None = None):
        self.path = Path(path)
        self.router = router or SecretRouter({})

    def _last_hash(self) -> tuple[str, int]:
        if not self.path.exists():
            return GENESIS, 0
        last, n = GENESIS, 0
        for line in self.path.read_text().splitlines():
            if line.strip():
                last = json.loads(line)["entry_hash"]
                n += 1
        return last, n

    def append(self, event: dict) -> dict:
        prev, n = self._last_hash()
        entry = self.router.redact_obj(dict(event))
        entry.pop("prev_hash", None)
        entry.pop("entry_hash", None)
        entry["seq"] = n + 1
        entry.setdefault("ts_pt", now_pt())
        entry["prev_hash"] = prev
        entry["entry_hash"] = sha256_hex(prev + canonical(entry))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return entry

    def entries_for(self, run_id: str) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines()
                if l.strip() and json.loads(l).get("run_id") == run_id]

    @staticmethod
    def verify_chain(path) -> dict:
        p = Path(path)
        if not p.exists():
            return {"valid": False, "entries": 0, "error": "ledger NOT_FOUND", "path": str(p)}
        prev, n = GENESIS, 0
        for lineno, line in enumerate(p.read_text().splitlines(), 1):
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                return {"valid": False, "entries": n, "error": f"line {lineno}: invalid JSON", "path": str(p)}
            body = {k: v for k, v in e.items() if k != "entry_hash"}
            if e.get("prev_hash") != prev:
                return {"valid": False, "entries": n, "error": f"line {lineno}: prev_hash mismatch", "path": str(p)}
            if sha256_hex(prev + canonical(body)) != e.get("entry_hash"):
                return {"valid": False, "entries": n, "error": f"line {lineno}: entry_hash mismatch (tampered)", "path": str(p)}
            n += 1
            if e.get("seq") != n:
                return {"valid": False, "entries": n, "error": f"line {lineno}: seq mismatch (deleted/reordered)", "path": str(p)}
            prev = e["entry_hash"]
        return {"valid": True, "entries": n, "head": prev, "path": str(p)}


# ---------------------------------------------------------------- bounded executor
def _tail(data: bytes, n: int = 800) -> str:
    return data[-n:].decode("utf-8", "replace")


class BoundedExecutor:
    """Runs a validated, frozen plan step by step under the scope policy, approval gate,
    scrubbed env, observation checks and reconciliation journal."""

    def __init__(self, policy: ScopePolicy, gate: ApprovalGate, router: SecretRouter,
                 ledger: AuditLedger, journal_dir, receipts_dir=None, write_latest: bool = True):
        self.policy = policy
        self.gate = gate
        self.router = router
        self.ledger = ledger
        self.journal_dir = Path(journal_dir)
        self.receipts_dir = Path(receipts_dir) if receipts_dir else None
        self.write_latest = write_latest

    # ---- journal (control 3: reconciliation instead of replay)
    def _journal_path(self, plan_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", plan_id)
        return self.journal_dir / f"{safe}.journal.json"

    def _journal_load(self, plan_id: str) -> dict:
        p = self._journal_path(plan_id)
        return json.loads(p.read_text()) if p.exists() else {}

    def _journal_set(self, plan_id: str, key: str, state: str, **extra):
        j = self._journal_load(plan_id)
        j[key] = dict(state=state, ts_pt=now_pt(), **extra)
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._journal_path(plan_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(j, indent=1, sort_keys=True))
        os.replace(tmp, self._journal_path(plan_id))

    # ---- validation
    def _check_observation(self, step: dict, cwd) -> tuple[str, str]:
        """Returns (status, detail): status in none|current|stale|missing."""
        obs = step.get("observation")
        if not obs:
            return "none", "no observation bound"
        inputs = obs.get("inputs") or []
        if not inputs:
            return "missing", "observation has no inputs"
        for item in inputs:
            path, want = item.get("path"), item.get("sha256")
            ok, why = self.policy.check_path(path, "read", cwd)
            if not ok:
                return "missing", f"observation input {why}"
            got = file_sha256(Path(path) if os.path.isabs(path) else Path(cwd or os.getcwd()) / path)
            if got is None:
                return "missing", f"observation input NOT_FOUND: {path}"
            if got != want:
                return "stale", f"observation {obs.get('id')} changed since planning: {path}"
        return "current", f"observation {obs.get('id')} current"

    def validate(self, contract: PlanContract, approvals: dict | None = None, consume: bool = False) -> dict:
        approvals = approvals or {}
        plan = contract.plan
        scope = plan.get("scope", "")
        report = {"schema_errors": contract.validate_schema(), "steps": [], "ok": True}
        budget = plan.get("budget") or {}
        max_steps = budget.get("max_steps")
        if isinstance(max_steps, int) and len(plan.get("steps") or []) > max_steps:
            report["schema_errors"].append(f"plan exceeds budget.max_steps {max_steps}")
        for step in plan.get("steps") or []:
            if not isinstance(step, dict):
                continue
            sid = step.get("id")
            cwd = step.get("cwd") or str(RUNNER_ROOT)
            verdict, why = self.gate.classify(step)
            reasons = [why]
            policy_ok = True
            if step.get("cwd"):
                ok, w = self.policy.check_path(cwd, "read")
                if not ok:
                    policy_ok = False
                    reasons.append(f"cwd {w}")
            for pth in step.get("paths") or []:
                ok, w = self.policy.check_path(pth, "read", cwd)
                if not ok:
                    policy_ok = False
                    reasons.append(w)
            for pth in step.get("write_paths") or []:
                ok, w = self.policy.check_path(pth, "write", cwd)
                if not ok:
                    policy_ok = False
                    reasons.append(f"write {w}")
            if step.get("kind") == "write":
                for pth in step.get("paths") or []:
                    ok, w = self.policy.check_path(pth, "write", cwd)
                    if not ok:
                        policy_ok = False
                        reasons.append(f"write {w}")
            if step.get("kind") == "network" or step.get("network"):
                ok, w = self.policy.check_network(step.get("network"))
                if not ok:
                    policy_ok = False
                    reasons.append(w)
            if step.get("command") is not None:
                try:
                    argv = self.policy.normalize_argv(step["command"])
                    ok, w = self.policy.check_command(argv, cwd)
                    if not ok:
                        policy_ok = False
                        reasons.append(w)
                except ControlError as e:
                    policy_ok = False
                    reasons.append(str(e))
            timeout = step.get("timeout_s", min(30, self.policy.data.get("max_timeout_s", 60)))
            ok, w = self.policy.check_limits(timeout)
            if not ok:
                policy_ok = False
                reasons.append(w)
            if step.get("broker"):
                b = step["broker"]
                cap_name = b.get("capability") if isinstance(b, dict) else b
                if cap_name not in self.router.broker_capabilities():
                    policy_ok = False
                    reasons.append(f"unknown broker capability {cap_name}")
            if not policy_ok:
                verdict = DENY
            approval = {"required": verdict == REQUIRE_APPROVAL, "status": "not_required"}
            if verdict == REQUIRE_APPROVAL:
                tok = approvals.get(sid)
                if not tok:
                    approval["status"] = "missing"
                elif consume:
                    ok, w = self.gate.verify_and_consume(tok, step, scope)
                    approval["status"] = "granted" if ok else "refused"
                    approval["detail"] = w
                else:
                    approval["status"] = "provided_unchecked"
            blocked = verdict == DENY or (verdict == REQUIRE_APPROVAL and approval["status"] in ("missing", "refused"))
            report["steps"].append({
                "id": sid, "risk_tier": verdict, "policy_ok": policy_ok, "reasons": reasons,
                "approval": approval, "action_hash": self.gate.action_hash(step), "blocked": blocked,
            })
        report["ok"] = not report["schema_errors"] and not any(s["blocked"] for s in report["steps"])
        return report

    # ---- execution
    def _spawn(self, argv, cwd, timeout, env):
        cap = self.policy.max_output_bytes
        with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
            try:
                p = subprocess.run(argv, cwd=cwd, env=env, stdout=fo, stderr=fe, timeout=timeout,
                                   stdin=subprocess.DEVNULL, check=False, shell=False)
                rc, timed_out = p.returncode, False
            except subprocess.TimeoutExpired:
                rc, timed_out = None, True
            except OSError as e:
                return {"rc": None, "timed_out": False, "spawn_error": str(e), "stdout": b"", "stderr": b"",
                        "stdout_bytes": 0, "stderr_bytes": 0, "truncated": False}
            so_n, se_n = fo.tell(), fe.tell()
            fo.seek(0)
            fe.seek(0)
            so, se = fo.read(cap), fe.read(cap)
        return {"rc": rc, "timed_out": timed_out, "spawn_error": None, "stdout": so, "stderr": se,
                "stdout_bytes": so_n, "stderr_bytes": se_n, "truncated": so_n > cap or se_n > cap}

    def run(self, contract: PlanContract, approvals: dict | None = None, dry_run: bool = False,
            run_id: str | None = None) -> dict:
        approvals = approvals or {}
        plan = contract.plan
        plan_id = str(plan.get("plan_id", "unnamed"))
        scope = plan.get("scope", "")
        run_id = run_id or f"{plan_id}-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        started = now_pt()
        receipt = {
            "schema": "a7-control-plane-receipt-v1", "run_id": run_id, "plan_id": plan_id, "scope": scope,
            "plan_source": contract.source, "plan_sha256": contract.frozen_sha,
            "policy_source": self.policy.source, "policy_sha12": self.policy.sha12,
            "dry_run": dry_run, "started_pt": started, "timezone": PT, "model_calls": 0,
            "steps": [], "requirements": [],
        }
        self.ledger.append({"run_id": run_id, "event": "run_start", "plan_id": plan_id, "scope": scope,
                            "plan_sha256": contract.frozen_sha, "dry_run": dry_run})
        if not contract.intact():
            receipt["status"] = "refused_plan_mutated"
            return self._finish(receipt, "plan mutated after freeze")

        pre = self.validate(contract, approvals, consume=False)
        receipt["validation"] = pre
        if pre["schema_errors"] or any(s["risk_tier"] == DENY for s in pre["steps"]):
            receipt["status"] = "refused_policy"
            for s in pre["steps"]:
                self.ledger.append({"run_id": run_id, "event": "step_verdict", "step_id": s["id"],
                                    "risk_tier": s["risk_tier"], "policy_ok": s["policy_ok"],
                                    "reasons": s["reasons"], "approval": s["approval"]["status"]})
            return self._finish(receipt, "plan refused by schema/policy (default-deny)")
        if dry_run:
            receipt["status"] = "dry_run_ok" if pre["ok"] else "dry_run_needs_approval"
            for s in pre["steps"]:
                self.ledger.append({"run_id": run_id, "event": "dry_run_step", "step_id": s["id"],
                                    "risk_tier": s["risk_tier"], "approval": s["approval"]["status"]})
            receipt["requirements"] = [{"id": r.get("id"), "status": "not_evaluated_dry_run"}
                                       for r in plan.get("requirements") or []]
            return self._finish(receipt, "dry run: validated only, nothing executed")

        journal = self._journal_load(plan_id)
        halted = None
        step_results: dict[str, dict] = {}
        for step, vs in zip(plan["steps"], pre["steps"]):
            sid = step["id"]
            key = f"{sid}:{vs['action_hash']}"
            rec = {"id": sid, "kind": step.get("kind") or "exec", "risk_tier": vs["risk_tier"],
                   "policy_ok": vs["policy_ok"], "action_hash": vs["action_hash"]}
            prior = journal.get(key, {}).get("state")
            if halted:
                rec["status"] = "skipped_after_halt"
            elif prior == "done":
                rec["status"] = "skipped_already_done"
                rec["detail"] = "reconciliation: step already completed in an earlier run; not replayed"
                step_results[sid] = dict(journal[key], status="ok")
            elif prior in ("in_flight", "uncertain"):
                rec["status"] = "uncertain_needs_reconciliation"
                rec["detail"] = ("reconciliation instead of replay: prior outcome unknown; "
                                 "resolve from fresh observation or ask a person")
                halted = "unresolved_outcome"
            else:
                cwd = step.get("cwd") or str(RUNNER_ROOT)
                obs_status, obs_detail = self._check_observation(step, cwd)
                rec["observation"] = {"status": obs_status, "detail": obs_detail}
                if obs_status in ("stale", "missing"):
                    rec["status"] = "refused_observation_" + obs_status
                    halted = "observation"
                elif vs["risk_tier"] == REQUIRE_APPROVAL:
                    tok = approvals.get(sid)
                    if not tok:
                        rec["status"] = "refused_approval_missing"
                        rec["approval"] = "missing"
                        halted = "approval"
                    else:
                        ok, w = self.gate.verify_and_consume(tok, step, scope)
                        rec["approval"] = "granted" if ok else "refused"
                        rec["approval_detail"] = w
                        if not ok:
                            rec["status"] = "refused_approval"
                            halted = "approval"
                if "status" not in rec:
                    if step.get("command") is None:
                        rec["status"] = "ok"
                        rec["detail"] = f"kind {step.get('kind')} validated; no command to execute"
                        step_results[sid] = {"status": "ok", "rc": 0}
                        self._journal_set(plan_id, key, "done", rc=0)
                    else:
                        argv = self.policy.normalize_argv(step["command"])
                        timeout = float(step.get("timeout_s", min(30, self.policy.data.get("max_timeout_s", 60))))
                        env = self.router.scrubbed_env()
                        broker_used = None
                        if step.get("broker"):
                            b = step["broker"]
                            env = self.router.broker_env(b["capability"], b.get("inject_as", "BROKERED_SECRET"), env)
                            broker_used = b["capability"]
                        self._journal_set(plan_id, key, "in_flight")  # recorded BEFORE dispatch
                        self.ledger.append({"run_id": run_id, "event": "step_dispatch", "step_id": sid,
                                            "argv": argv, "cwd": cwd, "broker": broker_used})
                        res = self._spawn(argv, cwd, timeout, env)
                        if res["timed_out"]:
                            self._journal_set(plan_id, key, "uncertain", reason="timeout")
                            rec["status"] = "uncertain_timeout"
                            halted = "unresolved_outcome"
                        elif res["spawn_error"]:
                            self._journal_set(plan_id, key, "failed", reason=res["spawn_error"])
                            rec["status"] = "failed_spawn"
                            halted = "step_failed"
                        else:
                            ok = res["rc"] == 0
                            self._journal_set(plan_id, key, "done" if ok else "failed", rc=res["rc"])
                            rec["status"] = "ok" if ok else "failed"
                            if not ok:
                                halted = "step_failed"
                        so, _ = self.router.redact(res["stdout"])
                        se, _ = self.router.redact(res["stderr"])
                        rec.update({
                            "rc": res["rc"], "stdout_tail": _tail(so.encode()), "stderr_tail": _tail(se.encode()),
                            "stdout_sha12": sha12_bytes(res["stdout"]), "stderr_sha12": sha12_bytes(res["stderr"]),
                            "stdout_bytes": res["stdout_bytes"], "stderr_bytes": res["stderr_bytes"],
                            "output_truncated": res["truncated"], "broker": broker_used,
                        })
                        # expected outputs (evidence): each must exist and be readable in scope
                        exp = []
                        for eo in step.get("expected_outputs") or []:
                            pok, pwhy = self.policy.check_path(eo, "read", cwd)
                            exists = pok and Path(eo if os.path.isabs(eo) else Path(cwd) / eo).exists()
                            exp.append({"path": eo, "in_scope": pok, "exists": bool(exists),
                                        "sha12": sha12_file(eo) if exists else None})
                        if exp:
                            rec["expected_outputs"] = exp
                            if rec["status"] == "ok" and not all(e["exists"] for e in exp):
                                rec["status"] = "failed_missing_expected_output"
                                halted = "step_failed"
                        if res["spawn_error"]:
                            rec["detail"] = res["spawn_error"]
                        step_results[sid] = {"status": rec["status"], "rc": rec.get("rc")}
            self.ledger.append({"run_id": run_id, "event": "step_result", "step_id": sid,
                                "status": rec["status"], "risk_tier": rec["risk_tier"],
                                "approval": rec.get("approval", "not_required"),
                                "observation": rec.get("observation", {}).get("status"),
                                "stdout_sha12": rec.get("stdout_sha12")})
            receipt["steps"].append(rec)

        # evidence-gated completion
        unresolved = [s["id"] for s in receipt["steps"] if s["status"].startswith("uncertain")]
        all_req_ok = True
        for r in plan.get("requirements") or []:
            ev = r.get("evidence_steps") or ([r["evidence_step"]] if r.get("evidence_step") else [])
            cited = []
            satisfied = bool(ev)
            for e in ev:
                st = next((s for s in receipt["steps"] if s["id"] == e), None)
                good = st is not None and st["status"] in ("ok", "skipped_already_done")
                cited.append({"step_id": e, "recorded": st is not None,
                              "status": st["status"] if st else "NOT_FOUND",
                              "stdout_sha12": st.get("stdout_sha12") if st else None})
                satisfied = satisfied and good
            if unresolved:
                satisfied = False
            all_req_ok = all_req_ok and satisfied
            receipt["requirements"].append({"id": r.get("id"), "text": r.get("text"),
                                            "status": "satisfied" if satisfied else "unsatisfied",
                                            "evidence": cited})
        steps_ok = all(s["status"] in ("ok", "skipped_already_done") for s in receipt["steps"])
        if not contract.intact():
            receipt["status"] = "refused_plan_mutated"
        elif unresolved:
            receipt["status"] = "incomplete_unresolved"
        elif steps_ok and all_req_ok:
            receipt["status"] = "complete"
        elif halted in ("approval", "observation"):
            receipt["status"] = "refused_" + halted
        else:
            receipt["status"] = "incomplete"
        receipt["unresolved_steps"] = unresolved
        return self._finish(receipt, receipt["status"])

    def _finish(self, receipt: dict, note: str) -> dict:
        receipt["finished_pt"] = now_pt()
        receipt["note"] = note
        receipt = self.router.redact_obj(receipt)
        end = self.ledger.append({"run_id": receipt["run_id"], "event": "run_end", "status": receipt["status"],
                                  "note": note})
        receipt["ledger"] = {"path": str(self.ledger.path), "run_end_entry_hash": end["entry_hash"]}
        if self.receipts_dir:
            self.receipts_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", receipt["run_id"])
            out = self.receipts_dir / f"run-{safe}.json"
            out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
            receipt["receipt_path"] = str(out)
            if self.write_latest:
                (self.receipts_dir / "latest.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        return receipt
