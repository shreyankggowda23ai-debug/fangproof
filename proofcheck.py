#!/usr/bin/env python3
"""ProofCheck: prove-it-or-break-it verification for AI-generated Python.

You give it a tiny spec (function + input domains + properties that must
always hold). ProofCheck generates boundary/edge-case inputs, runs the
function in a time-boxed subprocess, and checks every property.

Verdict is PROVED (survived the whole generated domain) or FAILED with a
concrete counterexample input - the exact case that broke the code - so an
AI agent can fix and re-loop in seconds. This is proof by exhaustive edge
testing, NOT mathematical proof (see README).

Usage:
    python proofcheck.py check candidate.py --spec spec.json [--json out.json]

Exit codes: 0 PROVED · 1 FAILED (counterexample found) ·
            2 runner ERROR (timeout / missing function / child crash) ·
            3 usage/spec error
"""
import argparse
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CHILD_CODE = r"""
import importlib.util, json, sys, traceback
data = json.loads(sys.stdin.read())
spec = importlib.util.spec_from_file_location("candidate", data["module"])
mod = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(mod)
except Exception:
    traceback.print_exc()
    sys.exit(4)
if not hasattr(mod, data["function"]):
    print("PROOFCHECK_NO_FUNCTION: " + data["function"], file=sys.stderr)
    sys.exit(5)
fn = getattr(mod, data["function"])
out = []
for args in data["cases"]:
    try:
        r = fn(*args)
    except Exception as e:
        out.append({"status": "error", "error": f"{type(e).__name__}: {e}"})
    else:
        try:
            rj = json.loads(json.dumps(r))
        except Exception:
            rj = {"__type__": type(r).__name__, "__repr__": repr(r)[:200]}
        out.append({"status": "ok", "result": rj})
sys.stdout.write(json.dumps(out))
"""

SAFE_BUILTINS = {
    "len": len, "abs": abs, "min": min, "max": max, "sum": sum,
    "isinstance": isinstance, "int": int, "float": float, "str": str,
    "bool": bool, "list": list, "dict": dict, "tuple": tuple,
    "set": set, "range": range, "sorted": sorted, "any": any, "all": all,
    "type": type, "None": None, "True": True, "False": False,
}

TYPE_CHECKS = {
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "float": lambda v: isinstance(v, float),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "str": lambda v: isinstance(v, str),
    "bool": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "dict": lambda v: isinstance(v, dict),
    "none": lambda v: v is None,
}


