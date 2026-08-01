"""Governance layer — the CM's-office standard.

* Every state change writes an APPEND-ONLY, hash-chained AuditEvent.
* Sensitive grievances are flagged, routed away from the official they concern,
  and masked from the ordinary queue.
* SLA due dates run on the Tamil Nadu working calendar and an escalation ladder
  that actually hands the file to a named officer at the next tier.
* Nothing is ever hard-deleted; personal identifiers age out, the record does not.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import secrets
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession
from .db import Grievance, AuditEvent, Officer, Feedback, now, to_ist, IST
from . import auth, config, crypto, directory, notify

# Every place that means "still the government's problem" reads this one tuple.
OPEN_STATES: tuple[str, ...] = (
    "registered", "assigned", "in_progress", "reopened", "escalated",
)
CLOSED_STATES: tuple[str, ...] = ("resolved", "closed")

# Legal status transitions. Without this, `PATCH ?status=banana` was accepted and
# written into the tamper-evident audit trail as though it were the truth.
STATUS_FLOW: dict[str, set[str]] = {
    "registered":  {"assigned", "in_progress", "escalated", "resolved", "closed"},
    "assigned":    {"in_progress", "escalated", "resolved", "closed"},
    "in_progress": {"escalated", "resolved", "closed"},
    "escalated":   {"assigned", "in_progress", "resolved", "closed"},
    "reopened":    {"assigned", "in_progress", "escalated", "resolved", "closed"},
    "resolved":    {"reopened", "closed"},
    "closed":      {"reopened"},
}

ALL_STATUSES: tuple[str, ...] = tuple(STATUS_FLOW)


class TransitionError(ValueError):
    """Raised when a status change is not a legal move for that grievance."""


def can_transition(current: str, target: str) -> bool:
    return target in STATUS_FLOW.get(current, set())


def assert_transition(current: str, target: str) -> None:
    if target not in ALL_STATUSES:
        raise TransitionError(f"Unknown status '{target}'")
    if not can_transition(current, target):
        raise TransitionError(f"Cannot move a grievance from '{current}' to '{target}'")


# ---------------- audit (append-only, hash-chained) ----------------
def _last_hash(db: OrmSession, gid: str) -> str | None:
    ev = db.execute(
        select(AuditEvent).where(AuditEvent.grievance_id == gid)
        .order_by(AuditEvent.id.desc())
    ).scalars().first()
    return ev.hash if ev else None


def audit(db: OrmSession, gid: str, event_type: str, actor_id: str, actor_role: str,
          from_val=None, to_val=None, note=None) -> AuditEvent:
    prev = _last_hash(db, gid)
    ts = now()  # pin one timestamp for both the stored row and the hash payload
    payload = f"{gid}|{event_type}|{from_val}|{to_val}|{note}|{actor_id}|{prev}|{ts.isoformat()}"
    h = hashlib.sha256(payload.encode()).hexdigest()
    ev = AuditEvent(grievance_id=gid, event_type=event_type, from_val=from_val,
                    to_val=to_val, note=note, actor_id=actor_id, actor_role=actor_role,
                    prev_hash=prev, hash=h, at=ts)
    db.add(ev)
    db.flush()  # make it visible to the next _last_hash() in this same transaction
    return ev


def verify_chain(db: OrmSession, gid: str) -> bool:
    prev = None
    for ev in db.execute(select(AuditEvent).where(AuditEvent.grievance_id == gid)
                         .order_by(AuditEvent.id)).scalars():
        if ev.prev_hash != prev:
            return False  # linkage broken
        payload = f"{gid}|{ev.event_type}|{ev.from_val}|{ev.to_val}|{ev.note}|{ev.actor_id}|{prev}|{ev.at.isoformat()}"
        if hashlib.sha256(payload.encode()).hexdigest() != ev.hash:
            return False  # content tampered
        prev = ev.hash
    return True


def verify_all_chains(db: OrmSession, limit: int | None = None) -> list[str]:
    """Ids whose audit chain no longer verifies.

    A tamper-evident log that is only checked when a human happens to open the
    record is not a control — nobody opens the record an insider quietly edited.
    This sweeps every grievance so the CM Cell sees a non-zero count on its own.
    """
    q = select(Grievance.id).order_by(Grievance.created_at.desc())
    if limit:
        q = q.limit(limit)
    return [gid for gid in db.execute(q).scalars() if not verify_chain(db, gid)]


# ---------------- routing / sensitivity ----------------
def classify_sensitivity(text: str, hint: str = "normal") -> str:
    if hint == "sensitive":
        return "sensitive"
    tl = (text or "").lower()
    return "sensitive" if any(k.lower() in tl for k in config.SENSITIVE_KEYWORDS) else "normal"


def officer_for(db: OrmSession, role: str, *, district: str | None = None,
                dept: str | None = None, ward: str | None = None) -> Officer | None:
    """The officer holding `role` for this jurisdiction.

    Narrowest match first: an exact ward/department officer in the right district,
    then the same role anywhere in the district, then a statewide holder of the
    role (the CM Cell is the only tier that is genuinely statewide). Returning
    None is fine — the grievance simply stays unassigned at that tier and the
    ladder keeps climbing.
    """
    # `is_not(False)` rather than `is_(True)`: rows migrated in from the pilot
    # schema have NULL in `active` and are still very much on duty.
    q = select(Officer).where(Officer.role == role, Officer.active.is_not(False))
    if role == "ward_officer" and ward:
        exact = db.execute(q.where(Officer.ward == ward)).scalars().first()
        if exact:
            return exact
    if role == "dept_head" and dept:
        exact = db.execute(q.where(Officer.department == dept)).scalars().first()
        if exact:
            return exact
    if district:
        in_district = db.execute(q.where(Officer.district == district)).scalars().first()
        if in_district:
            return in_district
    return db.execute(q).scalars().first()


def route(db: OrmSession, category: str, ward: str | None, sensitivity: str,
          district: str | None = None) -> tuple[str, str | None]:
    """Return (department, assigned_officer_id).

    Sensitive grievances are NEVER routed to the ordinary ward officer (who may be
    the subject); they go to the collector/cm_cell escalation tier instead.
    """
    dept = config.CATEGORIES.get(category, config.CATEGORIES["other"])["dept"]
    if sensitivity == "sensitive":
        officer = (officer_for(db, "collector", district=district)
                   or officer_for(db, "cm_cell"))
        return dept, (officer.id if officer else None)
    officer = officer_for(db, "ward_officer", district=district, ward=ward) if ward else None
    if not officer:
        officer = officer_for(db, "dept_head", district=district, dept=dept)
    return dept, (officer.id if officer else None)


# ---------------- SLA on the Tamil Nadu working calendar ----------------
def is_working_day(day: dt.date) -> bool:
    if day.weekday() in config.SLA_WEEKLY_OFF:
        return False
    if day.strftime("%m-%d") in config.SLA_FIXED_HOLIDAYS:
        return False
    return day.isoformat() not in config.SLA_EXTRA_HOLIDAYS


def sla_days_for(category: str, severity: str = "medium") -> int:
    days = config.CATEGORIES.get(category, config.CATEGORIES["other"])["sla_days"]
    if severity == "high":
        days = max(1, round(days * config.SLA_HIGH_SEVERITY_FACTOR))
    return int(days)


def sla_due(category: str, created: dt.datetime, severity: str = "medium") -> dt.datetime:
    """Deadline as a UTC instant, computed on the IST working calendar.

    A calendar-day clock quietly manufactures breaches: a garbage complaint filed
    on the Friday before Pongal is 'overdue' before any office reopens, and the
    escalation ladder then acts on that fiction. Counting only working days —
    and landing the deadline at the close of the working day in IST — makes the
    breach list mean what an officer thinks it means.
    """
    days = sla_days_for(category, severity)
    if not config.SLA_WORKING_DAYS_ONLY:
        return created + dt.timedelta(days=days)

    cursor = to_ist(created).date()
    remaining, guard = days, 0
    while remaining > 0 and guard < 400:
        cursor += dt.timedelta(days=1)
        guard += 1
        if is_working_day(cursor):
            remaining -= 1
    deadline = dt.datetime.combine(cursor, dt.time(17, 30), tzinfo=IST)
    return deadline.astimezone(dt.timezone.utc).replace(tzinfo=None)


def is_overdue(g: Grievance) -> bool:
    return bool(g.sla_due_at and g.sla_due_at < now() and g.status in OPEN_STATES)


# ---------------- escalation ----------------
def escalate_overdue(db: OrmSession) -> list[str]:
    """Move breached, still-open grievances one step up the ladder.

    Escalation used to only increment a counter, which meant a breached file was
    marked 'escalated' while still sitting in the same officer's queue with an
    already-expired clock — visible accountability, no actual handover. Now the
    grievance is reassigned to the officer holding the next tier and given a
    fresh, shorter clock so the new owner is measured from the day they got it.
    """
    moved = []
    for g in db.execute(select(Grievance).where(Grievance.status.in_(OPEN_STATES))).scalars():
        if not is_overdue(g) or g.escalation_level >= len(config.ESCALATION_LADDER) - 1:
            continue
        frm = config.ESCALATION_LADDER[g.escalation_level]
        g.escalation_level += 1
        to_role = config.ESCALATION_LADDER[g.escalation_level]
        g.status = "escalated"

        nxt = officer_for(db, to_role, district=g.district, dept=g.assigned_dept, ward=g.ward)
        audit(db, g.id, "status", actor_id="system", actor_role="system",
              from_val=frm, to_val=to_role, note="SLA breached — auto-escalated")
        if nxt and nxt.id != g.assigned_officer_id:
            audit(db, g.id, "assign", actor_id="system", actor_role="system",
                  from_val=g.assigned_officer_id, to_val=nxt.id,
                  note=f"Handed to {to_role} on escalation")
            g.assigned_officer_id = nxt.id
        # The new owner gets their own clock — at high severity, so the file
        # does not sit at the next tier for another full cycle.
        g.sla_due_at = sla_due(g.category, now(), "high")
        notify.queue(db, g, "escalated", {"to": to_role})
        moved.append(g.id)
    db.commit()
    return moved


# ---------------- filing + dedup ----------------
# Crockford-style alphabet: no I/L/O/U, so an ID read aloud over the phone to a
# helpline operator cannot be mistranscribed.
_ID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_id(db: OrmSession | None = None, ulb_code: str | None = None) -> str:
    """A collision-free, non-enumerable tracking id.

    The pilot used random.randint(4000, 9999): 6,000 possible ids per year meant
    a ~50% chance of a primary-key collision by the 92nd grievance, and an
    attacker could walk the entire year's complaints — including the sensitive
    ones — with 6,000 requests. 32^7 keyspace from `secrets`, checked against the
    table, fixes both.
    """
    code = (ulb_code or config.CITY_CODE).upper()
    year = dt.date.today().year
    for _ in range(12):
        suffix = "".join(secrets.choice(_ID_ALPHABET) for _ in range(7))
        gid = f"TN-{code}-{year}-{suffix}"
        if db is None or db.get(Grievance, gid) is None:
            return gid
    raise RuntimeError("Could not allocate a unique grievance id")


def _tokens(text: str | None) -> set[str]:
    return {t for t in "".join(c if c.isalnum() else " " for c in (text or "").lower()).split()
            if len(t) > 2}


def find_duplicate(db: OrmSession, category: str, ward: str | None,
                   landmark: str | None = None, ulb_code: str | None = None) -> Grievance | None:
    """An open grievance this new one would duplicate, or None.

    Two guards the pilot lacked. A time window, because an open ticket used to
    shadow its ward forever — a streetlight complaint from last year silently
    blocked this year's, and the citizen was told their problem was 'already
    registered'. And a landmark check, because a ward is a few square kilometres:
    two different broken streetlights in Ward 42 are two grievances, not one.
    """
    if directory.is_unlisted(ward) or category == "other":
        return None

    cutoff = now() - dt.timedelta(days=config.DEDUP_WINDOW_DAYS)
    q = select(Grievance).where(
        Grievance.category == category, Grievance.ward == ward,
        Grievance.status.in_(OPEN_STATES), Grievance.parent_grievance_id.is_(None),
        Grievance.created_at >= cutoff,
    ).order_by(Grievance.created_at.desc())
    if ulb_code:
        q = q.where(Grievance.ulb_code == ulb_code)

    new_tokens = _tokens(landmark)
    for candidate in db.execute(q).scalars():
        old_tokens = _tokens(candidate.landmark)
        # Only treat as distinct when BOTH sides named a place and the places
        # share nothing. If either is silent about the spot, ward-level match
        # stands and the citizen still gets the choice of co-signing.
        if new_tokens and old_tokens and not (new_tokens & old_tokens):
            continue
        return candidate
    return None


def find_by_idempotency_key(db: OrmSession, key: str) -> Grievance | None:
    return db.execute(
        select(Grievance).where(Grievance.idempotency_key == key)).scalars().first()


def file_grievance(db: OrmSession, *, ui_language, category, ward, landmark,
                   description_raw, description_clean, severity, sensitivity,
                   reporter_phone: str | None = None, reporter_phone_hash: str | None = None,
                   reporter_last4: str | None = None, reporter_contact_enc: str | None = None,
                   gps=None,
                   add_support_to: str | None = None, district: str | None = None,
                   ulb_code: str | None = None, sub_category: str | None = None,
                   address_text: str | None = None, language_detected: str = "en",
                   channel: str = "web", consent_given: bool = True,
                   idempotency_key: str | None = None) -> Grievance:
    # Callers hold either the raw number (seeding, batch import from the
    # helpline) or only the hash carried in the citizen's session token. The
    # plaintext never reaches a column either way.
    if reporter_phone_hash:
        phone_hash = reporter_phone_hash
        last4 = reporter_last4 or ""
    elif reporter_phone:
        phone_hash = auth.hash_phone(reporter_phone)
        last4 = auth.phone_last4(reporter_phone)
        # Seeding and helpline imports hold the plaintext, so they can supply
        # the reachable copy themselves.
        reporter_contact_enc = reporter_contact_enc or crypto.encrypt(
            auth.normalize_phone(reporter_phone))
    else:
        raise ValueError("A reporter phone number or its hash is required")

    # Replay guard: a retried request (flaky mobile network, double tap) must
    # return the grievance it already created, not dispatch a second crew.
    if idempotency_key:
        prior = find_by_idempotency_key(db, idempotency_key)
        if prior:
            return prior

    # Co-report path: attach the citizen's voice to an existing open issue.
    if add_support_to:
        parent = db.get(Grievance, add_support_to)
        if parent:
            parent.reporter_count += 1
            audit(db, parent.id, "note", actor_id=last4, actor_role="citizen",
                  note="Additional citizen co-reported this issue")
            db.commit(); db.refresh(parent)
            return parent

    ulb_code = (ulb_code or config.CITY_CODE).upper()
    district = district or directory.district_of(ulb_code) or config.DEFAULT_DISTRICT
    sensitivity = classify_sensitivity(description_raw, sensitivity)
    dept, officer_id = route(db, category, ward, sensitivity, district)
    created = now()
    severity = severity or "medium"
    g = Grievance(
        id=new_id(db, ulb_code), reporter_phone_hash=phone_hash, reporter_last4=last4,
        reporter_contact_enc=reporter_contact_enc,
        consent_given=consent_given, ui_language=ui_language,
        category=category, sub_category=sub_category, ward=ward, landmark=landmark,
        address_text=address_text, language_detected=language_detected, channel=channel,
        district=district, ulb_code=ulb_code,
        description_raw=description_raw, description_clean=description_clean or description_raw,
        severity=severity, sensitivity=sensitivity,
        assigned_dept=dept, assigned_officer_id=officer_id,
        sla_due_at=sla_due(category, created, severity), created_at=created,
        gps_lat=(gps or {}).get("lat"), gps_lng=(gps or {}).get("lng"),
        status="assigned" if officer_id else "registered",
        idempotency_key=idempotency_key,
    )
    db.add(g); db.flush()
    audit(db, g.id, "created", actor_id=last4, actor_role="citizen",
          to_val="registered", note=f"Routed to {dept}"
          + (" (sensitive → collector)" if sensitivity == "sensitive" else ""))
    if officer_id:
        audit(db, g.id, "assign", actor_id="system", actor_role="system",
              to_val=officer_id, note="Auto-assigned on intake")
    notify.queue(db, g, "filed")
    db.commit(); db.refresh(g)
    return g


def set_status(db: OrmSession, g: Grievance, target: str, *, actor_id: str,
               actor_role: str, note: str | None = None) -> Grievance:
    """Validated status change + audit entry. The only way status ever moves."""
    assert_transition(g.status, target)
    audit(db, g.id, "status", actor_id=actor_id, actor_role=actor_role,
          from_val=g.status, to_val=target, note=note)
    g.status = target
    g.closed_at = now() if target in CLOSED_STATES else None
    notify.queue(db, g, "resolved" if target == "resolved" else "status", {"to": target})
    return g


# ---------------- retention (DPDP Act 2023) ----------------
def purge_pii(db: OrmSession, older_than_days: int | None = None) -> list[str]:
    """Erase the reporter's identifier from long-closed grievances.

    The grievance itself is a permanent public record and is never deleted; what
    ages out is the ability to tie it back to a person. Run from a scheduled job.
    """
    days = config.PII_RETENTION_DAYS if older_than_days is None else older_than_days
    cutoff = now() - dt.timedelta(days=days)
    purged = []
    rows = db.execute(select(Grievance).where(
        Grievance.status.in_(CLOSED_STATES),
        Grievance.closed_at.is_not(None), Grievance.closed_at < cutoff,
        Grievance.pii_purged_at.is_(None),
    )).scalars()
    for g in rows:
        g.reporter_phone_hash = ""
        g.reporter_last4 = ""
        g.reporter_contact_enc = None   # the citizen is no longer contactable
        g.pii_purged_at = now()
        audit(db, g.id, "note", actor_id="system", actor_role="system",
              note=f"Reporter identifier erased after {days}-day retention period")
        purged.append(g.id)
    db.commit()
    return purged
