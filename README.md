# Job Applying Automation

Autonomous job/internship application platform for Dinesh Athiyannan
(Robotics / Autonomy / Control → Embedded Firmware → Edge AI / CV). The platform
scouts roles, scores them against a strict domain-first rubric, tailors
evidence-backed application packages, routes submissions through an executable
safety policy engine, and tracks replies.

**Current status: Phase 1 — foundation + safety rails.** The monorepo, database
schema, policy engine, durable task queue, API health/status endpoints, minimal
dashboard, CI, and backup/restore drill exist and are tested. The seven runtime
agents, ATS adapters, LLM router, Telegram alerts, mail tracker, and full
dashboard are built in later phases.

## Repository layout

```
worker/                 Python 3.12 worker + FastAPI service
  app/policy/           Executable policy engine (routing, fact gate, dedup, budget, redaction)
  app/queue.py          Durable PostgreSQL task queue (SELECT ... FOR UPDATE SKIP LOCKED)
  app/config.py         pydantic-settings config with safe defaults
  app/main.py           FastAPI app (/health, /health/ready, /api/v1/status)
  app/worker.py         Foundation worker process (later hosts the 7 runtime agents)
  app/vercel_setup.py   Vercel API build hook: Alembic upgrade head under an advisory lock
  tests/                Unit tests + PostgreSQL integration tests
db/                     PostgreSQL 16 schema (SQLAlchemy 2 + Alembic); library, not a service
  job_db/models.py      14 spec tables + audit_log, portal_policies, scoring_weights,
                        eval_cases, task_queue
  migrations/           Alembic environment + 0001_initial_schema
dashboard/              Next.js App Router + TypeScript + Tailwind v4 (status page)
  app/api/status/       Route Handler bridge to the private FastAPI service
scripts/
  preflight.ps1         Environment gate
  db_backup.py          pg_dump backup + checksum + restore drill (stdlib only)
.github/workflows/ci.yml  Lint, types, migrations, tests, dashboard build, compose drill
docker-compose.yml      postgres, api, worker, dashboard
vercel.json             Vercel project: dashboard + api services, worker daemon
.env.example            Safe defaults + local dev placeholders
```

## Safety defaults

The defaults in `.env.example` and in code are the approved safe defaults:

```
DRY_RUN=true
AUTO_SUBMIT_MODE=off            # off | probation | live
AUTO_SUBMIT_PROBATION_COUNT=10
AUTO_SUBMIT_ADAPTER_ALLOWLIST=  # empty: no adapter may auto-submit
VOICE_ENABLED=false
AUTOMATION_PAUSED=false
DAILY_LLM_COST_CAP_USD=2
```

Only the user can change safety settings; every change must be audited
(`authorize_safety_change` in `worker/app/policy/routing.py`). Auto-submit is
possible only for allowlisted friendly ATS adapters (Greenhouse/Lever/Ashby)
with no CAPTCHA, a robots.txt check, a signed-off `portal_policies` row, a ready
package that passed QA, a score ≥ 70, and a mode that permits it. Gated portals
(Workday, Internshala, LinkedIn, Naukri, Unstop, Wellfound, anything with
login/2FA/CAPTCHA) are always staged for human submission.

## Local setup (Windows PowerShell, from the repo root)

Requirements: Docker Desktop, `uv 0.11.28`, Node 24 + npm, Git. In this
workspace the `python` alias is a Microsoft Store stub; use `uv run --project
worker python` or `worker\.venv\Scripts\python.exe` instead.

```powershell
# 1. Local env file (placeholders only; never commit .env)
Copy-Item .env.example .env

# 2. Install Python deps (creates worker/.venv and worker/uv.lock)
uv sync --project worker

# 3. Start the full stack (builds api/worker/dashboard images)
docker compose up -d --build --wait

# 4. Verify
docker compose ps
curl.exe -fsS http://localhost:8000/health/ready
curl.exe -fsS http://localhost:8000/api/v1/status
curl.exe -fsS http://localhost:3000/api/status
# Dashboard: http://localhost:3000
```

The API container runs `alembic -c /app/db/alembic.ini upgrade head` before
starting uvicorn. The worker is a foundation process that verifies config + DB
connectivity and idles until later phases add runtime agents.

## Vercel deployment (one project, multiple services)

`vercel.json` deploys the repo as **one Vercel project** with two services and
one daemon (the project Root Directory must be the repo root):

| Name | Kind | Root | Exposure | Notes |
| --- | --- | --- | --- | --- |
| `dashboard` | Next.js service | `dashboard/` | Public, catch-all `/(.*)` | Calls the API through its server-side `/api/status` Route Handler. |
| `api` | FastAPI service | `worker/` | Internal only | Entrypoint `app/main.py` (FastAPI `app`); the dashboard binding injects `API_URL` at runtime. |
| `worker` | Daemon | `.` (Dockerfile `worker/Dockerfile`) | Internal, no ingress | Runs `python -m app.worker` in `iad1`, 1 instance. |

