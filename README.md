# ProofCheck

**Don't trust AI-generated code. Prove it — then break it on purpose, before it breaks you.**

AI assistants write code fast, mostly by guessing. ProofCheck is the loop
breaker: you hand it a tiny **spec** (what the function must always do),
and it attacks the function with boundary and edge-case inputs in a
time-boxed subprocess. Survives everything → `PROVED`. Breaks → `FAILED`
with the **exact counterexample input** that broke it, so you (or your AI
agent) can fix and re-run in seconds.

Inspired by Anthropic's Rattle + AnTT research (agents that must *prove*
their code won't crash, with fast compile-check loops) — ProofCheck brings
the same prove→fix→prove loop to ordinary Python today.

## Quick start

```bash
python proofcheck.py check candidate.py --spec spec.json
```

`spec.json` — inputs domains + properties that must always hold:

```json
{
  "function": "divide",
  "params": [
    {"name": "a", "type": "int", "min": -100, "max": 100},
    {"name": "b", "type": "int", "min": -10, "max": 10}
  ],
  "properties": [
    {"name": "never_crashes", "kind": "no_crash"},
    {"name": "div_by_zero_is_none", "kind": "expr", "when": "b == 0", "expr": "result is None"}
  ]
}
```

Output:

```
Verdict: FAILED
  [FAIL] never_crashes
      counterexample args={'a': 0, 'b': 0}
      detail: raised ZeroDivisionError: division by zero
```

Property kinds: `no_crash`, `returns_type` (`type`: int/float/number/str/
bool/list/dict/tuple/set/none), `expr` (whitelist-evaluated expression over param
names + `result`/`error` — no attribute access, no imports, only approved
safe calls; optional `when` guard. A guard that never fires **fails** the
property instead of passing vacuously.) Param types: `int`,
`float`, `str`, `bool`, `list`/`list_int`, each with edge values
(`min-1, min, min+1, -1, 0, 1, max-1, max, max+1`, empty/unicode/huge
strings…), `nullable: true` adds `None`. Seeded random combos fill the
case budget deterministically. `--json report.json` for machine reports.

Exit codes: `0` PROVED · `1` FAILED (counterexample) ·
`2` runner ERROR (timeout/missing function) · `3` usage/spec error.

## The agent rule (this is the point)

Drop this into your AI assistant's instructions (`CLAUDE.md`, Cursor rules,
custom instructions):

```
After writing any function, prove it before you show me:
1. Write a spec.json (params with types/ranges + properties that must hold;
   always include no_crash).
2. Run: python proofcheck.py check <file> --spec spec.json
3. If FAILED: read the counterexample, fix the code, re-run. Loop until
   PROVED (max 5 rounds, then report the stuck counterexample to me).
4. Never claim code works without a PROVED run or a shown counterexample.
```

## Safety & honesty

- Candidate code runs in a **subprocess with a timeout that kills the
  whole process tree**, in a temp directory, with a scrubbed environment
  and size-capped output/results. That isolates crashes, hangs and output
  flooding — it is **not** a security sandbox against malicious code (the
  code runs with your user permissions). Scan untrusted code with
  [SkillSentry](https://github.com/shreyankggowda23ai-debug/skillsentry)
  first; use ProofCheck on code you wrote or generated.
- Property expressions from the spec are evaluated with restricted
  builtins. Specs are trusted input — treat them as code.
- **"PROVED" means survived the generated domain** (edges + seeded random
  cases up to `--max-cases`), not a mathematical proof like AnTT. The
  report always says so. No overselling. Candidate modules are
  single-file (sibling imports unsupported) and functions should be pure —
  stateful/random/time-based code may not reproduce a counterexample on
  replay.

## Development

```bash
python3 tests/run_tests.py   # good code PROVED, buggy code FAILED w/ b=0 counterexample
```

Stdlib only, Python ≥3.9. MIT licensed — see `LICENSE`.
