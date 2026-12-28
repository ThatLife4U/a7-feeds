#!/usr/bin/env python3
"""One model, identical harness. Writes out/<name>/result.json. Only public data. Nothing is invented: every failure is recorded as an error string.
usage: run_model.py NAME HF_REPO GGUF_FILE [--skip-evals]"""
import glob, json, math, os, re, subprocess, sys, time, shutil, urllib.request

NAME, REPO, FILE = sys.argv[1:4]
SKIP = "--skip-evals" in sys.argv
LLAMA_TAG = os.environ.get("LLAMA_TAG", "b12977")
HOME = os.path.expanduser("~")
D = f"{HOME}/llama-cache"
OUT = f"out/{NAME}"
os.makedirs(OUT, exist_ok=True)
os.makedirs(D, exist_ok=True)
N_GSM = int(os.environ.get("N_GSM", "24") or "24")
N_IFE = int(os.environ.get("N_IFE", "24") or "24")
N_JSON = 30
MAXTOK = int(os.environ.get("MAXTOK", "512") or "512")
SEED = int(os.environ.get("SEED", "7") or "7")
NPROC = os.cpu_count() or 4
R = {"name": NAME, "hf_repo": REPO, "file": FILE, "llama_tag": LLAMA_TAG, "nproc": NPROC, "settings": {
    "temperature": 0, "max_tokens": MAXTOK, "ctx": 4096, "thinking": "off (chat_template_kwargs enable_thinking=false)", "threads_server": NPROC,
    "n_gsm8k": N_GSM, "n_ifeval": N_IFE, "n_json": N_JSON}, "errors": {}}

def sh(cmd, **kw):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, **kw)

def save():
    json.dump(R, open(f"{OUT}/result.json", "w"), indent=1)

# ---- setup
t0 = time.time()
if not os.path.exists(f"{D}/llama-{LLAMA_TAG}/llama-server"):
    r = sh(f"curl -fsSL --retry 3 -o {D}/l.tgz https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_TAG}/llama-{LLAMA_TAG}-bin-ubuntu-x64.tar.gz && tar -xzf {D}/l.tgz -C {D}")
    assert r.returncode == 0, r.stderr
BIN = f"{D}/llama-{LLAMA_TAG}"
ENV = dict(os.environ, LD_LIBRARY_PATH=f"{BIN}:{os.environ.get('LD_LIBRARY_PATH','')}")
MP = f"{D}/{os.path.basename(FILE)}"
t1 = time.time()
r = sh(f"curl -fL --retry 5 --retry-delay 10 -C - -o '{MP}' 'https://huggingface.co/{REPO}/resolve/main/{FILE}'")
R["download"] = {"seconds": round(time.time() - t1, 1), "rc": r.returncode, "bytes": os.path.getsize(MP) if os.path.exists(MP) else 0}
if r.returncode != 0 or R["download"]["bytes"] < 10_000_000:
    R["errors"]["download"] = (r.stderr or "")[-400:]
    save(); sys.exit(0)
R["file_gb"] = round(R["download"]["bytes"] / 1e9, 2)
R["cpu_info"] = sh("lscpu | grep -E 'Model name|^CPU\\(s\\)'").stdout.strip()
R["mem_total_gb"] = round(int(re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read()).group(1)) / 1e6, 2)

# ---- llama-bench at -t nproc and -t 2 (projection for the private 2-vCPU runner)
R["bench"] = {}
for t in sorted({NPROC, 2}, reverse=True):
    r = subprocess.run([f"{BIN}/llama-bench", "-m", MP, "-t", str(t), "-p", "128", "-n", "64", "-r", "2", "-o", "json"], env=ENV, capture_output=True, text=True, timeout=1200)
    try:
        d = json.loads(r.stdout)
        pp = [x["avg_ts"] for x in d if x.get("n_prompt", 0) > 0 and x.get("n_gen", 0) == 0]
        tg = [x["avg_ts"] for x in d if x.get("n_gen", 0) > 0 and x.get("n_prompt", 0) == 0]
        R["bench"][f"t{t}"] = {"prompt_tok_s": round(pp[0], 2) if pp else "NOT_FOUND", "gen_tok_s": round(tg[0], 2) if tg else "NOT_FOUND",
                               "gen_std": round(d[-1].get("stddev_ts", 0), 2) if d else None}
    except Exception as e:
        R["bench"][f"t{t}"] = {"error": f"{e}", "stderr": r.stderr[-500:]}
        R["errors"][f"bench_t{t}"] = r.stderr[-500:]
