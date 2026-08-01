"""Database engine, session, and ORM models.

Governance rules baked in here:
  * the audit log is APPEND-ONLY and there is no hard-delete path anywhere —
    closure is a status, never a row deletion;
  * the reporter's phone number is never stored in the clear (DPDP Act 2023) —
    only a keyed hash for matching and the last four digits for display;
  * timestamps are stored in UTC and rendered in IST, so a "due tomorrow" shown
    to a Chennai officer means tomorrow in Chennai.

Conversation and OTP state live in the database rather than in process memory:
a state deployment runs several workers behind a load balancer, and an OTP
verified on worker 1 has to be honoured by worker 2.
"""
from __future__ import annotations
import datetime as dt
from sqlalchemy import (create_engine, inspect, text, String, Integer, Float,
                        DateTime, Text, Boolean, ForeignKey, Index)
from sqlalchemy.orm import (DeclarativeBase, Mapped, mapped_column, sessionmaker, relationship)
from .config import DB_URL

engine = create_engine(DB_URL, connect_args={"check_same_thread": False} if DB_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

# Indian Standard Time. Every timestamp is stored naive-UTC and converted here
# at the edges; nothing in the domain reasons about a local clock directly.
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


class Base(DeclarativeBase):
    pass


def now() -> dt.datetime:
    """Current UTC instant, naive — the storage convention for every column."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def to_ist(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(IST)


def ist_iso(value: dt.datetime | None) -> str | None:
    """ISO-8601 with the +05:30 offset spelled out, so clients cannot guess wrong."""
    ist = to_ist(value)
    return ist.isoformat() if ist else None


class Grievance(Base):
    __tablename__ = "grievances"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    # Reporter identity — keyed hash + last four digits only. See auth.hash_phone.
    reporter_phone_hash: Mapped[str] = mapped_column(String, index=True)
    reporter_last4: Mapped[str] = mapped_column(String, default="")
    # Encrypted copy of the number, readable only by the notification job so the
    # platform can keep its "you will receive SMS updates" promise. Erased by
    # the retention job at the same time as the hash. See crypto.py.
    reporter_contact_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    consent_given: Mapped[bool] = mapped_column(Boolean, default=True)
    gps_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    gps_lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    channel: Mapped[str] = mapped_column(String, default="web")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now, index=True)
    closed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    pii_purged_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, default="registered", index=True)
    ui_language: Mapped[str] = mapped_column(String, default="en")
    assigned_dept: Mapped[str] = mapped_column(String)
    assigned_officer_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    sla_due_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    escalation_level: Mapped[int] = mapped_column(Integer, default=0)
    sensitivity: Mapped[str] = mapped_column(String, default="normal", index=True)
    # jurisdiction — district and ULB own the grievance, ward locates it
    district: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    ulb_code: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # model-extracted
    category: Mapped[str] = mapped_column(String, index=True)
    sub_category: Mapped[str | None] = mapped_column(String, nullable=True)
    description_clean: Mapped[str] = mapped_column(Text)
    description_raw: Mapped[str] = mapped_column(Text)   # citizen's exact words — write once
    language_detected: Mapped[str] = mapped_column(String, default="en")
    ward: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    landmark: Mapped[str | None] = mapped_column(String, nullable=True)
    address_text: Mapped[str | None] = mapped_column(String, nullable=True)
    severity: Mapped[str] = mapped_column(String, default="medium")
    # dedup / hotspot
    parent_grievance_id: Mapped[str | None] = mapped_column(String, nullable=True)
    reporter_count: Mapped[int] = mapped_column(Integer, default=1)
    # replay protection — a retried "file" never becomes a second grievance
    idempotency_key: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)

    events: Mapped[list["AuditEvent"]] = relationship(back_populates="grievance", order_by="AuditEvent.at")


Index("ix_grievances_dist_status", Grievance.district, Grievance.status)
Index("ix_grievances_ward_cat", Grievance.ward, Grievance.category, Grievance.status)


class AuditEvent(Base):
    """Append-only. Never updated or deleted. Optional hash chain for integrity."""
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    grievance_id: Mapped[str] = mapped_column(ForeignKey("grievances.id"), index=True)
    event_type: Mapped[str] = mapped_column(String)   # created|status|assign|note|reopen|sensitive_access
    from_val: Mapped[str | None] = mapped_column(String, nullable=True)
    to_val: Mapped[str | None] = mapped_column(String, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_id: Mapped[str] = mapped_column(String)
    actor_role: Mapped[str] = mapped_column(String)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)
    prev_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    hash: Mapped[str | None] = mapped_column(String, nullable=True)

    grievance: Mapped["Grievance"] = relationship(back_populates="events")


class Officer(Base):
    __tablename__ = "officers"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    role: Mapped[str] = mapped_column(String)   # ward_officer|dept_head|commissioner|collector|cm_cell|auditor
    department: Mapped[str | None] = mapped_column(String, nullable=True)
    district: Mapped[str | None] = mapped_column(String, nullable=True)
    ward: Mapped[str | None] = mapped_column(String, nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Feedback(Base):
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    grievance_id: Mapped[str] = mapped_column(ForeignKey("grievances.id"), index=True)
    rating: Mapped[int] = mapped_column(Integer)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)


class OtpChallenge(Base):
    """One row per phone number. Holds only a keyed digest of the live code."""
    __tablename__ = "otp_challenges"
    phone_hash: Mapped[str] = mapped_column(String, primary_key=True)
    code_hash: Mapped[str] = mapped_column(String)
    salt: Mapped[str] = mapped_column(String)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    sends: Mapped[int] = mapped_column(Integer, default=0)
    window_start: Mapped[dt.datetime] = mapped_column(DateTime, default=now)


class Notification(Base):
    """Outbox for citizen messages.

    Queued rather than sent inline so a gateway outage becomes a retry instead
    of a broken promise, and so every message the state sent a citizen is on the
    record. The destination is never stored here — it is read from the
    grievance's encrypted contact at send time, which means a purged grievance
    automatically stops being contactable.
    """
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    grievance_id: Mapped[str] = mapped_column(ForeignKey("grievances.id"), index=True)
    event: Mapped[str] = mapped_column(String)        # filed|status|escalated|resolved
    language: Mapped[str] = mapped_column(String, default="en")
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String, default="pending", index=True)  # pending|sent|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now, index=True)
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class IntakeSession(Base):
    """Conversation state, so a citizen mid-complaint survives a restart or a
    request that lands on a different worker."""
    __tablename__ = "intake_sessions"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    ui_language: Mapped[str] = mapped_column(String, default="en")
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now, index=True)


# ---------------------------------------------------------------------------
# Schema bootstrap
# ---------------------------------------------------------------------------
def _add_missing_columns() -> None:
    """Additive migration for SQLite deployments created before these columns.

    `create_all` only creates missing *tables*, so an already-deployed database
    would keep serving with the old shape and fail on first write. Government
    data is not something to drop and recreate, so new nullable columns are
    ALTERed in instead.
    """
    if not DB_URL.startswith("sqlite"):
        return  # managed elsewhere (Alembic) on a real RDBMS
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue
            existing = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing or column.primary_key:
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" ' \
                      f'{column.type.compile(engine.dialect)}'
                conn.execute(text(ddl))


def init_db() -> None:
    _add_missing_columns()
    Base.metadata.create_all(engine)
