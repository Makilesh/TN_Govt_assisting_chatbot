# Nagar Kuraiteer — நகர குறைதீர்

A **conversational civic-grievance platform for Tamil Nadu**. A citizen describes a
problem in Tamil, English, or Tanglish; the assistant understands it, asks only the follow-ups
it needs, and files a correctly-routed official grievance with a tracking ID. Officers resolve
it under SLA, and the CM cell oversees the whole state of play — handled to a **government-records
standard** (immutable audit trail, sensitive-grievance protection, escalation, no hard deletes).

It is a **conversational front-door** that removes the form friction of the existing TN CM
Helpline / IIPGCMS portal — not a parallel portal.

---

## Run it (one command, no key needed)

```bash
cp .env.example .env        # Add a GEMINI_API_KEY to go live (automatically loaded at startup)
./run.sh                    # or: docker compose up --build
```

- **Citizen app** → http://localhost:8000/app/citizen.html
- **Officer / CM console** → http://localhost:8000/app/admin.html

Officer sign-in for the demo: any of `OFF-CMCELL`, `OFF-COLL`, `OFF-CMSR`, `OFF-SWM`,
`OFF-WARD42`, `OFF-AUDIT` — password `demo1234`. With `DEMO_MODE=0`, seeding instead
prints a random password per account, once.

## Live Demo

Hosted on Render:

- **Citizen app** → https://nagar-kuraiteer.onrender.com/app/citizen.html
- **Admin console** → https://nagar-kuraiteer.onrender.com/app/admin.html

With **no key**, the app runs in deterministic **mock mode** — the full flow works offline.
Add `GEMINI_API_KEY` to `.env` and the backend automatically switches to the live Gemini pool.

---

## 90-second demo script

1. Open the **Citizen app**, select **English** or **தமிழ்**, and verify your phone (demo OTP is shown on screen). If you switch UI language after requesting the OTP, the hint translates dynamically.
2. Type a messy Tanglish line: *"anna en area la street light 3 naala eriyala ratri romba dark"*.
   - The welcome suggestion chips vanish immediately on the first message.
   - The bot asks **only** for the location (one question) and infers **severity: high** (Urgent) from "dark".
3. Reply with a location: *"ragavendra garden, sathya nagar, kuniyamuthur"*.
   - **Kuniyamuthur** is matched from the ward directory, and the grievance is stamped with its **ULB and district**.
   - The **editable confirmation card** appears with **Urgent** correctly highlighted and a **consent checkbox** (DPDP Act 2023).
4. Try a line from another city — *"no water supply in Anna Nagar Madurai"* — and note the card resolves to the **Madurai** corporation, not Coimbatore.
5. File a **streetlight** complaint in **Gandhipuram (Ward 42)** twice at the *same landmark* to trigger **de-dup**:
   - The duplicate warning card appears: "Grievance Already Exists — support this or file separately".
   - File the same category at a *different landmark* and it goes through as its own grievance.
   - *(Complaints in the "Other" category, in unlisted wards, or older than `DEDUP_WINDOW_DAYS` skip duplicate detection.)*
6. Open the **Admin console** and **sign in as `OFF-CMCELL`**: see the stats, the **district rollup**, 1 **SLA breach**, 1 **sensitive 🔒**.
   - Sign out and sign in as `OFF-WARD42`: the sensitive grievance is gone, and so is everything outside that ward.
   - Sign in as `OFF-AUDIT`: everything is readable, every write is refused.
7. Click **Run SLA escalation** → the back-dated garbage grievance escalates *and is handed to the next-tier officer with a fresh clock*.
8. Open a grievance → read the **citizen's verbatim words**, the **hash-chained audit trail** (tamper-evident), and **Resolve** it.
9. Watch the **server log**: every one of those steps sends the citizen an SMS — in Tamil if they wrote in Tamil — with the number masked to its last four digits. The CM-Cell stats show **SMS awaiting delivery** and **audit chain breaks** so neither can quietly drift.
10. Run the whole unattended cycle yourself: `cd backend && python -m app.jobs` escalates breaches, delivers queued messages, sweeps stale sessions, verifies every audit chain and applies retention — the same work the hourly cron does.

