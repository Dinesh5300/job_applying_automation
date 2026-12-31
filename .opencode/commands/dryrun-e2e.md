---
description: Run the DRY_RUN=true end-to-end simulation and verify no live submission path fires
---

Run the DRY_RUN end-to-end check for: $ARGUMENTS
(If nothing is given, run the full pipeline available in the current phase.)

1. Confirm the configured flags without printing any secret values: `DRY_RUN` must be `true`, record `AUTO_SUBMIT_MODE`, `AUTOMATION_PAUSED`, and `VOICE_ENABLED`. If `DRY_RUN` is not true, stop and report it; never flip it yourself.
2. Locate the E2E simulation (test or script named in `AGENTS.md`, README, or `scripts/`). If it does not exist yet, say so and stop. Do not fake a run or write a substitute simulation unless the user explicitly asked for one.
3. Run it against a disposable database only. Verify the stage transitions `discovered -> prioritized -> package_ready -> applied (dry-run receipt only) / awaiting_approval`, that package gate rejections are recorded, and that `audit_log` rows exist for approvals/overrides.
4. Check that zero real network submissions happened: every `applications` row from the run must carry a dry-run mode marker and no live confirmation ID or receipt. If any live submission is possible, treat it as a failed check and report the path.
5. Report exact commands, real output, counts per stage (discovered, ranked, tailored, gate-rejected, awaiting_approval, dry-run applied), live submission attempts (must be zero), and gaps.

Never change `DRY_RUN`, `AUTO_SUBMIT_MODE`, or allowlists without explicit user approval.
