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

    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nALL TESTS PASSED")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