---

## Architecture

```
Citizen app ─┐                         ┌─ Officer / CM console
             ▼                         ▼
        auth (OTP · signed tokens · roles from the DB, never from a header)
             │                         │
        FastAPI  ──  intake engine  ──  governance (audit · sensitivity · SLA/escalation)
             │            │                     │
             │      LLM gateway            repositories → SQLite
             │      (LiteLLM → Gemini pool,      │
             │       rpm/tpm/rpd rotation)   directory (district → ULB → ward)
             └──────────────────────────────────┘
                                                │
                     scheduled jobs ────────────┴──── notification outbox → SMS gateway
                     (escalation · retention · audit sweep · delivery)
```

- **Auth** (`app/auth.py`): OTP-verified citizens and password-authenticated officers get short-lived HMAC-signed tokens. The reporter's identity and the officer's role are read from the token and the DB — never from a request body or header. Tokens and passwords use only the standard library, so an SSO front-end drops in without touching the rest.
- **LLM gateway** (`app/llm_gateway.py`): LiteLLM to Gemini, with rate-aware rotation across the five-model pool — per-minute (rpm/tpm) **and** per-day (rpd) — cooldowns on 429, and a graceful form fallback when everything is throttled. See the pool + limits in `app/config.py`.
- **Intake engine** (`app/intake.py`): the "ask only when needed" state machine with a hard 3-question budget; anything still fuzzy drops into the editable card, never another question. Conversation state is persisted, so a restart or a second worker does not lose a half-finished complaint.
- **Governance** (`app/governance.py`): append-only hash-chained audit log, sensitivity routing (never to the official concerned), a validated status machine, SLA due dates on the TN working calendar, an escalation ladder that actually hands the file over, de-duplication, and retention.
- **Directory** (`app/directory.py`): all 38 districts and the 21 municipal corporations. A ULB with no ward list yet is still fully usable — its citizens file against a landmark and route to the department head.
- **Notifications** (`app/notify.py`): the filing slip promises SMS updates, so an outbox queues a message in the citizen's own language when a grievance is filed, changes status, escalates or is resolved. Delivery is an adapter — `console` for dev, `none` to disable, and a real gateway plugs in with `register_sender`. A gateway outage becomes a retry, not a lost promise.
- **Scheduled jobs** (`app/jobs.py`): escalation, delivery, session sweep, audit-chain verification and retention, run by cron rather than by an officer remembering to click. `python -m app.jobs`, or `POST /api/v1/system/jobs` with the `X-System-Token` header for platforms that can only make an HTTP call.

---

## Built for a state, not a single city

| Concern | How it is handled |
| --- | --- |
| **Jurisdiction** | Every grievance carries district + ULB + ward. Officers see only their district (CM Cell and audit are statewide); ward officers see only their ward. |
| **Identity** | Citizens prove a phone number by OTP; officers sign in. Both get expiring signed tokens. A citizen can only ever read or act on grievances filed from their own number. |
| **Personal data (DPDP Act 2023)** | The phone number is never stored in the clear: a keyed hash for matching, plus an encrypted copy readable only by the delivery job so status SMS can still be sent (`app/crypto.py`). Consent is explicit per filing. Retention erases both from long-closed grievances — the citizen stops being contactable — while the record itself remains permanent. |
| **Tracking IDs** | `TN-<ULB>-<year>-<7 chars>` from `secrets`, checked for uniqueness. Not sequential, not enumerable, and unambiguous when read aloud to a helpline operator. |
| **SLA that officers trust** | Clocks run on the TN working calendar (Sundays and gazetted holidays excluded) and land at the close of the working day in IST. High-severity reports get a shortened clock. |
| **Escalation with teeth** | A breach moves the file to the officer holding the next tier and starts a fresh clock — not just a counter increment. |
| **Scale** | Paginated queues, indexed queries, DB-backed sessions and OTPs so the app runs behind multiple workers. |
| **Keeping the promise** | "You will receive SMS updates" is now true: filing, status changes, escalation and resolution each send a message, written in the language the citizen used. |
| **Audit as a control** | The hash chain is swept across every grievance on a schedule and surfaced as a CM-Cell stat, rather than only being checked when a human happens to open a record — nobody opens the record an insider quietly edited. |
| **Unattended operation** | Escalation, delivery, the audit sweep and retention run on a schedule. The SLA ladder should not depend on the officer with overdue files choosing to click "escalate". |
| **Cost control** | Intake turns are capped per verified citizen; every turn is an LLM call billed to the state. |
| **Operations** | Every response carries an `X-Request-ID`; access logs are structured JSON and contain no personal data. Additive SQLite migrations run at startup so a deployed database is never dropped. |

