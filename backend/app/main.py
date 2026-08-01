"""FastAPI application: wires the routes and serves the two frontends.

Authorisation model, in one place:
  * citizen endpoints require a token issued by OTP verification, and a citizen
    can only ever see or act on grievances filed from their own number;
  * officer endpoints require a sign-in, and the role/district come from the
    officer's DB record — never from a request header;
  * sensitive grievances are visible only to the cleared tiers, and every such
    view is itself written into the tamper-evident audit trail.
"""
from __future__ import annotations
import datetime as dt
import json
import logging
import os
import secrets
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, HTTPException, Depends, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse
from sqlalchemy import select, func
from sqlalchemy.orm import Session as OrmSession

from .db import (SessionLocal, Grievance, AuditEvent, Officer, Feedback,
                 OtpChallenge, init_db, now, ist_iso)
from . import auth, config, directory, jobs, notify
from . import governance as gov
from . import intake as intake_engine
from .llm_gateway import POOL
from .schemas import (IntakeMessageIn, ConfirmIn, OtpIn, OtpVerifyIn,
                      OfficerLoginIn, FeedbackIn, AdminUpdateIn)

log = logging.getLogger("nagar_kuraiteer")


def _setup_logging() -> None:
    """Give this app's logger its own handler.

    uvicorn configures only its own loggers and leaves the root logger without
    one, so anything we emit below WARNING is silently discarded — which meant
    the request trace and the record of every SMS sent to a citizen existed in
    the code and nowhere in the output.
    """
    app_log = logging.getLogger("nagar_kuraiteer")
    if not app_log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        app_log.addHandler(handler)
    app_log.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    app_log.propagate = False


_setup_logging()

app = FastAPI(title="Nagar Kuraiteer — Civic Grievance Platform")
# A wildcard origin on a government API means any page on the internet can drive
# it with a citizen's browser. Locked to an allowlist; "*" stays only for demos.
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials="*" not in config.CORS_ORIGINS,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


def db_dep():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.on_event("startup")
def _startup():
    init_db()


# ---------------- request tracing (no PII in logs) ----------------
@app.middleware("http")
async def request_context(request: Request, call_next):
    rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    log.info(json.dumps({
        "rid": rid, "method": request.method, "path": request.url.path,
        "status": response.status_code,
        "ms": round((time.perf_counter() - started) * 1000, 1),
    }))
    return response


# ---------------- abuse control ----------------
# Per-IP sliding window on the unauthenticated endpoints. An OTP endpoint with
# no throttle is an SMS-billing hole and a way to flood a citizen's handset.
_HITS: dict[str, deque[float]] = defaultdict(deque)


def rate_limit(request: Request, bucket: str, limit: int, window_s: int) -> None:
    rate_limit_key(f"{bucket}:{request.client.host if request.client else 'unknown'}",
                   limit, window_s)


def rate_limit_key(key: str, limit: int, window_s: int) -> None:
    cutoff = time.time() - window_s
    if len(_HITS) > 10_000:  # bound the map: a long-lived process sees many IPs
        for stale in [k for k, v in _HITS.items() if not v or v[-1] < cutoff]:
            del _HITS[stale]
    hits = _HITS[key]
    while hits and hits[0] < cutoff:
        hits.popleft()
    if len(hits) >= limit:
        raise HTTPException(429, "Too many requests — please wait a moment and try again")
    hits.append(time.time())


# ---------------- health ----------------
@app.get("/health")
def health():
    return {"ok": True, "city": config.CITY_NAME, "district": config.DEFAULT_DISTRICT,
            "llm_live": config.llm_is_live(), "demo_mode": config.DEMO_MODE}


@app.get("/health/llm")
def health_llm():
    return {"live": config.llm_is_live(), "pool": POOL.status()}


# ---------------- public directory ----------------
@app.get("/api/v1/directory")
def get_directory(ulb: str | None = None):
    """Districts, urban local bodies and wards — so the frontends stop shipping
    their own hardcoded copy of the ward list and drifting from the backend."""
    code = (ulb or config.CITY_CODE).upper()
    return {
        "districts": directory.districts(),
        "ulbs": [{"code": u.code, "name": u.name, "name_ta": u.name_ta,
                  "district": u.district, "kind": u.kind} for u in directory.ULBS],
        "ulb": code,
        "wards": directory.wards_for(code),
        "categories": [{"key": k, **v} for k, v in config.CATEGORIES.items()],
    }


