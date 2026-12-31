# AGENTS.md — Job_applying_auto

## Repository status
- GitHub remote: https://github.com/Dinesh5300/job_applying_automation (branch `main`).
- **Phase 0 complete (OpenCode setup only).** The repo contains rules, agents, skills, commands, and a preflight script. There is **no application code, manifest, migration, test suite, or CI yet** — do not invent or assume commands. Do not start Phase 1 until `scripts/preflight.ps1` passes.
- Phase 0 environment status (2026-12-31; re-check with `scripts/preflight.ps1`): **preflight passes with 1 warning** (the workspace path `D:\automation tools\Job_applying_auto` contains a space — quote all paths; some Docker/volume tooling misbehaves with spaces). Docker Desktop 4.103.0 is running (Docker 29.10.2, Compose v5.8.1, WSL2 distro `docker-desktop`, Linux containers; `docker run --rm hello-world` verified). Python 3.12.10 is available as `py -3` (the `python`/`python3` aliases are Microsoft Store stubs — do not call them); `uv 0.11.28`, Node 24, npm, Git are present.
- Build order (Plan v2): Phase 1 foundation + safety rails -> Phase 2 Fact Bank + Package Generator -> Phase 3 public-ATS scout + ranker + dedup + Telegram -> Phase 4 executor + approval queue + minimal dashboard -> Phase 5 tracker + watchdog + operations -> Phase 6 full dashboard -> Phase 7 more sources + security + deploy + probation -> Phase 8 optional Voice Briefing. Do not move past a phase until its exit gate is met.
- Planned monorepo (not created yet): `/worker` (Python 3.12+, FastAPI, Playwright, Postgres `SKIP LOCKED` queue), `/db` (PostgreSQL 16 + SQLAlchemy + Alembic), `/dashboard` (Next.js App Router + TypeScript + Tailwind). `docker-compose.yml` services: worker, api, postgres, dashboard.

## How we work (OpenCode Masterclass method)
- Rules live here. Repeatable knowledge lives in `.opencode/skills/job-platform-rules/SKILL.md` (load it for any agent, schema, API, adapter, or dashboard work). Workflows live in `.opencode/commands/`: `/verify`, `/phase`, `/security-review`, `/dryrun-e2e`. Build-time specialists live in `.opencode/agents/`: `architect`, `backend`, `database`, `ai-pipeline`, `frontend`, `tester`, `security`, `devops`.
- Plan and get approval before coding. Build one phase at a time. After each phase report: files changed, commands run, real test output, what is incomplete. Never claim a check passed without running it.
- Build-time agents in `.opencode/agents/` are not the product. The 7 runtime agents are Python modules in `/worker` (see below).
- Install skills.sh skills per phase (a few at a time) with `npx skills add <owner/repo> --skill <name> -p -a opencode -y`; they land in `.agents/skills/` and are pinned by `skills-lock.json`. Read a skill's `SKILL.md` before installing low-adoption ones. Never install stealth, anti-bot, CAPTCHA-bypass, or mass-auto-apply skills. Resume skills are style helpers only; this file and the fact gate win.
- Installed skills (Phase 0-1 batch, 12): `writing-plans`, `executing-plans`, `verification-before-completion`, `systematic-debugging`, `test-driven-development`, `subagent-driven-development`, `fastapi`, `fastapi-templates`, `postgresql-table-design`, `sqlalchemy-alembic-expert-best-practices-code-review`, `docker-compose-patterns`, `security-audit`. Phase 2 batch (not installed yet): `gemini-api-dev`, `pdf`, `resume-ats-optimizer`, `resume-tailor`, `resume-bullet-writer`, `cost-aware-llm-pipeline`; other phases install their own skills when the phase starts.
- Config changes in `opencode.json` / `.opencode/` apply live; use `/reload` only if something looks stale.

