---
description: Execute the approved Plan v2 phase end-to-end (or only produce its plan when the session is in Plan mode)
---

Phase request: $ARGUMENTS
(If empty, pick the next incomplete phase after the last completed one and say which one you picked.)

1. Read `AGENTS.md` and load the `job-platform-rules` skill. Follow **Plan v2** from the conversation, not the earlier v1 plan.
2. If the current agent is read-only / plan: do **not** edit files. Return the phase plan only: scope in/out, files, schema, contracts, tests, exit gate, risks, and open questions.
3. Otherwise, before editing: state the phase number, scope in/out, the exact steps, the exit gate, which earlier phases are complete and how you verified that. If a prerequisite phase is incomplete, or `scripts/preflight.ps1` fails for a phase that needs Docker/Python, stop and report the blocker.
4. Implement only what is in scope for this phase. Do not build features from later phases. Keep the safety defaults from `AGENTS.md` intact (`DRY_RUN=true`, `AUTO_SUBMIT_MODE=off`, `VOICE_ENABLED=false`, `AUTOMATION_PAUSED=false`, daily LLM cap). Safety rules go in the policy engine with negative tests, not only in prose.
5. Run the checks that exist plus any new tests. Update the verification section of `AGENTS.md` only when real commands start existing. Do not weaken tests or rules to get green.
6. Report: files created/changed, exact commands run with real output, exit-gate status (met / not met and why), what is incomplete, and the next step. Never claim results you did not observe.