# ---------------- auth ----------------
@app.post("/api/v1/auth/request-otp")
def request_otp(body: OtpIn, request: Request, db: OrmSession = Depends(db_dep)):
    rate_limit(request, "otp", limit=10, window_s=300)
    phone = auth.normalize_phone(body.phone)
    if len(phone) != 10:
        raise HTTPException(400, "Enter a valid 10-digit mobile number")

    ph = auth.hash_phone(phone)
    rec = db.get(OtpChallenge, ph)
    window_start = now()
    if rec and rec.window_start > now() - dt.timedelta(minutes=config.OTP_SEND_WINDOW_MIN):
        if rec.sends >= config.OTP_MAX_SENDS:
            raise HTTPException(429, "Too many OTP requests for this number — try again later")
        window_start, sends = rec.window_start, rec.sends + 1
    else:
        sends = 1

    code = config.MOCK_OTP if config.DEMO_MODE else f"{secrets.randbelow(1_000_000):06d}"
    salt = secrets.token_hex(8)
    if not rec:
        rec = OtpChallenge(phone_hash=ph)
        db.add(rec)
    rec.code_hash = auth.hash_code(code, salt)
    rec.salt = salt
    rec.expires_at = now() + dt.timedelta(minutes=config.OTP_TTL_MIN)
    rec.attempts = 0
    rec.sends = sends
    rec.window_start = window_start
    db.commit()

    # In production this hands off to the SMS gateway. The code is echoed back
    # ONLY in demo mode — returning it from a live deployment would make the
    # whole verification step decorative.
    out = {"sent": True, "expires_in_minutes": config.OTP_TTL_MIN}
    if config.DEMO_MODE:
        out["demo_code"] = code
    return out


@app.post("/api/v1/auth/verify-otp")
def verify_otp(body: OtpVerifyIn, request: Request, db: OrmSession = Depends(db_dep)):
    rate_limit(request, "otp-verify", limit=20, window_s=300)
    phone = auth.normalize_phone(body.phone)
    rec = db.get(OtpChallenge, auth.hash_phone(phone))
    if not rec or rec.expires_at < now():
        raise HTTPException(400, "Code expired — please request a new OTP")
    if rec.attempts >= config.OTP_MAX_ATTEMPTS:
        raise HTTPException(429, "Too many incorrect attempts — please request a new OTP")

    rec.attempts += 1
    db.commit()
    if not secrets.compare_digest(rec.code_hash, auth.hash_code(body.code.strip(), rec.salt)):
        raise HTTPException(400, "Invalid code")

    # One-time use: consume the challenge so a shoulder-surfed SMS cannot be replayed.
    db.delete(rec)
    db.commit()
    return {"verified": True, "token": auth.issue_citizen_token(phone),
            "expires_in_minutes": config.CITIZEN_TOKEN_TTL_MIN}


@app.post("/api/v1/auth/officer/login")
def officer_login(body: OfficerLoginIn, request: Request, db: OrmSession = Depends(db_dep)):
    rate_limit(request, "officer-login", limit=10, window_s=300)
    officer = db.get(Officer, body.officer_id.strip().upper())
    # Same message and roughly the same work either way — an unknown officer id
    # and a wrong password must not be distinguishable.
    if not officer or not officer.active or not auth.verify_password(body.password, officer.password_hash):
        auth.verify_password(body.password, auth.hash_password("decoy"))
        raise HTTPException(401, "Invalid officer id or password")
    return {
        "token": auth.issue_officer_token(officer),
        "officer": {"id": officer.id, "name": officer.name, "role": officer.role,
                    "department": officer.department, "district": officer.district,
                    "ward": officer.ward},
        "expires_in_minutes": config.OFFICER_TOKEN_TTL_MIN,
    }


# ---------------- intake ----------------
_intake_calls = 0


@app.post("/api/v1/intake/message")
def intake_message(body: IntakeMessageIn, citizen: auth.Citizen = Depends(auth.current_citizen)):
    global _intake_calls
    # Each turn is an LLM call billed to the state. Verifying a phone number
    # should not buy an unbounded budget.
    rate_limit_key(f"intake:{citizen.phone_hash}",
                   config.INTAKE_MAX_MESSAGES_PER_HOUR, 3600)
    _intake_calls += 1
    if _intake_calls % 200 == 0:
        intake_engine.sweep_sessions()
    # Namespacing the session by the caller's identity stops one client from
    # reading or poisoning another's half-finished complaint by guessing an id.
    sid = f"{citizen.phone_hash[:16]}:{body.session_id}"
    session = intake_engine.get_session(sid, body.ui_language)
    return intake_engine.step(session, body.text)


