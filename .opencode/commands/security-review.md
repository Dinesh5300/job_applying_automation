---
description: Run the security reviewer on the given scope and report ranked findings with impact and fixes
agent: security
---

Perform a security review of: $ARGUMENTS
(If nothing is given, review the whole repository at its current phase.)

1. Read `AGENTS.md` and load the `job-platform-rules` skill. Inspect what actually exists; list what is not yet built or not verifiable.
2. Check: admin auth and session handling, worker API auth token, permission checks on every approval/override/mode-change action, CSRF/CORS, secrets in code/logs/responses/browser/prompts, `.env.example` placeholders, encrypted portal tokens, PII redaction and retention, prompt-injection handling for JD/mail/portal text, confirmation gates on state-changing tools (approval, submit), upload/fetch protections, SQL injection, error leakage, dependency/container hygiene.
3. Verify the safety controls: policy engine refuses gated portals, unknown facts, and duplicates; safe flag defaults; kill switch; audit log; no automated login or CAPTCHA/2FA bypass code.
4. Run the scans that are available (bandit, pip-audit, semgrep, gitleaks, trivy, npm audit) and include real output. If a tool or target is missing, say so. Mask any secret value you find (location, not value). Do not edit files or run destructive commands.
5. Report findings ranked Critical / High / Medium / Low with impact, evidence (file:line or command output), and a concrete fix. End with what was not reviewed and why.
