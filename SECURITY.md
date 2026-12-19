# Security notes

ProofCheck executes candidate code — that is its purpose — so be precise
about the trust boundary:

- Candidate code runs in a **child process** with a timeout that kills the
  whole process tree, in a temp working directory, with a scrubbed
  environment and size-capped output/results channels. This protects
  against crashes, hangs and output flooding (a hard CPU/memory cap is not
  available in pure stdlib — abusive code can still burn CPU until the
  timeout). It does **not** protect against malicious code: the
  child runs with your user permissions and can read/write anything you
  can. **Only check code you wrote or generated. For untrusted downloads,
  scan first with SkillSentry** (https://github.com/shreyankggowda23ai-debug/skillsentry).
- Spec property expressions (`expr`/`when`) are evaluated with restricted
  builtins, but a spec is still trusted input — treat spec files as code.
- Reports contain generated inputs and exception messages from the
  candidate run; they contain no credentials unless your code prints them.

Report vulnerabilities via a GitHub issue (no live secrets/payloads in
public issues, please).