# ---------------- file / track / reopen / feedback ----------------
@app.post("/api/v1/grievances")
def file_grievance(body: ConfirmIn, citizen: auth.Citizen = Depends(auth.current_citizen),
                   db: OrmSession = Depends(db_dep)):
    if not body.consent_given:
        raise HTTPException(400, "Consent is required to register a grievance")
    if not body.ward and not body.landmark:
        raise HTTPException(400, "A ward or a landmark is required")

    ulb_code = (body.ulb_code or config.CITY_CODE).upper()
    if not directory.ulb(ulb_code):
        raise HTTPException(400, f"Unknown urban local body '{ulb_code}'")

    # Replay check comes FIRST. A retry of a request that already succeeded must
    # return that grievance — not fall into the duplicate branch and tell the
    # citizen their own complaint is a duplicate of itself.
    if body.idempotency_key:
        prior = gov.find_by_idempotency_key(db, body.idempotency_key)
        if prior:
            return _slip(prior)

    if body.add_support_to:
        parent = db.get(Grievance, body.add_support_to)
        if not parent:
            raise HTTPException(404, "The grievance you are co-signing does not exist")
        if parent.status not in gov.OPEN_STATES:
            raise HTTPException(400, "That grievance is already closed — please file a new one")

    # What the conversation worked out — sub-category, the address the citizen
    # actually typed, the language they wrote in — is read from the server-side
    # session rather than trusted from the body. These columns existed from the
    # start and were never written, so every filed grievance claimed to be in
    # English and lost the free-text address behind the matched ward.
    draft = intake_engine.get_session(
        f"{citizen.phone_hash[:16]}:{body.session_id}", body.ui_language).acc

    dup = None
    if not body.add_support_to and not body.bypass_dedup:
        dup = gov.find_duplicate(db, body.category.value, body.ward, body.landmark, ulb_code)
        if dup:
            return {"duplicate": True, "existing_id": dup.id, "reporter_count": dup.reporter_count,
                    "message": "This issue is already registered in this ward."}

    g = gov.file_grievance(
        db, reporter_phone_hash=citizen.phone_hash, reporter_last4=citizen.last4,
        reporter_contact_enc=citizen.contact_enc,
        ui_language=body.ui_language,
        category=body.category.value, ward=body.ward, landmark=body.landmark,
        description_raw=body.description, description_clean=body.description,
        severity=body.severity.value, sensitivity=draft.sensitivity, gps=body.gps,
        add_support_to=body.add_support_to, ulb_code=ulb_code,
        sub_category=draft.sub_category, address_text=draft.address_text,
        language_detected=draft.language_detected,
        consent_given=body.consent_given, idempotency_key=body.idempotency_key,
    )
    return _slip(g)


@app.get("/api/v1/grievances/{gid}")
def track(gid: str, citizen: auth.Citizen = Depends(auth.current_citizen),
          db: OrmSession = Depends(db_dep)):
    """Tracking is owner-scoped.

    The pilot served this to anyone with an id, and ids were a four-digit random
    number — so the whole year's complaints, including the sealed ones naming an
    official, could be walked in a few thousand requests.
    """
    g = _owned_or_404(db, gid, citizen)
    return _slip(g, with_history=True)


@app.get("/api/v1/grievances")
def my_grievances(citizen: auth.Citizen = Depends(auth.current_citizen),
                  db: OrmSession = Depends(db_dep)):
    rows = db.execute(
        select(Grievance).where(Grievance.reporter_phone_hash == citizen.phone_hash)
        .order_by(Grievance.created_at.desc()).limit(50)
    ).scalars()
    return {"grievances": [_slip(g) for g in rows]}


@app.post("/api/v1/grievances/{gid}/reopen")
def reopen(gid: str, citizen: auth.Citizen = Depends(auth.current_citizen),
           db: OrmSession = Depends(db_dep)):
    g = _owned_or_404(db, gid, citizen)
    if g.status not in gov.CLOSED_STATES:
        raise HTTPException(400, "Only resolved grievances can be reopened")
    gov.audit(db, gid, "reopen", actor_id=g.reporter_last4, actor_role="citizen",
              from_val=g.status, to_val="reopened", note="Citizen not satisfied")
    g.status = "reopened"
    g.closed_at = None
    # A reopened grievance is not a fresh complaint, but it does need a live
    # clock — otherwise it sits permanently 'overdue' and never escalates again.
    g.sla_due_at = gov.sla_due(g.category, now(), g.severity)
    db.commit()
    return _slip(g, with_history=True)