save()
if not any("gen_tok_s" in v for v in R["bench"].values()):
    R["errors"]["load"] = "llama-bench failed: model may be unsupported by llama.cpp " + LLAMA_TAG
    save(); sys.exit(0)

# ---- server
PORT = 8080
cmd = [f"{BIN}/llama-server", "-m", MP, "-t", str(NPROC), "-c", "4096", "--host", "127.0.0.1", "--port", str(PORT), "--jinja",
       "--chat-template-kwargs", '{"enable_thinking":false}', "-a", NAME]
lf = open(f"{OUT}/llama-server.log", "w")
ts = time.time()
srv = subprocess.Popen(cmd, env=ENV, stdout=lf, stderr=subprocess.STDOUT)
ok = False
for i in range(600):
    if srv.poll() is not None: break
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2); ok = True; break
    except Exception: time.sleep(1)
R["load_seconds"] = round(time.time() - ts, 1)
if not ok:
    R["errors"]["load"] = "server not healthy: " + open(f"{OUT}/llama-server.log").read()[-800:]
    save(); sys.exit(0)

def rss_peak_gb():
    try:
        m = re.search(r"VmHWM:\s+(\d+) kB", open(f"/proc/{srv.pid}/status").read()); return round(int(m.group(1)) / 1e6, 2)
    except Exception: return None
R["rss_peak_gb_after_load"] = rss_peak_gb()

