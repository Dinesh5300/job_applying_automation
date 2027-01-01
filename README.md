# Job Applying Automation

Autonomous job/internship application platform for Dinesh Athiyannan
(Robotics / Autonomy / Control → Embedded Firmware → Edge AI / CV). The platform
scouts roles, scores them against a strict domain-first rubric, tailors
evidence-backed application packages, routes submissions through an executable
safety policy engine, and tracks replies.

**Current status: Phase 2 — Fact Bank + Package Generator.** Phase 1 delivered
the monorepo, database schema, executable policy engine, durable task queue,
API health/status endpoints, minimal dashboard, CI, and backup/restore drill.
Phase 2 adds the human-verified Fact Bank, base-resume registry, LLM router
(cheap/strong tiers, IST-day cost cap, `llm_usage` logging), evidence-grounded
package generator (fact gate, numeric check, independent second-pass
entailment audit, one auto-revision then dead-letter), keyword policy,
readability + contact grounding, ATS one-page PDF renderer/checker, and
`/api/v1` endpoints. The candidate seed bundle is imported into the local DB
(56 facts `F001`–`F056`, all human-verified after starting `unverified`; 7
roadmap facts kept separate) and all 10 base-resume variants are rendered as
ATS-checked one-page PDFs stored through local / S3-compatible object storage.
Phase 3+ (scouts, ranker, Telegram, executor, mail tracker, watchdog, full
dashboard, voice briefing) is not built yet.

## Repository layout

```
worker/                 Python 3.12 worker + FastAPI service
  app/policy/           Executable policy engine (routing, fact gate, dedup, budget, redaction,
                        readability, contact grounding)
  app/queue.py          Durable PostgreSQL task queue (SELECT ... FOR UPDATE SKIP LOCKED)
  app/llm/              LLM router: tiers, pricing, Gemini REST provider, llm_usage logging, cap
  app/services/         Fact Bank, base resumes, storage (local/S3), reference resume PDFs,
                        seed import, package generator, validation, ATS PDF, audit
  app/api/              Phase 2 FastAPI router (/api/v1) + fail-closed DB session dependency
  app/config.py         pydantic-settings config with safe defaults
  app/main.py           FastAPI app (/health, /health/ready, /api/v1/status, /api/v1/*)
  app/seed_import.py    CLI: import seed facts (unverified -> verified) + register base resumes
  app/worker.py         Foundation worker process (later hosts the 7 runtime agents)
  app/vercel_setup.py   Vercel API build hook: Alembic upgrade head under an advisory lock
  tests/                Unit tests + PostgreSQL integration tests (fake LLM provider; no network)
db/                     PostgreSQL 16 schema (SQLAlchemy 2 + Alembic); library, not a service
  job_db/models.py      14 spec tables + audit_log, portal_policies, scoring_weights,
                        eval_cases, task_queue
  migrations/           Alembic environment + 0001_initial_schema, 0002_phase2_seed_metadata
dashboard/              Next.js App Router + TypeScript + Tailwind v4 (status page)
  app/api/status/       Route Handler bridge to the private FastAPI service
scripts/
  preflight.ps1         Environment gate
  db_backup.py          pg_dump backup + checksum + restore drill (stdlib only)
data/                   gitignored runtime data: seed/ (candidate PII bundle), base_resumes/,
                        packages/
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

# 5. Import the candidate Fact Bank bundle + 10 base-resume PDFs
#    (data/seed is gitignored because it contains candidate PII; see Phase 2 below)
Push-Location worker
.\.venv\Scripts\python.exe -m app.seed_import --seed-dir ..\data\seed
Pop-Location
```

The API container runs `alembic -c /app/db/alembic.ini upgrade head` before
starting uvicorn. The worker is a foundation process that verifies config + DB
connectivity and idles until later phases add runtime agents. Base-resume PDFs
written to host `data/base_resumes/` are bind-mounted into the api/worker
containers at `/app/data/base_resumes` so local downloads work end to end.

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

## Fact Bank and Package Generator (Phase 2)

### Fact Bank (`worker/app/services/fact_bank.py`)

- `verified_facts` rows store a stable seed `code` (`F001`…), kind
  (`proven_skill`, `roadmap_skill`, `project`, `experience`, `education`,
  `certification`), name, statement, `evidence_quote`, `source_ref`, optional
  validity window, and status (`unverified`, `verified`, `rejected`).
- Only a human (`ActorType.USER`) may mark a fact `verified` or `rejected`;
  systems/agents are refused (`FactPermissionError`). Every create/verify/reject
  writes an `audit_log` row.
- Usable material = `status=verified`, `kind!=roadmap_skill`, non-empty
  evidence quote + source ref, and inside the validity window. Unverified,
  rejected, roadmap, expired, and future facts never reach the prompt. The
  evidence map still includes in-window unverified/roadmap rows so the fact gate
  reports exact refusal reasons. `valid_from`/`valid_until` describe the
  historical period for `experience`, `project`, `education`, and
  `certification` (a completed role stays true after its end date), while a
  future `valid_from` always excludes and skill facts keep expiry semantics.
