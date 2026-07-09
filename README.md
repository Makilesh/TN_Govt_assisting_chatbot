# Nagar Kuraiteer — நகர குறைதீர்

A **conversational civic-grievance platform for Tamil Nadu cities**. A citizen describes a
problem in Tamil, English, or Tanglish; the assistant understands it, asks only the follow-ups
it needs, and files a correctly-routed official grievance with a tracking ID. Officers resolve
it under SLA, and the CM cell oversees the whole state of play — handled to a **government-records
standard** (immutable audit trail, sensitive-grievance protection, escalation, no hard deletes).

It is a **conversational front-door** that removes the form friction of the existing TN CM
Helpline / IIPGCMS portal — not a parallel portal.

## Run it (one command, no key needed)

```bash
cp .env.example .env        # optional: paste a GEMINI_API_KEY to go live
./run.sh                    # or:  docker compose up --build
```

- Citizen app → http://localhost:8000/app/citizen.html
- Officer / CM console → http://localhost:8000/app/admin.html

With **no key**, the app runs in deterministic **mock mode** — the full flow works offline.
Add `GEMINI_API_KEY` and it automatically switches to the live Gemini pool.

## 90-second demo script

1. Open the **Citizen app**, tap **தமிழ்**, verify phone (demo OTP shown on screen).
2. Type a messy Tanglish line: *"anna en area la street light 3 naala eriyala ratri romba dark"*.
   → It asks **only** for the ward (one question), infers **severity: high** from "dark".
3. Pick a ward → the **editable confirmation card** appears → **File**. You get a tracking ID slip.
4. File a **streetlight** in **Gandhipuram (Ward 42)** → **de-dup** fires: "already registered — add my support?"
5. Open the **Admin console** (as *CM Cell*): see stats — 1 **SLA breach**, 1 **sensitive 🔒**.
   Switch role to **Ward Officer**: the sensitive grievance disappears (masked).
6. Click **Run SLA escalation** → the back-dated garbage grievance auto-escalates up the ladder.
7. Open a grievance → read the **citizen's verbatim words**, the **hash-chained audit trail**
   (tamper-evident), and **Resolve** it.

## Architecture

```
Citizen app ─┐                         ┌─ Officer / CM console
             ▼                         ▼
        FastAPI  ──  intake engine  ──  governance (audit · sensitivity · SLA/escalation)
             │            │                     │
             │      LLM gateway            repositories → SQLite
             │      (LiteLLM → Gemini pool,
             │       rpm/tpm/rpd rotation)
             └──────────────────────────────────┘
```

- **LLM gateway** (`app/llm_gateway.py`): LiteLLM to Gemini, with rate-aware rotation across the
  five-model pool — per-minute (rpm/tpm) **and** per-day (rpd) — cooldowns on 429, and a graceful
  form fallback when everything is throttled. See the pool + limits in `app/config.py`.
- **Intake engine** (`app/intake.py`): the "ask only when needed" state machine with a hard
  3-question budget; anything still fuzzy drops into the editable card, never another question.
- **Governance** (`app/governance.py`): append-only hash-chained audit log, sensitivity routing
  (never to the official concerned), SLA due dates + escalation ladder, de-duplication.

## What's mocked (flip to real via env)

- **OTP / SMS** — mock code `123456`, behind the same interface a real gateway would use.
- **LLM** — deterministic mock when no `GEMINI_API_KEY`; live Gemini pool when set.
- **City data** — Coimbatore wards/departments/SLA in `app/config.py`; change data, not code, to onboard a city.

## Tests

```bash
cd backend && LLM_MODE=mock python -m pytest -q
```

Covers: asks-location-then-files, no-questions-when-complete, the hard 3-question cap, severity
inference, sensitivity flagging, de-dup, audit-chain integrity, and sensitive-never-to-ward-officer.