def chat(messages, max_tokens=MAXTOK, timeout=900):
    body = json.dumps({"model": NAME, "messages": messages, "temperature": 0, "max_tokens": max_tokens}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/chat/completions", body, {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))

# ---- smoke chat
try:
    t = time.time(); d = chat([{"role": "user", "content": "Reply with the single word: ready"}], 24)
    R["smoke"] = {"reply": d["choices"][0]["message"].get("content"), "seconds": round(time.time() - t, 1),
                  "reasoning_content_len": len(d["choices"][0]["message"].get("reasoning_content") or "")}
except Exception as e:
    R["errors"]["smoke"] = str(e)[:400]
save()

# ---- JSON reliability n=30 (no grammar, plain prompt; strict = whole reply parses; lenient = after stripping ``` fences)
def json_test():
    people = [("Maria Lopez", 34, "Austin", ["chess", "running"]), ("Kenji Sato", 28, "Osaka", ["go", "ramen", "cycling"]), ("Amara Okafor", 41, "Lagos", ["music"]),
              ("Liam O'Brien", 52, "Dublin", ["golf", "history"]), ("Sofia Rossi", 23, "Milan", ["fashion", "tennis", "film"]), ("Noah Kim", 37, "Seoul", ["coding"]),
              ("Elena Petrova", 45, "Sofia", ["chess", "opera"]), ("Omar Haddad", 31, "Cairo", ["football", "tea"]), ("Priya Nair", 29, "Pune", ["yoga", "poetry", "baking"]),
              ("Lucas Meyer", 60, "Bern", ["hiking"])]
    templ = ["{n} is {a} years old and lives in {c}. Hobbies: {h}.", "Profile note: {n}, aged {a}, based in {c}, enjoys {h}.", "Today I met {n} ({a}) from {c}; they spend free time on {h}."]
    res = []
    for i in range(N_JSON):
        n, a, c, h = people[i % 10]
        text = templ[i // 10 % 3].format(n=n, a=a, c=c, h=", ".join(h))
        prompt = ('Extract the data from the text into JSON with exactly these keys: "name" (string), "age" (integer), "city" (string), "hobbies" (array of strings). '
                  f'Output only the JSON object.\n\nText: {text}')
        row = {"i": i}
        try:
            d = chat([{"role": "user", "content": prompt}], 200, 300)
            s = d["choices"][0]["message"].get("content") or ""
            row["raw_head"] = s[:120]
            def parse(x):
                o = json.loads(x)
                return o
            try: o = parse(s.strip()); row["strict"] = True
            except Exception:
                row["strict"] = False
                m = re.search(r"\{.*\}", s, re.S)
                o = parse(m.group(0)) if m else None
            if o is not None:
                row["lenient"] = True
                ok = isinstance(o, dict) and set(o) == {"name", "age", "city", "hobbies"} and isinstance(o["name"], str) and isinstance(o["age"], int) and not isinstance(o["age"], bool) and isinstance(o["city"], str) and isinstance(o["hobbies"], list) and all(isinstance(x, str) for x in o["hobbies"])
                row["schema_ok"] = bool(ok)
                row["correct"] = bool(ok and o["name"] == n and o["age"] == a and o["city"] == c and sorted(x.lower() for x in o["hobbies"]) == sorted(h))
            else:
                row["lenient"] = False
        except Exception as e:
            row["error"] = str(e)[:200]
        res.append(row)
    n = len(res)
    f = lambda k: sum(1 for r in res if r.get(k))
    return {"n": n, "strict_valid": f("strict"), "lenient_valid": f("lenient"), "schema_ok": f("schema_ok"), "correct_values": f("correct"), "errors": sum(1 for r in res if "error" in r),
            "strict_pct": round(100 * f("strict") / n, 1), "schema_pct": round(100 * f("schema_ok") / n, 1), "rows": res[:5]}


# ---- AGE-23 tool-call slice: structured function-call JSON, n=24, deterministic
TOOLS = [
    {"type": "function", "function": {"name": "get_weather", "description": "Current weather for a city", "parameters": {"type": "object", "properties": {"city": {"type": "string"}, "units": {"type": "string", "enum": ["celsius", "fahrenheit"]}}, "required": ["city", "units"]}}},
    {"type": "function", "function": {"name": "convert_currency", "description": "Convert an amount between currencies", "parameters": {"type": "object", "properties": {"amount": {"type": "number"}, "from_currency": {"type": "string"}, "to_currency": {"type": "string"}}, "required": ["amount", "from_currency", "to_currency"]}}},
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

def _extract_call(msg):
    tcs = msg.get("tool_calls") or []
    if tcs:
        fn = tcs[0].get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try: args = json.loads(args)
            except Exception: args = None
        return fn.get("name"), args, "native_tool_calls"
    s = msg.get("content") or ""
    m = re.search(r"\{.*\}", s, re.S)
    if not m: return None, None, "none"
    try: o = json.loads(m.group(0))
    except Exception: return None, None, "unparsable"
    if isinstance(o, dict) and "function" in o and isinstance(o["function"], dict): o = o["function"]
    if not isinstance(o, dict): return None, None, "not_object"
    name = o.get("name")
    args = o.get("arguments", o.get("parameters"))
    if isinstance(args, str):
        try: args = json.loads(args)
        except Exception: args = None
    return name, args, "content_json"

def tool_test(n=24):
    import random
    rnd = random.Random(SEED)
    rows = []
    sysmsg = ("You can call tools. Available tools (JSON schema): " + json.dumps(TOOLS) +
              "\nRespond with exactly one JSON object of the form {\"name\": <tool name>, \"arguments\": {...}} and nothing else.")
    for i in range(n):
        kind = i % 4
        exp_name, templ, types = TOOL_CASES[kind]
        if kind == 0:
            v = {"city": CITIES[rnd.randrange(6)], "units": rnd.choice(["celsius", "fahrenheit"])}; q = templ.format(**v)
        elif kind == 1:
            fc, tc = CUR[rnd.randrange(6)]; v = {"amount": rnd.randrange(5, 500), "fc": fc, "tc": tc}; q = templ.format(**v)
            v = {"amount": v["amount"], "from_currency": fc, "to_currency": tc}
        elif kind == 2:
            v = {"title": rnd.choice(["budget review", "paper sync", "retro", "design check"]), "day": DAYS[rnd.randrange(6)], "hour": rnd.randrange(8, 18)}; q = templ.format(**v)
        else:
            v = {"q": TOPICS[rnd.randrange(6)], "k": rnd.randrange(3, 12)}; q = templ.format(**v)
            v = {"query": v["q"], "max_results": v["k"]}
        row = {"i": i, "expected": exp_name}
        try:
            d = chat([{"role": "system", "content": sysmsg}, {"role": "user", "content": q}], 200, 300)
            name, args, how = _extract_call(d["choices"][0]["message"])
            row["via"] = how
            row["name_ok"] = name == exp_name
            def tok(t, x):
                if t == "str": return isinstance(x, str)
                if t == "num": return isinstance(x, (int, float)) and not isinstance(x, bool)
                if t == "int": return isinstance(x, int) and not isinstance(x, bool)
                return False
            row["args_ok"] = isinstance(args, dict) and all(k in args and tok(t, args[k]) for k, t in types.items())
            def eq(a, b):
                if isinstance(b, str): return isinstance(a, str) and a.strip().lower() == b.lower()
                if isinstance(b, (int, float)):
                    try: return float(a) == float(b)
                    except Exception: return False
                return a == b
            row["values_ok"] = bool(row["args_ok"] and all(eq(args[k], v[k]) for k in types))
            row["correct"] = bool(row["name_ok"] and row["values_ok"])
        except Exception as e:
            row["error"] = str(e)[:200]
        rows.append(row)
    c = sum(1 for r in rows if r.get("correct"))
    return {"n": n, "seed": SEED, "name_ok": sum(1 for r in rows if r.get("name_ok")), "args_schema_ok": sum(1 for r in rows if r.get("args_ok")),
            "correct": c, "accuracy": round(c / n, 4), "errors": sum(1 for r in rows if "error" in r), "rows": rows}

if not SKIP:
    t = time.time()
    try:
        R["json_test"] = json_test(); R["json_test"]["seconds"] = round(time.time() - t, 1)
    except Exception as e:
        R["errors"]["json_test"] = str(e)[:400]
    R["rss_peak_gb"] = rss_peak_gb(); save()

    t = time.time()
    try:
        R["tool_test"] = tool_test(24); R["tool_test"]["seconds"] = round(time.time() - t, 1)
    except Exception as e:
        R["errors"]["tool_test"] = str(e)[:400]
    save()

    # ---- inspect evals (same command for every model)
    ienv = dict(os.environ, LLAMA_BASE_URL=f"http://127.0.0.1:{PORT}/v1", LLAMA_API_KEY="x", INSPECT_LOG_FORMAT="json")
    R["inspect"] = {}
    for key, task, limit, timeout in (("gsm8k", "inspect_evals/gsm8k", N_GSM, 3600), ("ifeval", "inspect_evals/ifeval", N_IFE, 3600)):
        logdir = f"{OUT}/inspect-{key}"
        t = time.time()
        try:
            r = subprocess.run(["inspect", "eval", task, "--model", f"openai-api/llama/{NAME}", "--max-connections", "1", "--max-tokens", str(MAXTOK), "--temperature", "0", "--seed", str(SEED),
                                "--limit", str(limit), "--log-dir", logdir, "--log-format", "json"], env=ienv, capture_output=True, text=True, timeout=timeout)
            rc, tail = r.returncode, (r.stdout + r.stderr)[-700:]
        except subprocess.TimeoutExpired:
            rc, tail = -9, "timeout"
        logs = sorted(glob.glob(f"{logdir}/*.json"))
        e = {"rc": rc, "seconds": round(time.time() - t, 1)}
        if logs:
            try:
                d = json.load(open(logs[-1])); res = d.get("results") or {}
                m = {}
                for s in res.get("scores", []):
                    for k, v in (s.get("metrics") or {}).items(): m[f"{s.get('name')}.{k}"] = v.get("value")
                e.update(status=d.get("status"), n=res.get("completed_samples", res.get("total_samples")), metrics=m)
                # output-length stats from samples
                toks = [((s.get("model_usage") or {}) and sum(u.get("output_tokens", 0) for u in s["model_usage"].values())) for s in d.get("samples", [])]
                toks = [x for x in toks if x]
                if toks: e["mean_output_tokens"] = round(sum(toks) / len(toks), 1)
            except Exception as ex:
                e["parse_error"] = str(ex)
        if rc != 0 or not logs: e["tail"] = tail
        R["inspect"][key] = e
        if rc != 0: R["errors"][f"inspect_{key}"] = tail[-300:]
        save()
R["rss_peak_gb"] = rss_peak_gb()
R["total_seconds"] = round(time.time() - t0, 1)
srv.terminate()
# ---- AGE-23 quality and quality per runner-minute (GitHub bills each job rounded up to a whole minute)
def _acc(d, *keys):
    if not isinstance(d, dict): return None
    for k in keys:
        v = (d.get("metrics") or {}).get(k)
        if isinstance(v, (int, float)): return float(v)
    return None
comps = {}
g = _acc(R.get("inspect", {}).get("gsm8k"), "match.accuracy", "match.mean", "accuracy.mean", "accuracy", "exact_match.mean")
if g is not None: comps["gsm8k_accuracy"] = round(g, 4)
f = _acc(R.get("inspect", {}).get("ifeval"), "prompt_level_strict.mean", "prompt_strict_acc.mean", "accuracy.mean", "final_acc.mean")
if f is None:
    mm = (R.get("inspect", {}).get("ifeval") or {}).get("metrics") or {}
    for k, v in mm.items():
        if isinstance(v, (int, float)) and "strict" in k and "prompt" in k: f = float(v); break
if f is not None: comps["ifeval_prompt_strict"] = round(f, 4)
jt = R.get("json_test") or {}
if jt.get("n"): comps["json_correct"] = round(jt.get("correct_values", 0) / jt["n"], 4)
tt = R.get("tool_test") or {}
if tt.get("n"): comps["tool_call_accuracy"] = round(tt.get("correct", 0) / tt["n"], 4)
R["quality_components"] = comps if comps else "NOT_FOUND"
R["quality_missing"] = [k for k in ("gsm8k_accuracy", "ifeval_prompt_strict", "json_correct", "tool_call_accuracy") if k not in comps]
R["quality"] = round(sum(comps.values()) / len(comps), 4) if comps else "NOT_FOUND"
billed = max(1, math.ceil(R["total_seconds"] / 60))
R["billed_minutes_est"] = billed
R["quality_per_runner_minute"] = round(R["quality"] / billed, 5) if comps else "NOT_FOUND"
# Clean composite: GSM8K + IFEval prompt-strict + tool-call accuracy. JSON reliability is reported separately.
# Missing components stay out of the mean (NOT_FOUND is never scored 0).
clean_keys = ("gsm8k_accuracy", "ifeval_prompt_strict", "tool_call_accuracy")
clean = {k: comps[k] for k in clean_keys if k in comps}
R["quality_clean_components"] = clean if clean else "NOT_FOUND"
R["quality_clean_missing"] = [k for k in clean_keys if k not in clean]
R["quality_clean"] = round(sum(clean.values()) / len(clean), 4) if clean else "NOT_FOUND"
R["quality_clean_per_runner_minute"] = round(R["quality_clean"] / billed, 5) if clean else "NOT_FOUND"
save()
print("RESULT_JSON_BEGIN"); print(json.dumps(R)); print("RESULT_JSON_END")