- Base resume registry (`worker/app/services/base_resumes.py`) stores metadata +
  SHA-256 checksum/version; only one base resume is active at a time. Rows also
  carry `domain_tier`, `job_type`, `target_roles`, `fact_codes`,
  `roadmap_fact_codes`, and object-storage location (`storage_backend`,
  `storage_key`).

### Seed import, 10 base resumes, and object storage

Seed files live in gitignored `data/seed/` (candidate profile, job preferences,
`F001`–`F056` facts, 10-variant manifest, and `resumes/*.md`). They are not
committed; copy the bundle into `data/seed/` on a new machine before importing.
`worker/app/services/seed_import.py` + `python -m app.seed_import`:

- validates resolved profile/preferences (no `CONFIRM_BEFORE_ENABLE` or resume
  placeholders remain), partial dates (`YYYY`, `YYYY-MM`, `YYYY-MM-DD`), and
  manifest mapping (proven codes can never point at roadmap facts and vice
  versa);
- imports all 56 facts as `unverified`, then marks the seed-approved rows
  verified as `ActorType.USER` (audited); roadmap facts (`F021`–`F027`) stay
  `kind=roadmap_skill` and are excluded from usable facts;
- render each markdown variant with `reference_resumes.py` into an ATS-safe
  one-page PDF (ReportLab embedded Bitstream Vera, single column, auto-fit,
  byte-deterministic), verifies it with `inspect_resume_pdf`, and registers it
  with its manifest fact/roadmap mapping. Variant
  `01_robotics_autonomy_ros2_roadmap` is the single active default;
- is idempotent: re-running skips existing fact codes / resume versions.

Resolved bundle decisions: location `Komarapalayam, Salem, Tamil Nadu, India`
with Bengaluru-preferred relocation wording; `+91 8825828926` included on the
PDFs (`CANDIDATE_PHONE` in `.env`); `earliest_start_date` = immediate
internships / June 2027 full-time; stipend floor ₹10,000/month; CTC floor 6.0
LPA; unpaid internships rejected except top research labs; `F010` Python =
intermediate (simulation, CV & CLI); `F038` = fork/customization of
Breakthrough/DVR-Scan with upstream attribution; no excluded companies.

Object storage (`worker/app/services/storage.py`) supports:

- `OBJECT_STORAGE_BACKEND=local` (default): files under `LOCAL_STORAGE_DIR`
  (host default: repo `data/`; Compose: `/app/data`; Vercel without S3: temp).