- **`db/` is not a Vercel service.** It is the `job-db` Python package
  (SQLAlchemy models + Alembic migrations) consumed by `worker/`. Vercel does
  not host PostgreSQL, so create an external managed PostgreSQL database per
  Vercel environment and set `DATABASE_URL` in that environment (a pooled
  Neon/Supabase-style URL is recommended for serverless functions).
  `postgres://` and `postgresql://` URLs are normalized to the psycopg 3 driver.
- **Migrations:** the API service runs `python -m app.vercel_setup` as its
  Vercel build hook (`[tool.vercel.scripts] build` in `worker/pyproject.toml`).
  It applies `alembic upgrade head` under a PostgreSQL session advisory lock so
  overlapping builds/deploys serialize. For the advisory lock, a direct/unpooled
  connection is preferred: the hook checks `MIGRATION_DATABASE_URL`, then
  `DATABASE_URL_UNPOOLED` (Neon-style), then `DATABASE_URL`. Use a separate
  database for Preview and Production so preview builds cannot migrate production.
- **No database configured yet:** if the Vercel environment has no explicit
  hosted PostgreSQL URL (or only a `localhost`/`127.0.0.1` URL copied from local
  development, or the configured database cannot be reached during the build),
  the build hook logs a warning and skips migrations instead of failing the
  build. The deployment still goes live: `/health` and `/api/v1/status` work
  (so the dashboard status page loads with safe defaults), `/health/ready`
  returns 503, and the `worker` daemon stays up idle. Add a hosted PostgreSQL
  URL in Vercel (Settings → Environment Variables, or a Marketplace database
  integration) and create a **new deployment** to apply migrations and enable
  database-backed readiness.
- **Binding (who calls whom):** `dashboard` calls `api` using the caller-side
  binding `{ "type": "service", "service": "api", "format": "url", "env": "API_URL" }`.
  Vercel injects `API_URL` at runtime into the dashboard's server function. Do
  **not** set `API_URL` in the Vercel project environment. Docker Compose sets
  it to `http://api:8000`; host `next dev` falls back to `http://localhost:8000`.
- **Browser path:** `dashboard/app/status-panel.tsx` fetches same-origin
  `/api/status`; `dashboard/app/api/status/route.ts` server-side fetches
  `${API_URL}/api/v1/status`. The FastAPI service therefore stays private and
  needs no CORS configuration for the dashboard.
- **Environment:** the safe-default flags (`DRY_RUN=true`,
  `AUTO_SUBMIT_MODE=off`, etc.) already match the built-in defaults, so no
  variables are required just to get the deployment live. Set `DATABASE_URL`
  only when you have hosted PostgreSQL. Do not commit `.env`; add real secrets
  only when a later phase needs them.
- **Verification locally:** Vercel CLI commands such as `vercel build` require a
  Vercel login and a linked project, and `db_backup.py` needs a reachable
  database. From this workspace without Vercel auth or hosted Postgres, local
  checks cover the migration hook (run `python -m app.vercel_setup` with a
  PostgreSQL `DATABASE_URL`), FastAPI/dashboard tests, the Next.js bridge build,
  and the Compose stack. Full Vercel build/deploy must be verified after linking
  the project in Vercel.

## Verification commands

Run these from the repo root unless noted. They are the exact commands verified
for Phase 1 (see `.github/workflows/ci.yml` for the Linux equivalents).

```powershell
# Environment gate (must exit 0)
powershell -ExecutionPolicy Bypass -File scripts/preflight.ps1

# Database for integration tests (host port 5432 must be reachable)
docker compose up -d postgres

# Python lint / format / types
Push-Location worker
.\.venv\Scripts\python.exe -m ruff check app tests ../db/job_db ../db/migrations
.\.venv\Scripts\python.exe -m ruff format --check app tests ../db/job_db ../db/migrations
.\.venv\Scripts\python.exe -m mypy app

# Unit tests only (no database required)
.\.venv\Scripts\python.exe -m pytest -m "not integration"

# Full suite: unit + PostgreSQL integration + migration roundtrip + queue SKIP LOCKED
.\.venv\Scripts\python.exe -m pytest

# Single test
.\.venv\Scripts\python.exe -m pytest tests\test_policy_routing.py -k captcha

# Migrations (host-side; DATABASE_URL defaults to localhost:5432/jobapp)
Pop-Location
$env:DATABASE_URL = "postgresql+psycopg://jobapp:jobapp-local@localhost:5432/jobapp"
uv run --project worker alembic -c db/alembic.ini upgrade head
uv run --project worker alembic -c db/alembic.ini downgrade base
uv run --project worker alembic -c db/alembic.ini upgrade head
uv run --project worker alembic -c db/alembic.ini check

# Backup + restore drill (writes backups/job_platform_<UTC>.dump + .sha256)
worker\.venv\Scripts\python.exe scripts\db_backup.py all

# Dashboard
Push-Location dashboard
npm ci
npm run typecheck
npm run build
Pop-Location

# Full stack health
docker compose up -d --build --wait
docker compose ps
curl.exe -fsS http://localhost:3000/api/status

# Vercel migration hook (uses the same DATABASE_URL, psycopg URL normalization)
Push-Location worker
.\.venv\Scripts\python.exe -m app.vercel_setup
Pop-Location
```

