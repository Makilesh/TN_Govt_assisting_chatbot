"""Citizen notifications.

The filing slip tells the citizen "you will receive SMS updates". Until now
nothing sent them: the platform recorded a grievance and then went silent, so
the only way to learn that a complaint had been assigned, escalated or resolved
was to come back and check. For a grievance system that is not a missing
feature, it is the difference between a record and a service.

Design:
  * messages are queued into an outbox, not sent inline — a gateway outage is a
    retry, and a slow gateway never holds up a citizen's filing request;
  * the destination is never stored on the outbox row. It is read from the
    grievance's encrypted contact at send time, so a grievance whose identifier
    has been purged under the retention policy simply stops being contactable;
  * messages are written in the language the citizen used, not the officer's;
  * the sender is an adapter. `console` logs (dev/demo), `none` disables, and a
    real gateway (state SMS provider) registers via `register_sender`.
"""
from __future__ import annotations
import datetime as dt
import logging
from typing import Callable, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from . import config, crypto
from .db import Grievance, Notification, now, to_ist

log = logging.getLogger("nagar_kuraiteer.notify")


class Sender(Protocol):
    def __call__(self, phone: str, body: str) -> None: ...


def _console_sender(phone: str, body: str) -> None:
    # Never log the full number — the last four are enough to trace a delivery.
    log.info("SMS -> ••••••%s : %s", phone[-4:], body)


def _null_sender(phone: str, body: str) -> None:
    return None


_SENDERS: dict[str, Sender] = {"console": _console_sender, "none": _null_sender}


def register_sender(name: str, sender: Sender) -> None:
    """Plug in the state's SMS gateway: register_sender("tnsms", send_fn) and
    set NOTIFY_SENDER=tnsms."""
    _SENDERS[name] = sender


def _sender() -> Sender:
    return _SENDERS.get(config.NOTIFY_SENDER, _console_sender)


# ---------------------------------------------------------------------------
# Message text
# ---------------------------------------------------------------------------
def _date(value: dt.datetime | None, lang: str) -> str:
    ist = to_ist(value)
    return ist.strftime("%d-%m-%Y") if ist else "—"


_TEMPLATES: dict[str, dict[str, Callable[[Grievance, dict], str]]] = {
    "filed": {
        "en": lambda g, c: (f"Your grievance {g.id} has been registered with the "
                            f"{g.assigned_dept}. Target date: {c['due']}. "
                            f"Track it with this id on the Nagar Kuraiteer portal."),
        "ta": lambda g, c: (f"தங்கள் புகார் {g.id} {g.assigned_dept} துறையில் "
                            f"பதிவு செய்யப்பட்டுள்ளது. இலக்குத் தேதி: {c['due']}. "
                            f"இந்த எண் மூலம் நிலையை அறியலாம்."),
    },
    "status": {
        "en": lambda g, c: f"Grievance {g.id} is now '{c['to']}'.",
        "ta": lambda g, c: f"புகார் {g.id} தற்போது '{c['to']}' நிலையில் உள்ளது.",
    },
    "escalated": {
        "en": lambda g, c: (f"Grievance {g.id} passed its deadline and has been "
                            f"escalated to the {c['to'].replace('_', ' ')}. "
                            f"New target date: {c['due']}."),
        "ta": lambda g, c: (f"புகார் {g.id} கால அவகாசம் முடிந்ததால் "
                            f"{c['to'].replace('_', ' ')} அளவிற்கு உயர்த்தப்பட்டது. "
                            f"புதிய இலக்குத் தேதி: {c['due']}."),
    },
    "resolved": {
        "en": lambda g, c: (f"Grievance {g.id} has been marked resolved. If you are "
                            f"not satisfied you can reopen it on the portal."),
        "ta": lambda g, c: (f"புகார் {g.id} தீர்க்கப்பட்டதாகக் குறிக்கப்பட்டுள்ளது. "
                            f"திருப்தி இல்லையெனில் மீண்டும் திறக்கலாம்."),
    },
}


def render(g: Grievance, event: str, ctx: dict | None = None) -> tuple[str, str]:
    """(language, body) for this grievance and event."""
    lang = "ta" if (g.ui_language == "ta" or g.language_detected in ("ta", "ta-latin")) else "en"
    ctx = {**(ctx or {})}
    ctx.setdefault("due", _date(g.sla_due_at, lang))
    ctx.setdefault("to", g.status)
    template = _TEMPLATES.get(event, _TEMPLATES["status"])
    return lang, template.get(lang, template["en"])(g, ctx)


# ---------------------------------------------------------------------------
# Queue + delivery
# ---------------------------------------------------------------------------
def queue(db: OrmSession, g: Grievance, event: str, ctx: dict | None = None) -> Notification | None:
    """Add a message to the outbox. Never raises — a notification failure must
    not roll back the grievance it is about."""
    if not config.NOTIFY_ENABLED:
        return None
    try:
        lang, body = render(g, event, ctx)
        note = Notification(grievance_id=g.id, event=event, language=lang, body=body)
        db.add(note)
        db.flush()
        return note
    except Exception:  # noqa: BLE001
        log.exception("could not queue a %s notification for %s", event, g.id)
        return None


def flush(db: OrmSession, limit: int = 100) -> dict[str, int]:
    """Attempt delivery of pending messages. Safe to call repeatedly."""
    sent = failed = skipped = 0
    if not config.NOTIFY_ENABLED:
        return {"sent": 0, "failed": 0, "skipped": 0}

    send = _sender()
    pending = db.execute(
        select(Notification).where(Notification.status == "pending")
        .order_by(Notification.created_at).limit(limit)
    ).scalars().all()

    for note in pending:
        g = db.get(Grievance, note.grievance_id)
        phone = crypto.decrypt(g.reporter_contact_enc) if g else None
        if not phone:
            # No reachable contact: either the retention job erased it or the
            # record predates encrypted contacts. Abandon rather than retry.
            note.status = "failed"
            note.last_error = "no contact on file"
            skipped += 1
            continue
        note.attempts += 1
        try:
            send(phone, note.body)
            note.status = "sent"
            note.sent_at = now()
            sent += 1
        except Exception as e:  # noqa: BLE001 — gateway errors are expected
            note.last_error = str(e)[:500]
            if note.attempts >= config.NOTIFY_MAX_ATTEMPTS:
                note.status = "failed"
                failed += 1
            log.warning("notification %s for %s failed (attempt %s): %s",
                        note.id, note.grievance_id, note.attempts, e)
    db.commit()
    return {"sent": sent, "failed": failed, "skipped": skipped}


def pending_count(db: OrmSession) -> int:
    return len(db.execute(
        select(Notification.id).where(Notification.status == "pending")).scalars().all())