@app.post("/api/v1/grievances/{gid}/feedback")
def feedback(gid: str, body: FeedbackIn,
             citizen: auth.Citizen = Depends(auth.current_citizen),
             db: OrmSession = Depends(db_dep)):
    g = _owned_or_404(db, gid, citizen)
    if g.status not in gov.CLOSED_STATES:
        raise HTTPException(400, "Feedback can be given once the grievance is resolved")
    existing = db.execute(
        select(Feedback).where(Feedback.grievance_id == gid)).scalars().first()
    if existing:
        raise HTTPException(409, "Feedback has already been recorded for this grievance")
    db.add(Feedback(grievance_id=gid, rating=body.rating, comment=body.comment))
    gov.audit(db, gid, "note", actor_id=g.reporter_last4, actor_role="citizen",
              note=f"Citizen rated the resolution {body.rating}/5")
    db.commit()
    return {"ok": True}


def _owned_or_404(db: OrmSession, gid: str, citizen: auth.Citizen) -> Grievance:
    g = db.get(Grievance, gid)
    # Deliberately 404 rather than 403 on someone else's grievance: a 403 would
    # confirm that the id exists, which is exactly what an enumerator wants.
    if not g or g.reporter_phone_hash != citizen.phone_hash:
        raise HTTPException(404, "Not found")
    return g


# ---------------- admin (officer-authenticated, jurisdiction-scoped) ----------------
def _visible(q, officer: auth.OfficerIdentity):
    """Narrow a query to what this officer is entitled to see."""
    if not officer.statewide and officer.district:
        q = q.where(Grievance.district == officer.district)
    if not officer.sees_sensitive:
        q = q.where(Grievance.sensitivity != "sensitive")
    if officer.role == "ward_officer" and officer.ward:
        q = q.where(Grievance.ward == officer.ward)
    return q


@app.get("/api/v1/admin/grievances")
def admin_list(status: str | None = None, ward: str | None = None, category: str | None = None,
               district: str | None = None, ulb: str | None = None, overdue: bool | None = None,
               limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
               officer: auth.OfficerIdentity = Depends(auth.current_officer),
               db: OrmSession = Depends(db_dep)):
    q = _visible(select(Grievance), officer)
    if status: q = q.where(Grievance.status == status)
    if ward: q = q.where(Grievance.ward == ward)
    if category: q = q.where(Grievance.category == category)
    if district: q = q.where(Grievance.district == district)
    if ulb: q = q.where(Grievance.ulb_code == ulb.upper())
    if overdue:
        q = q.where(Grievance.sla_due_at < now(), Grievance.status.in_(gov.OPEN_STATES))

    total = db.execute(select(func.count()).select_from(q.subquery())).scalar_one()
    rows = db.execute(
        q.order_by(Grievance.created_at.desc()).limit(limit).offset(offset)).scalars()
    return {"role": officer.role, "officer": officer.id, "total": total,
            "limit": limit, "offset": offset,
            "grievances": [_row(g) for g in rows]}


@app.get("/api/v1/admin/grievances/{gid}")
def admin_detail(gid: str, officer: auth.OfficerIdentity = Depends(auth.current_officer),
                 db: OrmSession = Depends(db_dep)):
    g = db.get(Grievance, gid)
    if not g:
        raise HTTPException(404, "Not found")
    if g.sensitivity == "sensitive" and not officer.sees_sensitive:
        raise HTTPException(403, "Restricted — sensitive grievance")
    if not officer.statewide and officer.district and g.district != officer.district:
        raise HTTPException(403, f"Outside your jurisdiction ({officer.district})")
    if g.sensitivity == "sensitive":
        gov.audit(db, gid, "sensitive_access", actor_id=officer.id, actor_role=officer.role,
                  note=f"Sensitive record viewed by {officer.name}"); db.commit()
    return {**_row(g), "description_raw": g.description_raw,
            "reporter_last4": g.reporter_last4,
            "history": [_ev(e) for e in g.events],
            "chain_valid": gov.verify_chain(db, gid)}