- `OBJECT_STORAGE_BACKEND=s3`: any S3-compatible bucket, including **Supabase
  Storage**. Create a bucket, generate S3 access keys, and set in `.env`/Vercel
  env (never commit): `S3_BUCKET`, `S3_ENDPOINT_URL=https://<project-ref>.storage.supabase.co/storage/v1/s3`,
  `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, optional
  `S3_PREFIX=job_applying_auto`, `S3_FORCE_PATH_STYLE=true`. Keep the bucket
  private and serve files through the API. After switching backends, run
  `python -m app.seed_import --seed-dir data/seed --resync-storage` to re-render
  and upload the 10 PDFs, update `base_resumes`, and audit `base_resume.resynced`.
  `/api/v1/status` exposes only `storage: {backend, configured, bucket}`.

The imported local state contains 56 verified facts (49 usable), 10 base
resume rows (1 active), all 10 PDFs one page with extractable text, embedded
fonts, and clean headings, and audit rows `56 fact.created` + `56 fact.verified`
+ `10 base_resume.registered` (all user-attributed).

### LLM router (`worker/app/llm/`)

- Tiered requests: `cheap` (`LLM_CHEAP_MODEL`, default `gemini-2.5-flash-lite`)
  and `strong` (`LLM_STRONG_MODEL`, default `gemini-2.5-pro`).
- `GeminiProvider` calls the REST `generateContent` endpoint with the API key in
  the `x-goog-api-key` header (never in the URL, logs, or responses). Unknown
  models fail closed because they have no pricing entry.
- Before every call the router sums `llm_usage.cost_usd` for the current IST day
  and applies `PolicyEngine.evaluate_llm_budget`: alert at 80% (notifier hook +
  warning log, once per IST day) and hard stop at 100% or a zero cap.
- Every successful call inserts an `llm_usage` row (tier, model, purpose,
  tokens, computed USD cost, latency, request id, UTC timestamp).
- `GEMINI_API_KEY` is backend-only. When it is unset (and no provider is
  injected in tests), package generation fails closed with HTTP 503; status
  endpoints expose only `configured` + model names.

### Package generator (`worker/app/services/package_generator.py`)

Flow for one `job_listing_id` (refuses `AUTOMATION_PAUSED=true` with an audit
row; requires configured LLM + budget + at least one usable fact):

1. Strong-tier draft request with verified facts, required keywords, and the
   job description inside `<untrusted_job_description>` (breakout tags
   neutralized; truncated to 8000 chars; treated strictly as data).
2. Validation: every bullet and the cover letter must cite known, verified,
   non-roadmap facts with evidence; every number must appear in the cited
   evidence; a separate strong-tier entailment audit call must mark each claim
   entailed (fail closed on missing/invalid verdicts); keywords are split into
   `matched` / `missing` / `cannot_claim` (claiming an unbacked keyword or
   keyword stuffing fails); bullets pass readability (Flesch ≥ 20, ≤ 40 words
   each); cover letter names the posting's company and exact role title and
   contains no invented email/phone/URL.
3. ATS PDF render (ReportLab, embedded Bitstream Vera TTF, single column) is
   inspected with `pypdf`: exact 1 page, extractable text, embedded used fonts,
   single-column x-positions, clean headings, every bullet present.
4. On failure: exactly one targeted auto-revision with the issue list, then
   re-validate. Still failing → package `dead_letter`, open `DeadLetterJob`
   (`agent_name='tailor'`), audit rows, no PDF kept.
5. Success → package `ready` with `resume_pdf_path` + `resume_sha256`,
   `cover_letter`, `bullet_citations`, `keyword_report`, `qa_report`, and
   job listing `status='package_ready'`.
   LLM errors/budget stops persist `qa_failed` + audit and surface HTTP 502/429.
- Nothing in Phase 2 submits an application; packages are just prepared.

### API endpoints (`worker/app/api/phase2.py`)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/facts` | List facts, usable fact ids, counts (`status`, `kind`, `code` filters). |
| POST | `/api/v1/facts` | Create an unverified fact with evidence + source (optional stable `code`). |
| POST | `/api/v1/facts/{id}/verify` | Human verification (audited). |
| POST | `/api/v1/facts/{id}/reject` | Human rejection (audited). |
| GET/POST | `/api/v1/base-resumes` | List/register base resume metadata, mapping, SHA-256. |
| GET | `/api/v1/base-resumes/{id}/download` | Download a storage-managed base resume PDF (503 if S3 unconfigured). |
| POST | `/api/v1/packages/generate` | Generate + validate a package for a job listing. |
| GET | `/api/v1/packages` | List packages (`job_listing_id`, `status` filters). |
| GET | `/api/v1/packages/{id}` | Package detail with QA/citation reports. |
| GET | `/api/v1/packages/{id}/resume` | Download the ready PDF (path-confined to storage dir). |
| GET | `/api/v1/llm/status` | Configured models, today's IST-day spend, budget level. |

Error contract: 503 LLM not configured or DB unavailable, 429 budget hard
stop, 423 automation paused, 404 missing job/fact/package, 409 no usable facts,
400 validation errors, 502 LLM provider failure (with `qa_failed` persisted).

**Known Phase 2 limits:** endpoints are internal/unauthenticated until the
Phase 6 admin login lands; real Gemini calls need `GEMINI_API_KEY` in `.env`
(local tests use a deterministic fake provider); tailored package PDFs are
stored on the API/worker filesystem (`data/packages/` locally, a shared Docker
`packagedata` volume in Compose, temp dir on Vercel); base-resume PDFs are
stored locally under `data/base_resumes/` (verified locally) — the
S3-compatible/Supabase adapter is covered by unit tests with a fake client but
has not been exercised against a live Supabase bucket because no storage
credentials exist yet (set them in `.env` and run `--resync-storage`); pricing
table values must be kept current for accurate cap accounting.

## Verification commands

Run these from the repo root unless noted. They are the exact commands verified
for Phases 1–2 (see `.github/workflows/ci.yml` for the Linux equivalents).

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

# Unit tests only (no database, no network; fake LLM provider)
.\.venv\Scripts\python.exe -m pytest -m "not integration"

# Full suite: unit + PostgreSQL integration (Fact Bank, seed import, reference
# resume PDFs, storage, LLM router, package generator, Phase 2 API, migration
# roundtrip, queue SKIP LOCKED)
.\.venv\Scripts\python.exe -m pytest

# Seed import (idempotent; start unverified -> user verify; register 10 PDFs)
# Requires data\seed\ on disk. Add --resync-storage after configuring S3/Supabase.
.\.venv\Scripts\python.exe -m app.seed_import --seed-dir ..\data\seed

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
| `facts.py` | Fact gate: cited known verified fact with evidence + source, roadmap facts never shown as proven, every number must appear in cited evidence, entailment must pass. Keyword report splits matched / missing / cannot-claim and enforces a density cap. Readability (Flesch floor + bullet word cap) and contact grounding (emails/phones/URLs must be allowed) live here too. |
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
Migration `0002_phase2_seed_metadata` adds the unique `verified_facts.code`
seed key plus base-resume mapping/storage columns and their CHECK constraints.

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
