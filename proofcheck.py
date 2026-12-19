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
import ast
import json
import keyword
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CHILD_CODE = r"""
import importlib.util, inspect, json, sys, traceback
result_path = sys.argv[1]
data = json.loads(sys.stdin.read())
spec = importlib.util.spec_from_file_location("candidate", data["module"])
mod = importlib.util.module_from_spec(spec)
sys.modules["candidate"] = mod
try:
    spec.loader.exec_module(mod)
except BaseException:
    traceback.print_exc()
    sys.exit(41)
if not hasattr(mod, data["function"]):
    print("PROOFCHECK_NO_FUNCTION: " + data["function"], file=sys.stderr)
    sys.exit(42)
fn = getattr(mod, data["function"])
if not callable(fn):
    print("PROOFCHECK_NOT_CALLABLE: " + data["function"], file=sys.stderr)
    sys.exit(42)
if inspect.iscoroutinefunction(fn) or inspect.isgeneratorfunction(fn):
    print("PROOFCHECK_UNSUPPORTED: async/generator functions are not supported", file=sys.stderr)
    sys.exit(43)

def safe_repr(o):
    try:
        return repr(o)[:200]
    except Exception:
        return "<repr failed>"

def safe_str(o):
    try:
        return str(o)[:300]
    except Exception:
        return "<str failed>"

def enc(v, depth=0):
    if depth > 20:
        return {"t": "other", "type": type(v).__name__, "repr": safe_repr(v)}
    if v is None or isinstance(v, (bool, int, float, str)):
        return {"t": "value", "v": v}
    if isinstance(v, tuple):
        return {"t": "tuple", "v": [enc(x, depth + 1) for x in v]}
    if isinstance(v, (set, frozenset)):
        return {"t": "set", "v": [enc(x, depth + 1) for x in v]}
    if isinstance(v, list):
        return {"t": "list", "v": [enc(x, depth + 1) for x in v]}
    if isinstance(v, dict):
        return {"t": "dict", "v": [[enc(k, depth + 1), enc(val, depth + 1)] for k, val in v.items()]}
    return {"t": "other", "type": type(v).__name__, "repr": safe_repr(v)}

with open(result_path, "w", encoding="utf-8") as out_f:
    for args in data["cases"]:
        try:
            r = fn(*args)
            if inspect.iscoroutine(r) or inspect.isgenerator(r):
                rec = {"status": "error", "error": "unsupported: function returned a coroutine/generator (not awaited)"}
            else:
                rec = {"status": "ok", "result": enc(r)}
        except BaseException as e:
            rec = {"status": "error", "error": f"{type(e).__name__}: {safe_str(e)}"}
        out_f.write(json.dumps(rec) + "\n")
        out_f.flush()
"""

ALLOWED_FUNCS = {
    "len": len, "abs": abs, "min": min, "max": max, "sum": sum,
    "sorted": sorted, "any": any, "all": all,
}
TYPE_NAMES = {
    "int": int, "float": float, "str": str, "bool": bool,
    "list": list, "dict": dict, "tuple": tuple, "set": set, "type": type,
}
RESERVED_NAMES = {"result", "error", "args"}


def _validate_tree(tree, allowed):
    nodes = list(ast.walk(tree))
    if len(nodes) > 200:
        raise ValueError("expression too large (>200 nodes)")
    for node in nodes:
        if isinstance(node, (ast.Expression, ast.BoolOp, ast.UnaryOp, ast.BinOp,
                             ast.Compare, ast.IfExp, ast.Subscript, ast.Slice,
                             ast.Load, ast.operator, ast.unaryop, ast.boolop, ast.cmpop)):
            continue
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, (str, int, float, bool, type(None))):
                raise ValueError("blocked constant type in expression")
            continue
        if isinstance(node, ast.Name):
            if node.id not in allowed:
                raise ValueError(f"unknown name {node.id!r} in expression")
            continue
        if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            continue
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.keywords:
                raise ValueError("only simple calls to approved functions are allowed")
            if node.func.id not in ALLOWED_FUNCS and node.func.id != "isinstance":
                raise ValueError(f"call to {node.func.id!r} is not allowed")
            continue
        if isinstance(node, ast.Attribute):
            raise ValueError("attribute access is blocked in property expressions")
        raise ValueError(f"blocked expression element: {type(node).__name__}")