@app.patch("/api/v1/admin/grievances/{gid}")
def admin_update(gid: str, body: AdminUpdateIn,
                 officer: auth.OfficerIdentity = Depends(auth.current_officer),
                 db: OrmSession = Depends(db_dep)):
    auth.require_write(officer)
    g = db.get(Grievance, gid)
    if not g:
        raise HTTPException(404, "Not found")
    if g.sensitivity == "sensitive" and not officer.sees_sensitive:
        raise HTTPException(403, "Restricted — sensitive grievance")
    if not officer.statewide and officer.district and g.district != officer.district:
        raise HTTPException(403, f"Outside your jurisdiction ({officer.district})")

    if body.officer_id:
        target = db.get(Officer, body.officer_id)
        if not target or not target.active:
            raise HTTPException(400, f"Unknown officer '{body.officer_id}'")
        gov.audit(db, gid, "assign", actor_id=officer.id, actor_role=officer.role,
                  from_val=g.assigned_officer_id, to_val=target.id, note=body.note)
        g.assigned_officer_id = target.id
        # An unassigned grievance that just got an owner is, by definition,
        # assigned — the caller should not have to spell that out (and cannot,
        # since "assigned -> assigned" is not a legal transition).
        if g.status == "registered" and not body.status:
            gov.set_status(db, g, "assigned", actor_id=officer.id,
                           actor_role=officer.role, note="Owner assigned")
    if body.status:
        try:
            gov.set_status(db, g, body.status, actor_id=officer.id,
                           actor_role=officer.role, note=body.note)
        except gov.TransitionError as e:
            raise HTTPException(400, str(e)) from e
    if body.note and not body.status and not body.officer_id:
        gov.audit(db, gid, "note", actor_id=officer.id, actor_role=officer.role, note=body.note)
    db.commit(); db.refresh(g)
    return _row(g)


@app.get("/api/v1/admin/officers")
def admin_officers(officer: auth.OfficerIdentity = Depends(auth.current_officer),
                   db: OrmSession = Depends(db_dep)):
    """Assignable officers, so the console stops hardcoding a list of ids that
    drifts out of step with who actually holds the post."""
    q = select(Officer).where(Officer.active.is_not(False))
    if not officer.statewide and officer.district:
        q = q.where(Officer.district == officer.district)
    return {"officers": [{"id": o.id, "name": o.name, "role": o.role,
                          "department": o.department, "district": o.district, "ward": o.ward}
                         for o in db.execute(q.order_by(Officer.role)).scalars()]}


@app.get("/api/v1/admin/oversight")
def oversight(district: str | None = None,
              officer: auth.OfficerIdentity = Depends(auth.current_officer),
              db: OrmSession = Depends(db_dep)):
    q = _visible(select(Grievance), officer)
    if district:
        q = q.where(Grievance.district == district)
    all_g = list(db.execute(q).scalars())
    breached = [g for g in all_g if gov.is_overdue(g)]
    breached_ids = {g.id for g in breached}

    by_dept: dict[str, dict] = {}
    by_district: dict[str, dict] = {}
    for g in all_g:
        for bucket, key in ((by_dept, g.assigned_dept), (by_district, g.district or "—")):
            d = bucket.setdefault(key, {"total": 0, "open": 0, "breached": 0, "resolved": 0})
            d["total"] += 1
            if g.status in gov.OPEN_STATES: d["open"] += 1
            if g.status in gov.CLOSED_STATES: d["resolved"] += 1
            if g.id in breached_ids: d["breached"] += 1

    hotspots = sorted((g for g in all_g if g.reporter_count > 1),
                      key=lambda g: g.reporter_count, reverse=True)[:20]
    ratings = db.execute(select(func.avg(Feedback.rating))).scalar()
    # Two health numbers the CM Cell should not have to go looking for: messages
    # the state owes citizens but has not delivered, and any grievance whose
    # audit chain no longer verifies (which should always be zero).
    health = {}
    if officer.statewide:
        health = {"pending_notifications": notify.pending_count(db),
                  "audit_chain_breaks": len(gov.verify_all_chains(db, limit=500))}
    return {
        **health,
        "scope": "state" if officer.statewide else (officer.district or config.DEFAULT_DISTRICT),
        "total": len(all_g),
        "open": sum(1 for g in all_g if g.status in gov.OPEN_STATES),
        "resolved": sum(1 for g in all_g if g.status in gov.CLOSED_STATES),
        "breached": len(breached),
        "sensitive": sum(1 for g in all_g if g.sensitivity == "sensitive"),
        "avg_rating": round(ratings, 2) if ratings else None,
        "by_department": by_dept,
        "by_district": by_district,
        "hotspots": [{"id": g.id, "category": g.category, "ward": g.ward,
                      "district": g.district, "reporters": g.reporter_count}
                     for g in hotspots],
    }