def gen_values(param):
    t = param.get("type", "int")
    if t == "int":
        lo = int(param.get("min", -100))
        hi = int(param.get("max", 100))
        vals = [lo - 1, lo, lo + 1, -1, 0, 1, hi - 1, hi, hi + 1, (lo + hi) // 2]
    elif t == "float":
        lo = float(param.get("min", -100.0))
        hi = float(param.get("max", 100.0))
        vals = [lo - 1, lo, lo + 1, -1.0, -0.5, 0.0, 0.5, 1.0, hi - 1, hi, hi + 1]
    elif t == "str":
        ml = int(param.get("max_len", 1000))
        vals = ["", "a", "hello", "héllo🌍", "0", " \t\n", "x" * min(ml, 100), "x" * ml]
    elif t == "bool":
        vals = [True, False]
    elif t in ("list", "list_int"):
        vals = [[], [0], [1, -1, 2], list(range(10)), [0] * 100]
    else:
        raise ValueError(f"unknown param type: {t!r}")
    if param.get("nullable"):
        vals = vals + [None]
    seen, out = set(), []
    for v in vals:
        k = json.dumps(v, sort_keys=True, default=str)
        if k not in seen:
            seen.add(k)
            out.append(v)
    return out


def gen_cases(params, max_cases, seed):
    if not params:
        return [[]]
    edge_lists = [gen_values(p) for p in params]
    nominal = [lst[len(lst) // 2] for lst in edge_lists]
    cases, seen = [], set()

    def add(case):
        key = json.dumps(case, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            cases.append(case)

    add(nominal)
    for idx, lst in enumerate(edge_lists):
        for v in lst:
            c = list(nominal)
            c[idx] = v
            add(c)
    rng = random.Random(seed)
    attempts = 0
    while len(cases) < max_cases and attempts < max_cases * 30:
        attempts += 1
        add([rng.choice(lst) for lst in edge_lists])
    return cases[:max_cases]


def run_cases(module_path, func_name, cases, timeout):
    """Run candidate code in a time-boxed subprocess. Returns (results, error)."""
    payload = json.dumps({"module": str(module_path), "function": func_name, "cases": cases})
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
        "TEMP": tempfile.gettempdir(),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    with tempfile.TemporaryDirectory() as td:
        try:
            proc = subprocess.run(
                [sys.executable, "-c", CHILD_CODE],
                input=payload, capture_output=True, text=True,
                timeout=timeout, cwd=td, env=env,
            )
        except subprocess.TimeoutExpired:
            return None, f"timeout: candidate did not finish within {timeout}s (possible infinite loop)"
    if proc.returncode == 5:
        return None, f"function {func_name!r} not found in {module_path}"
    if proc.returncode != 0:
        return None, f"runner failed (exit {proc.returncode}): {proc.stderr.strip()[-800:]}"
    try:
        return json.loads(proc.stdout), None
    except Exception as e:
        return None, f"could not parse runner output: {e}"


def eval_expr(expr, ctx):
    return eval(expr, {"__builtins__": SAFE_BUILTINS}, dict(ctx))


def check_properties(spec, cases, results):
    params = spec.get("params", [])
    names = [p.get("name", f"arg{i}") for i, p in enumerate(params)]
    prop_results = []
    counterexamples = []
    for prop in spec.get("properties", []):
        pname = prop.get("name", prop.get("kind", "property"))
        kind = prop.get("kind", "expr")
        failure = None
        for args, res in zip(cases, results):
            ctx = dict(zip(names, args))
            ctx["args"] = args
            if res["status"] == "error":
                ctx["error"] = res["error"]
                ctx["result"] = None
            else:
                ctx["error"] = None
                ctx["result"] = res.get("result")
            try:
                if kind == "no_crash":
                    ok = res["status"] == "ok"
                    why = f"raised {res.get('error')}" if not ok else ""
                elif kind == "returns_type":
                    want = prop.get("type", "number")
                    if want not in TYPE_CHECKS:
                        raise ValueError(f"unknown returns_type: {want!r}")
                    ok = res["status"] == "ok" and TYPE_CHECKS[want](res.get("result"))
                    why = f"result={res.get('result')!r} error={res.get('error')}" if not ok else ""
                elif kind == "expr":
                    if prop.get("when") and not eval_expr(prop["when"], ctx):
                        continue
                    ok = bool(eval_expr(prop["expr"], ctx))
                    why = f"result={res.get('result')!r} error={res.get('error')}" if not ok else ""
                else:
                    raise ValueError(f"unknown property kind: {kind!r}")
            except Exception as e:
                ok = False
                why = f"property raised {type(e).__name__}: {e}"
            if not ok:
                failure = {
                    "property": pname,
                    "args": {names[i]: args[i] for i in range(len(names))},
                    "detail": why,
                }
                break
        entry = {"name": pname, "status": "PASS" if failure is None else "FAIL"}
        if failure:
            entry["counterexample"] = failure
            counterexamples.append(failure)
        prop_results.append(entry)
    return prop_results, counterexamples


def main(argv=None):
    ap = argparse.ArgumentParser(description="ProofCheck: edge-test AI code against a spec. PROVED or FAILED-with-counterexample.")
    ap.add_argument("code", help="Candidate .py file to check")
    ap.add_argument("--spec", required=True, help="Spec JSON file")
    ap.add_argument("--json", dest="json_out", default=None, help="Write JSON report to this path")
    ap.add_argument("--seed", type=int, default=12345, help="Random seed for generated cases (default 12345)")
    ap.add_argument("--max-cases", type=int, default=300, help="Max generated cases (default 300)")
    ap.add_argument("--timeout", type=int, default=30, help="Whole-run timeout seconds (default 30)")
    try:
        sys.stdout.reconfigure(errors="backslashreplace")
    except Exception:
        pass
    argv_list = list(sys.argv[1:] if argv is None else argv)
    if argv_list and argv_list[0] == "check":
        argv_list = argv_list[1:]
    args = ap.parse_args(argv_list)

    code_path = Path(args.code).resolve()
    spec_path = Path(args.spec).resolve()
    if not code_path.is_file() or not spec_path.is_file():
        print(f"error: code/spec file not found (code={code_path}, spec={spec_path})")
        return 3
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        func_name = spec["function"]
        cases = gen_cases(spec.get("params", []), args.max_cases, args.seed)
    except Exception as e:
        print(f"error: bad spec: {e}")
        return 3

    print("=" * 64)
    print("ProofCheck (edge-testing verdicts, not mathematical proof)")
    print(f"Target : {code_path.name} :: {func_name}")
    print(f"Cases  : {len(cases)} generated (seed={args.seed})")
    print("=" * 64)

    started = time.time()
    results, error = run_cases(code_path, func_name, cases, args.timeout)
    elapsed_ms = int((time.time() - started) * 1000)
    if error:
        print(f"Verdict: ERROR after {elapsed_ms} ms")
        print(f"  {error}")
        report = {"target": str(code_path), "function": func_name, "cases": len(cases),
                  "verdict": "ERROR", "error": error, "elapsed_ms": elapsed_ms,
                  "properties": [], "counterexamples": []}
        if args.json_out:
            try:
                Path(args.json_out).write_text(json.dumps(report, indent=2), encoding="utf-8")
            except OSError as e:
                print(f"error: could not write JSON report: {e}")
                return 3
        return 2

    prop_results, counterexamples = check_properties(spec, cases, results)
    passed = sum(1 for p in prop_results if p["status"] == "PASS")
    verdict = "PROVED" if not counterexamples else "FAILED"
    print(f"Ran {len(results)} cases in {elapsed_ms} ms | Properties passed: {passed}/{len(prop_results)}")
    for p in prop_results:
        print(f"  [{p['status']}] {p['name']}")
        if p["status"] == "FAIL":
            ce = p["counterexample"]
            print(f"      counterexample args={ce['args']}")
            print(f"      detail: {ce['detail']}")
    print(f"\nVerdict: {verdict}" + (" (survived the generated domain)" if verdict == "PROVED"
                                     else " (first failing inputs above - fix and re-run)"))

    if args.json_out:
        report = {"target": str(code_path), "function": func_name, "cases": len(cases),
                  "seed": args.seed, "verdict": verdict, "elapsed_ms": elapsed_ms,
                  "properties": prop_results, "counterexamples": counterexamples}
        try:
            Path(args.json_out).write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
            print(f"JSON report written: {args.json_out}")
        except OSError as e:
            print(f"error: could not write JSON report: {e}")
            return 3
    return 0 if verdict == "PROVED" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        import os as _os
        try:
            sys.stdout.flush()
        except BrokenPipeError:
            pass
        sys.stdout = open(_os.devnull, "w")
        sys.exit(1)