def _parse_and_validate(expr, allowed):
    tree = ast.parse(expr, mode="eval")
    _validate_tree(tree, allowed)
    return tree


def _resolve_type_node(node):
    if isinstance(node, ast.Name) and node.id in TYPE_NAMES:
        return TYPE_NAMES[node.id]
    if isinstance(node, ast.Tuple) and node.elts and all(
            isinstance(e, ast.Name) and e.id in TYPE_NAMES for e in node.elts):
        return tuple(TYPE_NAMES[e.id] for e in node.elts)
    raise ValueError("isinstance type argument must be an approved type name")


def _ev(node, ctx):
    if isinstance(node, ast.Expression):
        return _ev(node.body, ctx)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return ctx[node.id]
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            val = True
            for v in node.values:
                val = _ev(v, ctx)
                if not val:
                    return val
            return val
        val = False
        for v in node.values:
            val = _ev(v, ctx)
            if val:
                return val
        return val
    if isinstance(node, ast.UnaryOp):
        v = _ev(node.operand, ctx)
        if isinstance(node.op, ast.Not):
            return not v
        if isinstance(node.op, ast.USub):
            return -v
        if isinstance(node.op, ast.UAdd):
            return +v
        raise ValueError("blocked unary operator")
    if isinstance(node, ast.BinOp):
        l = _ev(node.left, ctx)
        r = _ev(node.right, ctx)
        if isinstance(node.op, ast.Pow) and isinstance(r, (int, float)) and abs(r) > 1000:
            raise ValueError("exponent too large")
        if isinstance(node.op, ast.Mult):
            if isinstance(l, (str, list)) and isinstance(r, int) and len(l) * abs(r) > 100000:
                raise ValueError("multiplication result too large")
            if isinstance(r, (str, list)) and isinstance(l, int) and len(r) * abs(l) > 100000:
                raise ValueError("multiplication result too large")
        if isinstance(node.op, ast.Add):
            return l + r
        if isinstance(node.op, ast.Sub):
            return l - r
        if isinstance(node.op, ast.Mult):
            return l * r
        if isinstance(node.op, ast.Div):
            return l / r
        if isinstance(node.op, ast.FloorDiv):
            return l // r
        if isinstance(node.op, ast.Mod):
            return l % r
        if isinstance(node.op, ast.Pow):
            return l ** r
        raise ValueError("blocked binary operator")
    if isinstance(node, ast.Compare):
        left = _ev(node.left, ctx)
        for op, comp in zip(node.ops, node.comparators):
            right = _ev(comp, ctx)
            if isinstance(op, ast.Eq):
                ok = left == right
            elif isinstance(op, ast.NotEq):
                ok = left != right
            elif isinstance(op, ast.Lt):
                ok = left < right
            elif isinstance(op, ast.LtE):
                ok = left <= right
            elif isinstance(op, ast.Gt):
                ok = left > right
            elif isinstance(op, ast.GtE):
                ok = left >= right
            elif isinstance(op, ast.In):
                ok = left in right
            elif isinstance(op, ast.NotIn):
                ok = left not in right
            elif isinstance(op, ast.Is):
                ok = left is right
            elif isinstance(op, ast.IsNot):
                ok = left is not right
            else:
                raise ValueError("blocked comparison operator")
            if not ok:
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _ev(node.body if _ev(node.test, ctx) else node.orelse, ctx)
    if isinstance(node, ast.List):
        return [_ev(e, ctx) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_ev(e, ctx) for e in node.elts)
    if isinstance(node, ast.Set):
        return {_ev(e, ctx) for e in node.elts}
    if isinstance(node, ast.Dict):
        out = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                raise ValueError("dict unpacking is blocked")
            out[_ev(k, ctx)] = _ev(v, ctx)
        return out
    if isinstance(node, ast.Subscript):
        val = _ev(node.value, ctx)
        if isinstance(node.slice, ast.Slice):
            sl = node.slice
            idx = slice(_ev(sl.lower, ctx) if sl.lower else None,
                        _ev(sl.upper, ctx) if sl.upper else None,
                        _ev(sl.step, ctx) if sl.step else None)
        else:
            idx = _ev(node.slice, ctx)
        return val[idx]
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise ValueError("blocked call")
        fname = node.func.id
        if fname == "isinstance":
            if len(node.args) != 2:
                raise ValueError("isinstance expects 2 arguments")
            return isinstance(_ev(node.args[0], ctx), _resolve_type_node(node.args[1]))
        if fname not in ALLOWED_FUNCS:
            raise ValueError(f"call to {fname!r} is not allowed")
        return ALLOWED_FUNCS[fname](*[_ev(a, ctx) for a in node.args])
    raise ValueError(f"blocked expression element: {type(node).__name__}")


