#!/usr/bin/env python3
"""ProofCheck regression tests (stdlib only). Run: python3 tests/run_tests.py"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
FAILURES = []


def run(*args):
    return subprocess.run(
        [sys.executable, str(ROOT / "proofcheck.py"), *args],
        capture_output=True, text=True, timeout=180,
    )


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def main():
    good = run("check", str(FIX / "divide_good.py"), "--spec", str(FIX / "spec_divide.json"))
    check("good code exits 0 (PROVED)", good.returncode == 0, good.stdout[-400:] + good.stderr[-200:])
    check("good code prints PROVED", "Verdict: PROVED" in good.stdout)

    bad = run("check", str(FIX / "divide_buggy.py"), "--spec", str(FIX / "spec_divide.json"))
    check("buggy code exits 1 (FAILED)", bad.returncode == 1, bad.stdout[-400:] + bad.stderr[-200:])
    check("buggy code prints FAILED", "Verdict: FAILED" in bad.stdout)

    with tempfile.TemporaryDirectory() as td:
        rp = Path(td) / "report.json"
        run("check", str(FIX / "divide_buggy.py"), "--spec", str(FIX / "spec_divide.json"), "--json", str(rp))
        data = json.loads(rp.read_text(encoding="utf-8"))
        ces = data["counterexamples"]
        check("counterexample found", len(ces) >= 1)
        check("counterexample is the b=0 case",
              any(ce["args"].get("b") == 0 for ce in ces), str(ces[:2]))

    missing = run("check", str(FIX / "divide_good.py"), "--spec", str(FIX / "nope.json"))
    check("missing spec exits 3 (usage, not FAILED)", missing.returncode == 3, str(missing.returncode))

    # --- independent-audit regressions ---
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        base_spec = json.loads((FIX / "spec_divide.json").read_text(encoding="utf-8"))

        def wspec(name, obj):
            p = td / name
            p.write_text(json.dumps(obj), encoding="utf-8")
            return p

        r = run("check", str(FIX / "divide_good.py"), "--spec",
                str(wspec("empty.json", {**base_spec, "properties": []})))
        check("empty properties exits 3 (not vacuous PROVED)", r.returncode == 3, r.stdout[-200:])

        r = run("check", str(FIX / "divide_good.py"), "--spec",
                str(FIX / "spec_divide.json"), "--max-cases", "0")
        check("max-cases 0 exits 3", r.returncode == 3, str(r.returncode))

        typo = json.loads(json.dumps(base_spec))
        typo["properties"] = [{"name": "x", "kind": "no_crashh"}]
        r = run("check", str(FIX / "divide_good.py"), "--spec", str(wspec("typo.json", typo)))
        check("unknown kind exits 3 (not FAILED)", r.returncode == 3, r.stdout[-200:])

        esc = json.loads(json.dumps(base_spec))
        esc["properties"] = [{"name": "esc", "kind": "expr", "expr": "result.__class__ is not None"}]
        r = run("check", str(FIX / "divide_good.py"), "--spec", str(wspec("esc.json", esc)))
        check("attribute-escape expr exits 3", r.returncode == 3, r.stdout[-200:])

        vac = json.loads(json.dumps(base_spec))
        vac["properties"] = [{"name": "never", "kind": "expr", "when": "b == 999", "expr": "True"}]
        r = run("check", str(FIX / "divide_good.py"), "--spec", str(wspec("vac.json", vac)))
        check("never-applied property FAILs (not vacuous PASS)",
              r.returncode == 1 and "never" in r.stdout, r.stdout[-300:])

        af = td / "async_div.py"
        af.write_text("async def divide(a, b):\n    return a / b\n", encoding="utf-8")
        r = run("check", str(af), "--spec", str(FIX / "spec_divide.json"))
        check("async candidate exits 2 (ERROR)", r.returncode == 2, r.stdout[-200:])

        pf = td / "printy.py"
        pf.write_text("def divide(a, b):\n    print('noise')\n    if b == 0:\n        raise SystemExit(0)\n    return a / b\n",
                      encoding="utf-8")
        r = run("check", str(pf), "--spec", str(FIX / "spec_divide.json"))
        check("printy/SystemExit candidate FAILED not ERROR",
              r.returncode == 1 and "FAILED" in r.stdout, r.stdout[-300:])

        tf = td / "tuplefn.py"
        tf.write_text("def make(a):\n    return (a, a)\n", encoding="utf-8")
        tspec = {"function": "make", "params": [{"name": "a", "type": "int"}],
                 "properties": [{"name": "is_tuple", "kind": "returns_type", "type": "tuple"}]}
        r = run("check", str(tf), "--spec", str(wspec("tuple.json", tspec)))
        check("tuple result type preserved (PROVED)", r.returncode == 0, r.stdout[-300:])
        tspec["properties"] = [{"name": "is_list", "kind": "returns_type", "type": "list"}]
        r = run("check", str(tf), "--spec", str(wspec("list.json", tspec)))
        check("tuple does not pass as list", r.returncode == 1, r.stdout[-300:])

    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nALL TESTS PASSED")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