### Onboarding another city

1. Add the ULB (and optionally its wards) to `app/directory.py`.
2. Set `CITY_CODE`, `CITY_NAME` and `DEFAULT_DISTRICT` for that deployment.
3. Seed its officers.

No business logic changes. A ULB with no ward list works from day one.

---

## What's Mocked / Configured

- **SMS delivery** — the outbox, retries, message text and language selection are all real; the last hop to a telecom gateway is the mocked piece (`NOTIFY_SENDER=console` logs it). Point `register_sender` at the state's provider and nothing else changes.
- **OTP** — the code is generated and hashed server-side with a 5-minute expiry, an attempt cap and a per-number send throttle; delivery is the one mocked piece, behind the interface a real gateway would use. In `DEMO_MODE` the code is echoed on screen; with `DEMO_MODE=0` it never leaves the server.
- **LLM** — deterministic mock when no `GEMINI_API_KEY`; live Gemini pool when set.
- **Directory** — 38 districts and 21 corporations in `app/directory.py`; Coimbatore, Chennai, Madurai and Trichy have ward/zone lists loaded.

## Security notes

- `SECRET_KEY` must be set in any real deployment. Unset, the app warns loudly and uses an ephemeral key — sessions then break on restart and across workers.
- `DEMO_MODE=0` for anything holding real citizen data: it stops the OTP being echoed and stops seeding well-known officer passwords.
- `CORS_ORIGINS` should name the actual frontend origins rather than `*`.
- `SYSTEM_TOKEN` enables the unattended maintenance endpoint; leave it empty and the route returns 404. It is deliberately not an officer login, so scheduled actions are never attributed to a person who did not take them.
- Rotating `SECRET_KEY` invalidates live sessions **and** makes stored citizen contact details undecryptable. Notifications for existing grievances then fail closed with "no contact on file" rather than crashing.

---

## Tests

```bash
python -m pip install -r backend/requirements.txt pytest httpx
python -m pytest backend/tests
```

CI runs the same suite on every push, plus one `python -m app.jobs` run to prove
the scheduled maintenance path stays healthy (`.github/workflows/ci.yml`).

Covers the conversation, the governance rules, and the authorisation boundaries:

- Location-to-filing transitions, complete-first-message filing, the hard 3-question cap.
- Severity inference and sensitivity flagging; sensitive grievances never routed to a ward officer.
- Duplicate exemptions ("Other" category, unlisted wards), the de-dup **time window**, and landmark-aware matching.
- Idempotent filing: a retried request returns the same grievance.
- Audit-chain integrity across status changes and PII purge.
- **Identity**: filing without a verified session is refused; a spoofed `reporter_phone` in the body is ignored; one citizen cannot track another's grievance.
- **Officer authorisation**: an `X-Role` header achieves nothing, sensitive records are masked from uncleared roles, and the auditor is read-only.
- Invalid status transitions are rejected.
- SLA skips Sundays and Pongal; escalation reassigns to the next tier with a live clock.
- Grievance IDs are collision-free across 500 draws.
- Intake sessions survive a process restart; the statewide directory resolves a Madurai complaint to Madurai.
- **Notifications**: filing/status/escalation each reach the citizen, in Tamil for a Tamil grievance; a gateway failure retries then abandons; a purged citizen is no longer contactable; contact details are encrypted at rest.
- Tampering with an audit row is caught by the sweep, not only when someone opens the record.
- The scheduled run performs every job; the maintenance endpoint is 404 without a configured token and 401 with the wrong one.
- Intake is rate-limited per citizen, and the conversation's language and free-text address are persisted on the grievance.