## Candidate and ranking rules
- Candidate: Dinesh Athiyannan, B.E. Electrical & Electronics Engineering, Excel Engineering College, expected 2027. GitHub `Dinesh5300`, LinkedIn `dinesh-a-dev`, email `dinesh143code@gmail.com`.
- Domain priority is strict: **#1 Robotics / Autonomy / Control** (ROS 2, SLAM/Nav2, kinematics, manipulators), **#2 Embedded Firmware / Embedded Linux** (C/C++, ESP32, STM32, Raspberry Pi, CAN/I2C/SPI/UART/PWM), **#3 Edge AI / CV / Physics-Informed Simulation** (OpenCV, TinyML, EV BMS, MATLAB/Simulink). Hard-reject sales, e-commerce web, and generic non-engineering ops.
- Locations: Bengaluru (preferred), Remote India, or paid relocation. Internships first, then 2027 new-grad/junior roles.
- Compensation: maximize verified stipend/CTC only among roles that clear domain fit. Store raw pay text plus parsed value, period, `pay_type` (fixed / variable / ESOP / undisclosed), intern-vs-full-time, and confidence; never compare monthly to LPA directly; undisclosed uses a neutral baseline, never a guess. User override in the dashboard is allowed.
- Score (0-100): Domain 40 + Compensation 25 + Freshness 15 + Location/Eligibility 15 + Direct-portal feasibility 5. Weights live in versioned `scoring_weights` with rollback; changing them needs user approval and passing `eval_cases`.
- Freshness uses `min(posted_at, first_seen_at)` and flags uncertain `posted_at`. Store timestamps in UTC, display IST; daily cap resets at IST midnight; ghosting is measured from apply time.
- Thresholds: Telegram alert at `score >= 80`; tailor at `score >= 60`; `auto_submit_eligible` only for a friendly ATS adapter with no CAPTCHA and `score >= 70`. Eligible never means "must submit" (see safety defaults).

## Non-negotiable policies
- **Zero hallucination, evidence-backed**: every generated bullet cites a `fact_id` in `verified_facts` that carries an `evidence_quote` and source. A numeric check (every number in a bullet must appear in the cited fact) and an independent second-pass entailment check must pass. Keep proven built skills separate from in-progress roadmap skills; roadmap facts never appear as proven bullets. Never invent skills, metrics, employers, degrees, GPAs, or production ROS 2/STM32 experience. Failure -> one auto-revision, then dead-letter/manual review.
- **Keyword policy**: show matched / missing / cannot-claim (not in the fact bank). Only must-have keywords backed by facts count; keyword-density cap and readability check; no stuffing.
- **Anti-bot compliance**: never bypass CAPTCHAs, Cloudflare/anti-bot gates, 2FA, login walls, or rate limits. No automated login on gated portals.
- **Submission routing**: auto-submit is possible only on friendly open ATS forms (Greenhouse/Lever/Ashby) with no CAPTCHA, passing QA, and only when `AUTO_SUBMIT_MODE` and the adapter allowlist permit it. Workday, Internshala, LinkedIn, Naukri, Unstop, Wellfound, or anything with login/2FA/CAPTCHA is staged in the approval queue for human submission. Adding a portal needs a `portal_policies` entry (allowed surfaces, robots.txt check, rate limits, login policy), fixtures, a canary check, and user sign-off.
- **Policy engine is executable truth**: routing, fact, dedup, and mode rules live in code (`worker/app/policy/`, created in Phase 1) and are tested; prompts, skills, and agents cannot override them. Unknown fact, gated portal, or duplicate -> the action is refused.
- **Zero duplicates**: unique Postgres fingerprints `canonical_url_hash` and `company_role_location_hash`, plus a logged fuzzy layer (normalized company + title + location + date window). Merges are logged, "not a duplicate" can be overridden in the dashboard, and duplicates are re-checked at submit time.
- **Dry run by default**: `DRY_RUN=true` must allow full pipeline testing without live submissions.
- Secrets live only in `.env`/secret manager; never committed, logged, or sent to the browser. Never ask the user to paste passwords or API keys into chat. PII (email, phone, tokens) is redacted from logs. Portal cookies/tokens are encrypted at rest (Fernet/AES-GCM, key from env).

## Safety defaults (v2) — keep these unless the user explicitly changes them
```
DRY_RUN=true
AUTO_SUBMIT_MODE=off          # off | probation | live
AUTO_SUBMIT_PROBATION_COUNT=10
VOICE_ENABLED=false
AUTOMATION_PAUSED=false
DAILY_LLM_COST_CAP_USD=2
```
- `off`: nothing is submitted automatically; friendly-ATS packages also wait for approval.
- `probation`: the first `AUTO_SUBMIT_PROBATION_COUNT` friendly-ATS applications still need approval.
- `live`: auto-submit only for allowlisted friendly adapters that pass the policy engine. Only the user switches modes; every change is written to `audit_log`.
- LLM router: alert at 80% of the daily cap, hard stop at 100% plus Telegram alert; `AUTOMATION_PAUSED=true` is the global kill switch. Cheap tier for scouting, JD parsing, dedup, ranking, mail classification; strong tier for tailoring, cover letters, Q&A drafts, truthfulness audit. Every call logs to `llm_usage`.