def eval_expr(expr, ctx):
    allowed = set(ctx) | set(ALLOWED_FUNCS) | set(TYPE_NAMES) | {"True", "False", "None", "isinstance"}
    tree = _parse_and_validate(expr, allowed)
    env = {**ALLOWED_FUNCS, **TYPE_NAMES, **ctx}
    return _ev(tree, env)


def validate_spec(spec):
    """Return an error string, or None if the spec is runnable."""
    if not isinstance(spec, dict):
        return "spec must be a JSON object"
    fn = spec.get("function")
    if not isinstance(fn, str) or not fn.isidentifier() or keyword.iskeyword(fn):
        return "spec.function must be a valid identifier"
    params = spec.get("params", [])
    if not isinstance(params, list):
        return "spec.params must be a list"
    names = set()
    for p in params:
        if not isinstance(p, dict):
            return "each param must be an object"
        nm = p.get("name")
        if not isinstance(nm, str) or not nm.isidentifier() or keyword.iskeyword(nm):
            return f"invalid param name: {nm!r}"
        if nm in RESERVED_NAMES:
            return f"param name {nm!r} is reserved (result/error/args)"
        if nm in names:
            return f"duplicate param name: {nm!r}"
        names.add(nm)
        t = p.get("type", "int")
        if t not in ("int", "float", "str", "bool", "list", "list_int"):
            return f"unknown param type for {nm}: {t!r}"
        if t in ("int", "float") and "min" in p and "max" in p and p["min"] > p["max"]:
            return f"param {nm}: min must be <= max"
        if t == "str" and int(p.get("max_len", 1000)) > 10000:
            return f"param {nm}: max_len capped at 10000"
    props = spec.get("properties")
    if not isinstance(props, list) or not props:
        return "spec must define at least one property"
    allowed = set(names) | RESERVED_NAMES | set(ALLOWED_FUNCS) | set(TYPE_NAMES) | {"True", "False", "None", "isinstance"}
    for prop in props:
        if not isinstance(prop, dict) or not prop.get("name"):
            return "each property needs a name"
        kind = prop.get("kind", "expr")
        if kind not in ("no_crash", "returns_type", "expr"):
            return f"unknown property kind for {prop.get('name')}: {kind!r}"
        if kind == "returns_type" and prop.get("type", "number") not in TYPE_CHECKS:
            return f"unknown returns_type for {prop.get('name')}: {prop.get('type')!r}"
        if kind == "expr":
            if not prop.get("expr"):
                return f"property {prop.get('name')} needs an expr"
            for key in ("expr", "when"):
                if prop.get(key):
                    try:
                        _parse_and_validate(prop[key], allowed)
                    except Exception as e:
                        return f"bad {key} in property {prop.get('name')}: {e}"
    return None


def safe_str(v):
    try:
        return str(v)[:300]
    except Exception:
        return "<unprintable>"


def safe_repr(v):
    try:
        return repr(v)[:200]
    except Exception:
        return "<repr failed>"


