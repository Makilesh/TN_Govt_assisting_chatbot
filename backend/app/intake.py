"""Conversational intake state machine.

Two independent layers guarantee 'ask only when needed, never nag':
  Layer 1 (model): the prompt tells Gemini to ask one required item at a time and
                   stop once all three are known.
  Layer 2 (here) : a hard QUESTION_BUDGET and a server-side merge that never lets
                   the model loop — once the budget is hit we force the confirm step,
                   pushing any remaining uncertainty into the editable card.

Conversation state is persisted. In the pilot it lived in a module-level dict,
which meant a restart dropped every half-finished complaint on the floor and a
second uvicorn worker could not see the first one's conversation. The dict is
now only a per-process cache in front of the `intake_sessions` table.
"""
from __future__ import annotations
import datetime as dt
import json
from dataclasses import dataclass, field, asdict
from sqlalchemy import select

from . import config, directory
from .config import QUESTION_BUDGET
from .db import IntakeSession as SessionRow, SessionLocal, now
from .schemas import IntakeResult, Extraction
from .prompts import INTAKE_SYSTEM_PROMPT
from .llm_gateway import POOL, GatewayExhausted


@dataclass
class Accum:
    category: str | None = None
    sub_category: str | None = None
    description_clean: str | None = None
    ward: str | None = None
    landmark: str | None = None
    address_text: str | None = None
    severity: str | None = None
    language_detected: str = "en"
    sensitivity: str = "normal"
    ulb_code: str = config.CITY_CODE
    district: str | None = None


@dataclass
class Session:
    id: str
    ui_language: str = "en"
    acc: Accum = field(default_factory=Accum)
    clarify_count: int = 0
    transcript: list[dict] = field(default_factory=list)


# Per-process cache; the database is the source of truth.
_SESSIONS: dict[str, Session] = {}
# Transcripts are kept for the audit trail but capped so one abusive client
# cannot grow a single row without bound.
_MAX_TRANSCRIPT = 40


def _serialize(s: Session) -> str:
    return json.dumps({"acc": asdict(s.acc), "clarify_count": s.clarify_count,
                       "transcript": s.transcript[-_MAX_TRANSCRIPT:]}, ensure_ascii=False)


def _deserialize(sid: str, ui_language: str, blob: str) -> Session:
    data = json.loads(blob or "{}")
    acc_fields = {f for f in Accum.__dataclass_fields__}
    acc = Accum(**{k: v for k, v in (data.get("acc") or {}).items() if k in acc_fields})
    return Session(id=sid, ui_language=ui_language, acc=acc,
                   clarify_count=int(data.get("clarify_count", 0)),
                   transcript=list(data.get("transcript") or []))


def get_session(sid: str, ui_language: str = "en") -> Session:
    s = _SESSIONS.get(sid)
    if not s:
        db = SessionLocal()
        try:
            row = db.get(SessionRow, sid)
            s = _deserialize(sid, ui_language, row.state_json) if row else Session(id=sid)
        finally:
            db.close()
        _SESSIONS[sid] = s
    s.ui_language = ui_language
    return s


def save_session(s: Session) -> None:
    db = SessionLocal()
    try:
        row = db.get(SessionRow, s.id)
        if not row:
            row = SessionRow(id=s.id)
            db.add(row)
        row.ui_language = s.ui_language
        row.state_json = _serialize(s)
        row.updated_at = now()
        db.commit()
    finally:
        db.close()


def sweep_sessions(ttl_minutes: int | None = None) -> int:
    """Drop conversations nobody came back to. Returns how many were removed."""
    ttl = config.SESSION_TTL_MIN if ttl_minutes is None else ttl_minutes
    cutoff = now() - dt.timedelta(minutes=ttl)
    db = SessionLocal()
    try:
        stale = db.execute(select(SessionRow).where(SessionRow.updated_at < cutoff)).scalars().all()
        for row in stale:
            _SESSIONS.pop(row.id, None)
            db.delete(row)
        db.commit()
        return len(stale)
    finally:
        db.close()