## Runtime architecture (target, not built yet)
- Seven agents: `1A scout_bulk`, `1B scout_careers`, `2 ranker`, `3 tailor`, `4 executor`, `5 tracker`, `6 watchdog`. They communicate only through durable Postgres task queues (never in-memory queues) and record every run in `agent_runs` (inputs, outputs, latency, errors, token cost).
- Events: `job.discovered` -> ranker -> `job.prioritized` -> tailor -> `application.package_ready` -> executor -> `application.submitted` / `application.awaiting_approval`. Executor order: `priority_score DESC, posted_at DESC`. Ranker target: under 15 s.
- Cadences: mail tracker every 2h (env 2-6h), silent applications become `ghosted_14d` after 14 days; watchdog every 15 min, auto-pauses adapters after consecutive failures, checks SLA, grounding rate, and cost caps. Feedback-loop analytics are recommendations only, shown at N >= 30 outcomes with confidence intervals, max +/-5 point suggestion, user-approved and rollback-able.
- Sources start small: public Greenhouse/Lever/Ashby feeds and a small careers seed list first (Phase 3). Gated portals are stage-only adapters added one at a time in Phase 7.
- Tables: the spec's 14 (`verified_facts`, `base_resumes`, `portals`, `job_listings`, `job_scores`, `application_packages`, `applications`, `email_events`, `portal_status_checks`, `agent_heartbeats`, `agent_runs`, `dead_letter_jobs`, `daily_metrics`, `llm_usage`) plus v2 additions `audit_log`, `portal_policies`, `scoring_weights` (versioned), `eval_cases`, and the durable task queue table(s).
- Operations: nightly `pg_dump` with 14-day retention plus a restore drill; external dead-man's-switch ping so a dead worker still alerts; adapter canaries and zero-yield alerts; failure screenshots. Gmail OAuth is read-only; if the token is revoked or expired the tracker stops and alerts with a re-auth path (Testing-mode refresh tokens can expire after about 7 days). Mail classification has confidence thresholds; low-confidence or urgent-keyword items go to Needs Review, never straight to noise.

## Dashboard and Voice Briefing (Phase 6 / optional Phase 8)
- Dashboard views: Overview & SLA, Priority Queue, 1-Click Approval Queue, Funnel & Mail Tracker, Resume & Fact Bank Manager, Agent Health & Watchdog, Voice drawer. Admin login uses a hashed password and session cookie; approvals, overrides, and mode changes go to `audit_log`.
- Voice Briefing is optional, feature-flagged `VOICE_ENABLED=false` by default, and must not block any other phase. Use **only** model `gemini-live-1` with API `v1beta`; never legacy `2.0`/`2.5`/`3.1`/`3.8` live models. Browser WebRTC (`InteractionWebRTCTransport`) with a backend-minted interaction-scoped ephemeral token via `client.interactions.authTokens.create(...)` on `@google/genai >= 3.11.0`: `apiVersion: "v1beta"`, `store: false`, `generation_config: { thinking_level: "low", speech_config: [{ voice: "Fola", language: "en-US" }] }`. `GEMINI_API_KEY` never reaches the browser. Handle `interaction.requires_reconnection`, support `mode: "immediate"` text barge-in, call `session.complete()` when the drawer closes. Tools: `get_pipeline_summary()`, `list_pending_approvals(limit)`, `get_urgent_emails()`, `get_agent_health()`, `stage_approval_decision(application_id, decision)` — the last only after explicit spoken confirmation and it only stages a decision, never submits.

## Verification (until Phase 1 adds real commands)
- Preflight: `powershell -ExecutionPolicy Bypass -File scripts/preflight.ps1` (must pass before Phase 1; exit 0 = gate open, exit 1 = failure).
- `/verify` runs whatever checks exist and reports gaps; `/phase` drives the next approved phase; `/security-review` runs the security reviewer; `/dryrun-e2e` runs the DRY_RUN simulation once it exists.
- When Phase 1 adds manifests and scripts, replace this section with the exact install, migration, test, lint, typecheck, and single-test commands. Required coverage over time: JD parser, scorer eval cases, two-layer dedup, fact/evidence/numbers/roadmap gate, ATS PDF one-page check, keyword policy, mail classifier including Needs Review routing, policy engine refusals, watchdog circuit breaker, backup restore, and an end-to-end `DRY_RUN=true` simulation.