@app.post("/api/v1/admin/run-escalation")
def run_escalation(officer: auth.OfficerIdentity = Depends(auth.current_officer),
                   db: OrmSession = Depends(db_dep)):
    auth.require_write(officer)
    if officer.role not in ("commissioner", "collector", "cm_cell"):
        raise HTTPException(403, "Only the commissioner tier and above may run escalation")
    intake_engine.sweep_sessions()
    escalated = gov.escalate_overdue(db)
    return {"escalated": escalated, "notifications": notify.flush(db)}


@app.post("/api/v1/admin/retention/purge")
def retention_purge(officer: auth.OfficerIdentity = Depends(auth.current_officer),
                    db: OrmSession = Depends(db_dep)):
    """DPDP Act 2023 retention run: erase reporter identifiers from long-closed
    grievances. The grievances themselves are permanent records and stay."""
    auth.require_write(officer)
    if officer.role != "cm_cell":
        raise HTTPException(403, "Only the CM Cell may run the retention job")
    return {"purged": gov.purge_pii(db), "retention_days": config.PII_RETENTION_DAYS}


# ---------------- unattended maintenance ----------------
@app.post("/api/v1/system/jobs")
def system_jobs(request: Request, purge: bool = True, db: OrmSession = Depends(db_dep)):
    """Scheduled run: escalate breaches, deliver queued messages, sweep stale
    sessions, verify the audit chains, apply retention.

    Authenticated by a shared secret rather than an officer login — a cron job
    has no human to sign in, and reusing an officer's credentials for it would
    put a person's name on actions they did not take. Disabled unless
    SYSTEM_TOKEN is set.
    """
    if not config.SYSTEM_TOKEN:
        raise HTTPException(404, "Not found")
    supplied = request.headers.get("X-System-Token", "")
    if not secrets.compare_digest(supplied, config.SYSTEM_TOKEN):
        raise HTTPException(401, "Invalid system token")
    return jobs.run_all(db, purge=purge)


# ---------------- serializers ----------------
def _cat_label(cat: str) -> dict:
    c = config.CATEGORIES.get(cat, config.CATEGORIES["other"])
    return {"key": cat, "ta": c["ta"], "en": c["en"], "dept": c["dept"]}


def _slip(g: Grievance, with_history: bool = False) -> dict:
    ulb = directory.ulb(g.ulb_code or "")
    d = {
        "id": g.id, "status": g.status, "category": _cat_label(g.category),
        "dept": g.assigned_dept, "ward": g.ward, "landmark": g.landmark,
        "district": g.district, "ulb": ulb.name if ulb else None, "ulb_code": g.ulb_code,
        "severity": g.severity, "sensitivity": g.sensitivity,
        # Timestamps carry the +05:30 offset explicitly: an officer reading
        # "due 18:30" must not be seeing a UTC instant labelled as local time.
        "sla_due_at": ist_iso(g.sla_due_at),
        "reporter_count": g.reporter_count, "created_at": ist_iso(g.created_at),
        "ui_language": g.ui_language,
    }
    if with_history:
        d["history"] = [_ev(e) for e in g.events]
    return d


def _row(g: Grievance) -> dict:
    return {**_slip(g), "overdue": gov.is_overdue(g), "escalation_level": g.escalation_level,
            "officer_id": g.assigned_officer_id, "description": g.description_clean}


def _ev(e: AuditEvent) -> dict:
    return {"type": e.event_type, "from": e.from_val, "to": e.to_val, "note": e.note,
            "actor": e.actor_id, "role": e.actor_role, "at": ist_iso(e.at)}


# ---------------- static frontends ----------------
FRONT = Path(__file__).resolve().parents[2] / "frontend"
if FRONT.exists():
    app.mount("/app", StaticFiles(directory=str(FRONT), html=True), name="frontend")


@app.get("/")
def root():
    return RedirectResponse("/app/citizen.html")