Integration tests use `TEST_DATABASE_URL` (default
`postgresql+psycopg://jobapp:jobapp-local@localhost:5432/jobapp_test`) and
recreate that database automatically. They fail with a clear message if
PostgreSQL is not running.

## Policy engine (`worker/app/policy/`)

| Module | Responsibility |
| --- | --- |
| `types.py` | Pure frozen types: `SafetyConfig`, `PortalPolicySnapshot`, `SubmissionRequest`, `PolicyDecision`. Defaults are the safe defaults. |
| `routing.py` | Submission routing order: kill switch → CAPTCHA (pause adapter + alert + stage) → duplicate → package/QA → `DRY_RUN` simulation → live routing (gated/unknown stage only; friendly ATS requires all gates). Also `authorize_safety_change` (user-only). |
| `facts.py` | Fact gate: cited known verified fact with evidence + source, roadmap facts never shown as proven, every number must appear in cited evidence, entailment must pass. Keyword report splits matched / missing / cannot-claim and enforces a density cap. |
| `dedup.py` | Layer-1 canonical URL + company/role/location SHA-256 fingerprints; layer-2 fuzzy review (same company + location, ≥ 0.9 title similarity, 7-day window). |
| `budget.py` | IST-day (UTC+05:30) boundaries in UTC; LLM cost alert at 80%, hard stop at 100%, zero cap always stops. |
| `redaction.py` | Redacts emails, Indian phone numbers, API tokens, bearer/JWT strings, and sensitive mapping keys. Applied to logs via `RedactingLogFilter`. |
| `engine.py` | `PolicyEngine` facade combining all of the above. |

## Database

19 application tables + `alembic_version`:

- Spec tables (14): `verified_facts`, `base_resumes`, `portals`, `job_listings`,
  `job_scores`, `application_packages`, `applications`, `email_events`,
  `portal_status_checks`, `agent_heartbeats`, `agent_runs`, `dead_letter_jobs`,
  `daily_metrics`, `llm_usage`.
- Plan v2 additions (5): `audit_log`, `portal_policies`, `scoring_weights`
  (versioned, single active row, seeded with Plan v2 defaults 40/25/15/15/5),
  `eval_cases`, `task_queue`.

Safety invariants are enforced by database CHECK constraints and partial unique
indexes as well as the policy engine — e.g. `captcha_allowed = false` always,
gated portals can never auto-submit, active scoring weights require
`eval_cases_passed` and `approved_by`, `dry_run_submitted` applications require
a `DRY-RUN-…` receipt, and active `task_queue` dedupe keys are unique.

## Backup and restore drill

```powershell
worker\.venv\Scripts\python.exe scripts\db_backup.py backup            # dump + sha256 + prune > 14 days
worker\.venv\Scripts\python.exe scripts\db_backup.py restore-drill     # restore latest dump into scratch DB and compare
worker\.venv\Scripts\python.exe scripts\db_backup.py all               # backup then drill the new dump
```

The drill verifies the SHA-256 checksum, restores the custom-format dump into
`jobapp_restore_drill`, compares the table list, every table's row count, and
the Alembic revision with the source database, prints the result, and drops the
scratch database. `backups/` is gitignored.

## Environment notes

- The workspace path contains a space (`D:\automation tools\Job_applying_auto`)
  — always quote paths.
- `.env` is gitignored; `.env.example` holds only local placeholders. Real API
  keys (Gemini, Telegram, Gmail OAuth, dashboard admin) are added in the phase
  that needs them and never committed.
- Docker Desktop on Windows can stall npm registry connections over IPv6; the
  dashboard `Dockerfile` sets `NODE_OPTIONS=--dns-result-order=ipv4first`.
- `scripts/preflight.ps1` remains the environment gate and is expected to exit 0
  with the single workspace-space warning.