_SECRET_RE = re.compile(
    r"(discord\.com/api/webhooks/\S+|hooks\.slack\.com/services/\S+|"
    r"gh[opsu]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|"
    r"sk-[A-Za-z0-9_-]{8,}|AKIA[0-9A-Z]{12,}|"
    r"(password|passwd|client_secret|db_pass|database_password)\s*[:=]\s*\S+)"
)


def redact_text(s):
    return _SECRET_RE.sub("[REDACTED]", str(s))

TYPE_CHECKS = {
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "float": lambda v: isinstance(v, float),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "str": lambda v: isinstance(v, str),
    "bool": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "dict": lambda v: isinstance(v, dict),
    "tuple": lambda v: isinstance(v, tuple),
    "set": lambda v: isinstance(v, (set, frozenset)),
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


def decode_value(node):
    if not isinstance(node, dict) or "t" not in node:
        return node
    t = node["t"]
    if t == "value":
        return node.get("v")
    if t == "list":
        return [decode_value(x) for x in node.get("v", [])]
    if t == "tuple":
        return tuple(decode_value(x) for x in node.get("v", []))
    if t == "set":
        vals = [decode_value(x) for x in node.get("v", [])]
        try:
            return set(vals)
        except TypeError:
            return vals
    if t == "dict":
        out = {}
        for pair in node.get("v", []):
            if isinstance(pair, list) and len(pair) == 2:
                k = decode_value(pair[0])
                try:
                    out[k] = decode_value(pair[1])
                except TypeError:
                    out[safe_repr(k)] = decode_value(pair[1])
        return out
    return ("__proofcheck_other__", node.get("type"), node.get("repr"))


def run_cases(module_path, func_name, cases, timeout):
    """Run candidate code in a time-boxed subprocess. Returns (results, error).

    Results travel over a dedicated file (candidate prints go to separate
    log files, size-capped on read). On timeout the whole process tree
    is killed (taskkill /T) so grandchildren can't outlive the run.
    """
    payload = json.dumps({"module": str(module_path), "function": func_name, "cases": cases})
    if len(payload) > 20_000_000:
        return None, "generated case payload too large (>20 MB)"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
        "TEMP": tempfile.gettempdir(),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    with tempfile.TemporaryDirectory() as td:
        result_path = os.path.join(td, "results.jsonl")
        out_path = os.path.join(td, "candidate_stdout.log")
        err_path = os.path.join(td, "candidate_stderr.log")
        with open(out_path, "wb") as out_f, open(err_path, "wb") as err_f:
            proc = subprocess.Popen(
                [sys.executable, "-c", CHILD_CODE, result_path],
                stdin=subprocess.PIPE, stdout=out_f, stderr=err_f,
                cwd=td, env=env, text=True, encoding="utf-8", errors="backslashreplace",
            )
            try:
                proc.communicate(input=payload, timeout=timeout)
            except subprocess.TimeoutExpired:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True)
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    pass
                return None, f"timeout: candidate did not finish within {timeout}s (process tree killed)"
        rc = proc.returncode
        try:
            err_tail = Path(err_path).read_text(encoding="utf-8", errors="ignore").strip()[-800:]
        except OSError:
            err_tail = ""
        if rc == 42:
            return None, f"function {func_name!r} not found or not callable in {module_path.name}"
        if rc == 43:
            return None, "unsupported: async/generator functions are not supported (wrap in a regular function)"
        if rc != 0:
            return None, f"runner failed (exit {rc}): {err_tail}"
        try:
            if os.path.getsize(result_path) > 5_000_000:
                return None, "runner results too large (>5 MB) - candidate output not trusted"
            raw_lines = Path(result_path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as e:
            return None, f"no runner results: {e}"
        if len(raw_lines) != len(cases):
            return None, f"runner returned {len(raw_lines)} results for {len(cases)} cases (incomplete run)"
        results = []
        for ln in raw_lines:
            try:
                rec = json.loads(ln)
            except Exception:
                return None, "malformed runner result line"
            if not isinstance(rec, dict) or rec.get("status") not in ("ok", "error"):
                return None, "malformed runner result record"
            if rec["status"] == "ok":
                results.append({"status": "ok", "result": decode_value(rec.get("result"))})
            else:
                results.append({"status": "error", "error": str(rec.get("error", ""))[:300]})
        return results, None


# eval_expr is defined above (whitelist AST evaluator - no builtin eval).


def check_properties(spec, cases, results):
    params = spec.get("params", [])
    names = [p.get("name", f"arg{i}") for i, p in enumerate(params)]
    prop_results = []
    counterexamples = []
    for prop in spec.get("properties", []):
        pname = prop.get("name", prop.get("kind", "property"))
        kind = prop.get("kind", "expr")
        failure = None
        applicable = 0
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
                if kind == "expr" and prop.get("when") and not eval_expr(prop["when"], ctx):
                    continue
                applicable += 1
                if kind == "no_crash":
                    ok = res["status"] == "ok"
                    why = f"raised {redact_text(safe_str(res.get('error')))}" if not ok else ""
                elif kind == "returns_type":
                    want = prop.get("type", "number")
                    if want not in TYPE_CHECKS:
                        raise ValueError(f"unknown returns_type: {want!r}")
                    ok = res["status"] == "ok" and TYPE_CHECKS[want](res.get("result"))
                    why = f"result={redact_text(safe_repr(res.get('result')))} error={redact_text(safe_str(res.get('error')))}" if not ok else ""
                elif kind == "expr":
                    ok = bool(eval_expr(prop["expr"], ctx))
                    why = f"result={redact_text(safe_repr(res.get('result')))} error={redact_text(safe_str(res.get('error')))}" if not ok else ""
                else:
                    raise ValueError(f"unknown property kind: {kind!r}")
            except Exception as e:
                ok = False
                why = f"property raised {type(e).__name__}: {redact_text(safe_str(e))}"
            if not ok:
                failure = {
                    "property": pname,
                    "args": {names[i]: args[i] for i in range(len(names))},
                    "detail": why,
                }
                break
        if failure is None and applicable == 0:
            failure = {
                "property": pname,
                "args": None,
                "detail": "property never applied (when-guard matched 0 cases - check for a typo)",
            }
        entry = {"name": pname, "status": "PASS" if failure is None else "FAIL"}
        if failure:
            entry["counterexample"] = failure
            counterexamples.append(failure)
        prop_results.append(entry)
    return prop_results, counterexamples


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"error: {message}", file=sys.stderr)
        sys.exit(3)