def _merge(acc: Accum, ext: Extraction) -> None:
    if ext.category: acc.category = ext.category.value
    if ext.sub_category: acc.sub_category = ext.sub_category
    if ext.description_clean: acc.description_clean = ext.description_clean
    if ext.severity: acc.severity = ext.severity.value
    # Once a citizen has written in Tamil, a one-word Latin-script answer to
    # "which ward?" does not make them an English speaker. Keep the first
    # non-English detection — it decides the language of every SMS they get.
    if ext.language_detected and (acc.language_detected == "en"
                                  or ext.language_detected != "en"):
        acc.language_detected = ext.language_detected
    if ext.location.ward: acc.ward = ext.location.ward
    if ext.location.landmark: acc.landmark = ext.location.landmark
    if ext.location.address_text: acc.address_text = ext.location.address_text


def _locate(acc: Accum, text: str) -> None:
    """Pin the grievance to a ULB and district from whatever the citizen wrote.

    A statewide deployment cannot assume every line belongs to the pilot city:
    'water lorry not coming, Anna Nagar Madurai' has to reach the Madurai
    corporation, not Coimbatore's.
    """
    code, ward = directory.resolve_area(text, acc.ulb_code or config.CITY_CODE)
    if ward and not acc.ward:
        acc.ward = ward
    if code and code != acc.ulb_code and (ward or not acc.ward):
        acc.ulb_code = code
    acc.district = directory.district_of(acc.ulb_code) or config.DEFAULT_DISTRICT


def _known_json(acc: Accum) -> str:
    return json.dumps({
        "category": acc.category,
        "description_clean": acc.description_clean,
        "ward": acc.ward, "landmark": acc.landmark,
        "address_text": acc.address_text,
        "severity": acc.severity,
    }, ensure_ascii=False)


def build_user_content(acc: Accum, latest: str) -> str:
    # The mock and the real model both receive: known-so-far + latest citizen line.
    return f'KNOWN: {_known_json(acc)}\n---\n{latest}'


def _required_complete(acc: Accum) -> bool:
    return bool(acc.category and (acc.ward or acc.landmark or acc.address_text)
                and acc.description_clean)


def step(session: Session, text: str) -> dict:
    """Process one citizen turn. Returns a dict the API/frontend renders."""
    session.transcript.append({"role": "user", "text": text})
    system = INTAKE_SYSTEM_PROMPT.format(city=config.CITY_NAME, ui_language=session.ui_language)
    user = build_user_content(session.acc, text)

    try:
        result: IntakeResult = POOL.generate(group="intake", system=system, user=user)
    except GatewayExhausted:
        # Degrade gracefully — never turn a citizen away.
        save_session(session)
        return _confirm_payload(session, forced=True, note="high_load")

    _merge(session.acc, result.extraction)
    _locate(session.acc, text)
    if result.sensitivity_hint == "sensitive":
        session.acc.sensitivity = "sensitive"

    budget_hit = session.clarify_count >= QUESTION_BUDGET
    ready = result.action == "ready_to_file" or _required_complete(session.acc)

    if ready or budget_hit:
        save_session(session)
        return _confirm_payload(session, forced=budget_hit and not ready)

    session.clarify_count += 1
    session.transcript.append({"role": "bot", "text": result.assistant_message})
    save_session(session)
    return {
        "mode": "ask",
        "assistant_message": result.assistant_message,
        "clarify_count": session.clarify_count,
        "budget": QUESTION_BUDGET,
    }


def _confirm_payload(session: Session, forced: bool, note: str = "") -> dict:
    a = session.acc
    ulb = directory.ulb(a.ulb_code)
    return {
        "mode": "confirm",
        "assistant_message": ("நன்றி. உங்கள் புகாரின் விவரங்கள் கீழே தயார் செய்யப்பட்டுள்ளன. தயவுசெய்து அவற்றைச் சரிபார்த்து சமர்ப்பிக்கவும்."
                              if session.ui_language == "ta"
                              else "Thank you. The details of your grievance have been drafted below. Please review and submit."),
        "draft": {
            "category": a.category, "sub_category": a.sub_category,
            "description": a.description_clean, "ward": a.ward,
            "landmark": a.landmark or a.address_text, "severity": a.severity or "medium",
            "sensitivity": a.sensitivity, "language_detected": a.language_detected,
            "ulb_code": a.ulb_code, "ulb_name": ulb.name if ulb else None,
            "district": a.district or config.DEFAULT_DISTRICT,
            "wards": directory.wards_for(a.ulb_code),
        },
        "forced": forced, "note": note,
    }
