# Working Guide — Nagar Kuraiteer

This file explains how to work on this repository, what each component does, how to run and test locally, and notes about what has been added.

**Quick Overview**

- Purpose: A conversational civic-grievance platform for Tamil Nadu cities (citizen intake → governance → officer workflows).
- Stack: FastAPI backend (Python), static frontend pages, SQLite for local dev, optional LLM integration (Gemini) or deterministic mock mode.

**One-line Quick Start**

```bash
# create .env or edit with real key; the repo contains a .env for convenience
cp .env.example .env   # or edit .env directly
./run.sh                # or: docker compose up --build
```

- Citizen app: http://localhost:8000/app/citizen.html
- Admin console: http://localhost:8000/app/admin.html

**What to edit / run during development**

1. Backend code: `backend/app/*.py` — main app logic lives here:
   - `main.py`: FastAPI entrypoint, route authorisation, and static file serving.
   - `auth.py`: OTP-verified citizen tokens, officer passwords/sign-in, phone hashing.
   - `intake.py`: Intake state machine ("ask only when needed"), persisted per session.
   - `governance.py`: Audit-chain, sensitivity, status machine, SLA/escalation, de-dup, retention.
   - `directory.py`: District → ULB → ward directory for Tamil Nadu. No dependencies; safe to import anywhere.
   - `notify.py`: Citizen SMS outbox — message templates in Tamil and English, retry policy, pluggable gateway adapter.
   - `crypto.py`: Fernet encryption for the one field that must be readable again (the citizen's number, so status SMS can be sent).
   - `jobs.py`: The scheduled run — escalation, delivery, session sweep, audit verification, retention. `python -m app.jobs`.
   - `llm_gateway.py`: Abstraction to call a local mock LLM or the Gemini pool.
   - `mock_llm.py`: Deterministic mock LLM used when no live key is present.
   - `config.py`: Runtime settings, categories/departments/SLAs, and model pool limits.
   - `db.py`, `schemas.py`, `seed.py`: DB models, Pydantic schemas, and seed helpers.

2. Frontend: `frontend/citizen.html`, `frontend/admin.html` — single-file static pages that talk to the backend API. Both hold a bearer token (the citizen app in memory, the console in `sessionStorage`) and send it as `Authorization: Bearer …`. Ward and category lists are fetched from `GET /api/v1/directory` rather than hardcoded.

3. Tests: `backend/tests/test_core.py` — run with:

```bash
python -m pip install -r backend/requirements.txt pytest httpx
python -m pytest backend/tests -q
```

The test module sets `LLM_MODE=mock`, its own `DB_URL`, and a fixed `SECRET_KEY`, so no network and no ambient environment are needed.

**Environment variables and config**

- `.env` (read at runtime — see `.env.example` for the annotated full list):
  - `GEMINI_API_KEY` — when empty, the system runs in deterministic mock mode.
  - `LLM_MODE` — `auto | mock | live` (the app chooses behavior; tests may set `LLM_MODE=mock`).
  - `SECRET_KEY` — **set this before any real deployment.** Signs citizen/officer session tokens and keys the reporter-phone hash. Unset, the app warns and generates an ephemeral key, so sessions break on restart and across workers.
  - `DEMO_MODE` — `1` echoes the OTP in the API response and seeds officers with the password `demo1234`. Set to `0` for anything holding real citizen data.
  - `CORS_ORIGINS` — comma-separated allowed browser origins; `*` is demo-only.
  - `DB_URL` — default: `sqlite:///./nagar_kuraiteer.db` for local dev.
  - `QUESTION_BUDGET` — number of follow-up questions the intake engine may ask (default 3).
  - `DEDUP_WINDOW_DAYS` — how long an open grievance shadows new ones in the same ward+category.
  - `SLA_WORKING_DAYS_ONLY`, `SLA_EXTRA_HOLIDAYS` — the TN working calendar the SLA clock runs on.
  - `PII_RETENTION_DAYS` — days after closure before the reporter identifier is erased.
  - `NOTIFY_ENABLED`, `NOTIFY_SENDER`, `NOTIFY_MAX_ATTEMPTS` — citizen SMS. `console` logs, `none` disables, or the name a real gateway registers with `notify.register_sender()`.
  - `SYSTEM_TOKEN` — shared secret for `POST /api/v1/system/jobs`. Empty means the route returns 404.
  - `INTAKE_MAX_MESSAGES_PER_HOUR` — per-citizen ceiling on intake turns (each one is an LLM call).
  - `CITY_NAME`, `CITY_CODE`, `DEFAULT_DISTRICT` — this deployment's home ULB; `CITY_CODE` must be a code from `app/directory.py`.

Note: `.env` is in `.gitignore` to avoid leaking keys. Keep real keys out of commits — and never commit a `SECRET_KEY`.

**Mock vs Live behavior**

- Mock: With no `GEMINI_API_KEY` or `LLM_MODE=mock`, the app uses `mock_llm.py`, and SMS is written to the log instead of a gateway (`NOTIFY_SENDER=console`). This is deterministic and ideal for development and demos.
- Live: Provide `GEMINI_API_KEY` and set `LLM_MODE=live` (or `auto` with a valid key). The gateway rotates across the model pool with rate-limit handling.

**What has been added in this repo**

- Project scaffold and run scripts: `run.sh`, `Dockerfile`, `docker-compose.yml`.
- Backend implementation: `backend/app/*.py` (intake, governance, llm gateway, mock logic, DB helpers).
- Frontend static demo pages: `frontend/citizen.html`, `frontend/admin.html`.
- Tests: `backend/tests/test_core.py` covering intake, governance, authorisation, notifications and scheduled maintenance; CI runs them on every push (`.github/workflows/ci.yml`).
- Configuration: `app/config.py` holds runtime settings and department/SLA data; `app/directory.py` holds the statewide district/ULB/ward directory.
- `BUILD_PHASES.md` and `README.md` with architecture and demo script.

**Development workflow (recommended)**

- Create a feature branch: `git checkout -b feat/describe-change`.
- Run locally in mock mode while developing UI or backend logic:

```bash
# ensure env is set to mock
cp .env.example .env    # or edit .env; leave GEMINI_API_KEY empty
./run.sh
# or run backend only
cd backend
python -m uvicorn app.main:app --reload --port 8000
```

- Run tests for changes:

```bash
cd backend
LLM_MODE=mock python -m pytest -q
```

- Commit small changes with clear messages and open a PR against `main`.

**Adding or onboarding a new city**

- Add the ULB (and optionally its ward list) to `ULBS` / `_WARDS` in `backend/app/directory.py`. A ULB with no wards mapped is still fully usable: citizens file against a landmark and the grievance routes to the department head instead of a ward officer.
- Set `CITY_CODE`, `CITY_NAME` and `DEFAULT_DISTRICT` for that deployment, then seed its officers.
- Departments and SLA days are statewide and live in `CATEGORIES` in `backend/app/config.py`.
- No code changes and no compilation; restart the server to pick up the new config.

**Database**

- Default: local SQLite controlled by `DB_URL`.
- `init_db()` runs an additive migration on startup for SQLite: new nullable columns are `ALTER`ed into existing tables rather than requiring the database to be dropped. On a server RDBMS, manage schema changes with a real migration tool instead — `_add_missing_columns` deliberately no-ops there.
- Conversation state and OTP challenges are stored in the database (`intake_sessions`, `otp_challenges`), so the app is safe to run behind multiple uvicorn workers.
- For prod or multi-node setups, swap `DB_URL` to a server DB and make sure every worker shares the same `SECRET_KEY`.

**Wiring a real SMS gateway**

`notify.py` ships a `console` adapter that logs the message. To send for real,
register the provider once at startup and point `NOTIFY_SENDER` at it:

```python
from app import notify

def send_via_provider(phone: str, body: str) -> None:
    ...  # raise on failure; the outbox retries up to NOTIFY_MAX_ATTEMPTS

notify.register_sender("tnsms", send_via_provider)   # then NOTIFY_SENDER=tnsms
```

Nothing else changes: the outbox, retries, language selection and the retention
rule that stops contacting purged citizens all stay as they are.

**Scheduled maintenance**

Escalation, delivery, the audit sweep and retention must run without a human:

```bash
cd backend && python -m app.jobs          # shared-database deployments
# or, when each service has its own disk (SQLite on Render):
curl -X POST -H "X-System-Token: $SYSTEM_TOKEN" https://<host>/api/v1/system/jobs
```

The CLI exits non-zero if any audit chain fails to verify, so a cron failure
alert doubles as a tamper alarm.

**Logging and troubleshooting**

- Every response carries an `X-Request-ID` (echoed from the request if supplied), and each request is logged as a single JSON line with method, path, status and duration. No personal data is written to logs.
- `401` on the console means the officer token expired — sign in again. `403` means the role is right but the record is outside its jurisdiction or clearance.
- Check backend logs (console) for errors and model gateway throttling logic.
- If the LLM returns errors or 429s, the gateway has cooldowns and fallbacks — check `llm_gateway.py`.
- For audit-chain issues, inspect the append-only records in the DB via `db.py` helpers.

**Testing notes**

- Tests exercise the intake state machine, sensitivity routing, de-dup, and audit integrity.
- Use `LLM_MODE=mock` during tests to avoid network calls.

**Code style and conventions**

- Keep changes focused and small; prefer explicit behavior over magic.
- Python: follow standard idioms; use type hints and Pydantic schemas already in `schemas.py`.

**Commit & PR checklist**

- Tests pass locally (`pytest`).
- `.env` not included in commits.
- Document any public API changes in `README.md` or this `WORKING.md`.

**Next steps you might want me to do**

- Expand `README.md` with an onboarding checklist and city-import script.
- Add a `CONTRIBUTING.md` with branch/PR templates and CI guidance.
- Wire a basic GitHub Actions workflow to run `pytest` on PRs.

---

If you'd like, I can also add a `CONTRIBUTING.md` or update the existing `README.md` directly. Which would you prefer?