def main(argv=None):
    ap = _Parser(description="ProofCheck: edge-test AI code against a spec. PROVED or FAILED-with-counterexample.")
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
    if args.max_cases < 1 or args.timeout < 1:
        print("error: --max-cases and --timeout must be >= 1")
        return 3
    try:
        if spec_path.stat().st_size > 1_000_000:
            print("error: bad spec: spec file too large (>1 MB)")
            return 3
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec_err = validate_spec(spec)
        if spec_err:
            print(f"error: bad spec: {spec_err}")
            return 3
        func_name = spec["function"]
        cases = gen_cases(spec.get("params", []), args.max_cases, args.seed)
        if not cases:
            print("error: bad spec: generated zero cases")
            return 3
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
        report = {"target": code_path.name, "function": func_name, "cases": len(cases),
                  "verdict": "ERROR", "error": error, "elapsed_ms": elapsed_ms,
                  "properties": [], "counterexamples": []}
        if args.json_out:
            try:
                Path(args.json_out).write_text(json.dumps(report, indent=2), encoding="utf-8")
            except OSError as e:
                print(f"warning: could not write JSON report: {e}", file=sys.stderr)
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
        report = {"target": code_path.name, "function": func_name, "cases": len(cases),
                  "seed": args.seed, "verdict": verdict, "elapsed_ms": elapsed_ms,
                  "properties": prop_results, "counterexamples": counterexamples}
        try:
            Path(args.json_out).write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
            print(f"JSON report written: {args.json_out}")
        except OSError as e:
            print(f"warning: could not write JSON report: {e}", file=sys.stderr)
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
        sys.exit(3)
