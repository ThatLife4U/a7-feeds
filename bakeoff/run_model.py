#!/usr/bin/env python3
"""One model, identical harness. Writes out/<name>/result.json. Only public data. Nothing is invented: every failure is recorded as an error string.
usage: run_model.py NAME HF_REPO GGUF_FILE [--skip-evals]"""
import glob, json, os, re, subprocess, sys, time, shutil, urllib.request

NAME, REPO, FILE = sys.argv[1:4]
SKIP = "--skip-evals" in sys.argv
LLAMA_TAG = os.environ.get("LLAMA_TAG", "b12977")
HOME = os.path.expanduser("~")
D = f"{HOME}/llama-cache"
OUT = f"out/{NAME}"
os.makedirs(OUT, exist_ok=True)
os.makedirs(D, exist_ok=True)
N_GSM = int(os.environ.get("N_GSM", "30"))
N_IFE = int(os.environ.get("N_IFE", "30"))
N_JSON = 30
MAXTOK = int(os.environ.get("MAXTOK", "512"))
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

if not SKIP:
    t = time.time()
    try:
        R["json_test"] = json_test(); R["json_test"]["seconds"] = round(time.time() - t, 1)
    except Exception as e:
        R["errors"]["json_test"] = str(e)[:400]
    R["rss_peak_gb"] = rss_peak_gb(); save()

    # ---- inspect evals (same command for every model)
    ienv = dict(os.environ, LLAMA_BASE_URL=f"http://127.0.0.1:{PORT}/v1", LLAMA_API_KEY="x", INSPECT_LOG_FORMAT="json")
    R["inspect"] = {}
    for key, task, limit, timeout in (("gsm8k", "inspect_evals/gsm8k", N_GSM, 3600), ("ifeval", "inspect_evals/ifeval", N_IFE, 3600)):
        logdir = f"{OUT}/inspect-{key}"
        t = time.time()
        try:
            r = subprocess.run(["inspect", "eval", task, "--model", f"openai-api/llama/{NAME}", "--max-connections", "1", "--max-tokens", str(MAXTOK), "--temperature", "0",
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
save()
print("RESULT_JSON_BEGIN"); print(json.dumps(R)); print("RESULT_JSON_END")
