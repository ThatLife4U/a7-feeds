#!/usr/bin/env python3
"""Execute a restricted, math-only subset of Python in a separate limited process."""
from __future__ import annotations

import ast
import builtins
import contextlib
import io
import itertools
import json
import math
import re
import subprocess
import sys
from fractions import Fraction
from types import SimpleNamespace

FENCE = chr(96) * 3
MATH_NAMES = (
    "sqrt isqrt gcd lcm factorial comb perm floor ceil trunc log log2 log10 exp "
    "sin cos tan asin acos atan atan2 degrees radians fabs hypot prod pi e"
).split()
ITER_NAMES = ("permutations", "combinations", "combinations_with_replacement", "product")
METHODS = set(
    "append extend pop insert remove count index reverse reverse_copy copy sort "
    "add discard union intersection difference get setdefault update keys values items "
    "split join lower upper strip startswith endswith replace find isdigit isnumeric "
    "numerator denominator limit_denominator".split()
)
ALLOWED_MODULES = {"math", "itertools", "fractions"}
ALLOWED_NODES = set(
    "Module Expr Assign AugAssign AnnAssign If For While Break Continue Pass "
    "FunctionDef Return Import ImportFrom alias arguments arg "
    "Name Load Store Constant List Tuple Set Dict Subscript Slice Attribute Call keyword "
    "BinOp UnaryOp BoolOp Compare IfExp Lambda ListComp SetComp DictComp GeneratorExp comprehension "
    "Add Sub Mult Div FloorDiv Mod Pow USub UAdd Not And Or "
    "Eq NotEq Lt LtE Gt GtE In NotIn Is IsNot BitAnd BitOr BitXor LShift RShift Invert "
    "Starred JoinedStr FormattedValue".split()
)


def extract_code(text):
    pattern = FENCE + r"(?:python|py)?[ \t]*\n(.*?)" + FENCE
    blocks = re.findall(pattern, text or "", flags=re.S | re.I)
    return blocks[-1] if blocks else None


def validate(code):
    if len(code) > 16000:
        raise ValueError("program too long")
    tree = ast.parse(code)
    for n in ast.walk(tree):
        if type(n).__name__ not in ALLOWED_NODES:
            raise ValueError("unsupported syntax: " + type(n).__name__)
        if isinstance(n, ast.Name) and n.id.startswith("_"):
            raise ValueError("private name")
        if isinstance(n, ast.Attribute):
            if n.attr.startswith("_") or n.attr not in METHODS.union(MATH_NAMES, ITER_NAMES, {"Fraction"}):
                raise ValueError("unsupported attribute: " + n.attr)
        if isinstance(n, (ast.FunctionDef, ast.arg)):
            name = n.name if isinstance(n, ast.FunctionDef) else n.arg
            if name.startswith("_"):
                raise ValueError("private name")
        if isinstance(n, ast.FunctionDef) and n.decorator_list:
            raise ValueError("decorators unsupported")
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name not in ALLOWED_MODULES or (a.asname and a.asname.startswith("_")):
                    raise ValueError("unsupported import")
        if isinstance(n, ast.ImportFrom):
            if n.level or n.module not in ALLOWED_MODULES:
                raise ValueError("unsupported import")
            for a in n.names:
                if a.name == "*" or a.name.startswith("_") or (a.asname and a.asname.startswith("_")):
                    raise ValueError("unsupported import")
    return tree


def parse_number(value):
    if isinstance(value, bool):
        raise ValueError("boolean is not an answer")
    if isinstance(value, Fraction):
        return str(value.numerator) if value.denominator == 1 else f"{value.numerator}/{value.denominator}"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return repr(value)
    raise ValueError("final value is not a finite number")


def worker(code):
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (3, 4))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))

    math_mod = SimpleNamespace(**{n: getattr(math, n) for n in MATH_NAMES if hasattr(math, n)})
    iter_mod = SimpleNamespace(**{n: getattr(itertools, n) for n in ITER_NAMES})
    frac_mod = SimpleNamespace(Fraction=Fraction)
    modules = {"math": math_mod, "itertools": iter_mod, "fractions": frac_mod}

    def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level or name not in modules:
            raise ImportError("unsupported import")
        mod = modules[name]
        for member in fromlist or ():
            if member.startswith("_") or not hasattr(mod, member):
                raise ImportError("unsupported import member")
        return mod

    names = (
        "abs all any bool dict divmod enumerate filter float int len list map max min "
        "pow range reversed round set sorted str sum tuple zip ord chr"
    ).split()
    safe = {n: getattr(builtins, n) for n in names}
    output = io.StringIO()

    def capture(*args, **kwargs):
        print(*args, **{k: v for k, v in kwargs.items() if k in ("sep", "end")}, file=output)
        if output.tell() > 20000:
            raise ValueError("too much output")

    safe.update({"__import__": safe_import, "print": capture})
    env = {"__builtins__": safe, **modules, "Fraction": Fraction}
    tree = validate(code)
    compiled = compile(tree, "<math-program>", "exec")
    steps = 0

    def trace(frame, event, arg):
        nonlocal steps
        steps += 1
        if steps > 300000:
            raise ValueError("step limit exceeded")
        return trace

    try:
        sys.setrecursionlimit(150)
        sys.settrace(trace)
        exec(compiled, env, env)
    finally:
        sys.settrace(None)
    if "answer" in env:
        value = env["answer"]
    else:
        lines = [line.strip() for line in output.getvalue().splitlines() if line.strip()]
        if not lines:
            raise ValueError("program did not set answer")
        last = lines[-1]
        if re.fullmatch(r"[-+]?\d+", last):
            value = int(last)
        elif re.fullmatch(r"[-+]?\d+/\d+", last):
            value = Fraction(last)
        else:
            value = float(last)
    return {"status": "OK", "answer": parse_number(value)}


def execute(code):
    try:
        validate(code)
    except Exception as e:
        return {"status": "FAILED", "error": f"{type(e).__name__}: {e}"[:240]}
    try:
        p = subprocess.run(
            [sys.executable, "-I", __file__, "--worker"],
            input=code, text=True, capture_output=True, timeout=6,
            env={"PATH": "/usr/bin:/bin"},
        )
        if p.returncode:
            return {"status": "FAILED", "error": f"worker exit {p.returncode}"}
        return json.loads(p.stdout.strip().splitlines()[-1])
    except subprocess.TimeoutExpired:
        return {"status": "FAILED", "error": "worker timeout"}


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    try:
        result = worker(sys.stdin.read())
    except BaseException as e:
        result = {"status": "FAILED", "error": f"{type(e).__name__}: {e}"[:240]}
    print(json.dumps(result))
