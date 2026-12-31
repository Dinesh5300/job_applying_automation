---
description: Run every check that actually exists in the repo and report real pass/fail output
---

Verify the current repository state for: $ARGUMENTS
(If nothing is given, verify the whole repo at its current phase.)

Do not change code unless the user explicitly asked for fixes. Steps:

1. If `scripts/preflight.ps1` exists, run `powershell -ExecutionPolicy Bypass -File scripts/preflight.ps1` and report its result.
2. Discover the checks that actually exist. Only run what is present: backend lint/typecheck/tests (for example pytest from `worker/`, `db/`, or the repo root), frontend lint/typecheck/build/tests in `dashboard/` (read `package.json` scripts instead of guessing), migration up/down check, and any phase-specific test script named in `AGENTS.md`. If a focus path or test name was given, run the narrowest relevant checks first.
3. If a check has no command or files yet, report it as "not available yet" instead of skipping silently.
4. Never claim anything passed without running it. Do not install new tools just to make a check exist; report what is missing.

Report: exact commands run, real result for each (pass / fail / not available), failures with file paths and error lines, and what could not be verified.
