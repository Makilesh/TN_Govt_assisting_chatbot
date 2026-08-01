"""Core guarantees, all with the LLM in mock mode (no network)."""
import os, sys, pathlib
os.environ["LLM_MODE"] = "mock"
os.environ["DB_URL"] = "sqlite:///./test_nk.db"
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault("DEMO_MODE", "1")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest
from app import intake as ie
from app.config import QUESTION_BUDGET


@pytest.fixture(autouse=True)
def clean_db():
    from app.db import Base, engine, init_db
    Base.metadata.drop_all(bind=engine)
    init_db()
    ie._SESSIONS.clear()



def fresh(sid):
    ie._SESSIONS.pop(sid, None)
    return ie.get_session(sid, "en")


def test_asks_for_location_then_files():
    s = fresh("s1")
    r1 = ie.step(s, "street light not working")     # has category + desc, missing ward
    assert r1["mode"] == "ask"
    r2 = ie.step(s, "in Gandhipuram")               # supplies ward
    assert r2["mode"] == "confirm"
    assert r2["draft"]["category"] == "streetlight"
    assert "Gandhipuram" in r2["draft"]["ward"]


def test_complete_first_message_files_without_questions():
    s = fresh("s2")
    r = ie.step(s, "garbage not collected in R.S. Puram for days")
    assert r["mode"] == "confirm"          # nothing to ask — must not interrogate
    assert s.clarify_count == 0


def test_question_budget_is_hard_capped():
    s = fresh("s3")
    for _ in range(10):
        ie.step(s, "there is a problem")   # deliberately vague, never gives location
        if s.clarify_count >= QUESTION_BUDGET:
            break
    r = ie.step(s, "still vague")
    assert s.clarify_count <= QUESTION_BUDGET
    assert r["mode"] == "confirm"           # forced to confirm, never a 4th question


def test_severity_inferred_high_for_danger():
    s = fresh("s4")
    r = ie.step(s, "open manhole overflowing near Ukkadam, very dangerous")
    assert r["mode"] == "confirm"
    assert r["draft"]["severity"] == "high"


def test_sensitivity_flagged():
    s = fresh("s5")
    r = ie.step(s, "the water officer demanded money in Ukkadam to fix the line")
    assert r["draft"]["sensitivity"] == "sensitive"


def test_governance_filing_dedup_and_audit_chain():
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9111111111", ui_language="en",
                           category="streetlight", ward="Peelamedu (Ward 71)", landmark="x",
                           description_raw="light off", description_clean="light off",
                           severity="high", sensitivity="normal")
    assert g.id.startswith("TN-CBE-")
    assert gov.verify_chain(db, g.id) is True
    dup = gov.find_duplicate(db, "streetlight", "Peelamedu (Ward 71)")
    assert dup is not None and dup.id == g.id
    db.close()


def test_sensitive_never_routed_to_ward_officer():
    from app.db import SessionLocal, Officer
    from app import governance as gov
    db = SessionLocal()
    if not db.query(Officer).filter_by(role="collector").first():
        db.add(Officer(id="C1", name="Collector", role="collector")); db.commit()
    g = gov.file_grievance(db, reporter_phone="9222222222", ui_language="en",
                           category="water_supply", ward="Ukkadam (Ward 20)", landmark=None,
                           description_raw="engineer took a bribe", description_clean="bribe",
                           severity="high", sensitivity="sensitive")
    assert g.sensitivity == "sensitive"
    off = db.get(Officer, g.assigned_officer_id) if g.assigned_officer_id else None
    assert off is None or off.role == "collector"    # never a ward officer
    db.close()


def test_loop_prevention_and_address_extraction():
    s = fresh("s6")
    # Turn 1: complain
    r1 = ie.step(s, "garbage not collected")
    assert r1["mode"] == "ask"
    assert s.acc.category == "garbage"
    assert s.acc.description_clean == "garbage not collected"

    # Turn 2: answer with non-ward area name
    r2 = ie.step(s, "sathya nagar")
    assert r2["mode"] == "confirm"
    assert s.acc.category == "garbage"
    # Ensure description was NOT overwritten by the location!
    assert s.acc.description_clean == "garbage not collected"
    # Ensure address_text was extracted
    assert s.acc.address_text == "sathya nagar"
    assert r2["draft"]["landmark"] == "sathya nagar"


def test_other_category_never_triggers_duplicate():
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    g1 = gov.file_grievance(db, reporter_phone="9999999999", ui_language="en",
                            category="other", ward="Gandhipuram (Ward 42)", landmark="street 1",
                            description_raw="stray dogs", description_clean="stray dogs",
                            severity="medium", sensitivity="normal")
    assert g1.id is not None
    dup = gov.find_duplicate(db, "other", "Gandhipuram (Ward 42)")
    assert dup is None  # Must be None because category is "other"!
    db.close()


def test_other_or_not_listed_ward_never_triggers_duplicate():
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    g1 = gov.file_grievance(db, reporter_phone="9999999992", ui_language="en",
                            category="streetlight", ward="Other / Not Listed", landmark="street 1",
                            description_raw="light off", description_clean="light off",
                            severity="medium", sensitivity="normal")
    assert g1.id is not None
    dup = gov.find_duplicate(db, "streetlight", "Other / Not Listed")
    assert dup is None  # Must be None because ward contains "not listed"!
    db.close()


# ---------------------------------------------------------------------------
# Session-token identity: the citizen is whoever the token says, never a body field
# ---------------------------------------------------------------------------
import pytest as _pytest


@_pytest.fixture()
def client():
    from fastapi.testclient import TestClient
    from app.main import app
    from app.main import _HITS
    _HITS.clear()      # the per-IP throttle is process-wide; tests share an IP
    return TestClient(app)


def citizen_token(client, phone="9999999991"):
    r = client.post("/api/v1/auth/request-otp", json={"phone": phone})
    assert r.status_code == 200
    code = r.json()["demo_code"]
    v = client.post("/api/v1/auth/verify-otp", json={"phone": phone, "code": code})
    assert v.status_code == 200
    return v.json()["token"]


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def officer_token(client, officer_id="OFF-CMCELL"):
    from app.db import SessionLocal, Officer
    from app import auth
    db = SessionLocal()
    if not db.get(Officer, officer_id):
        role = {"OFF-CMCELL": "cm_cell", "OFF-COLL": "collector",
                "OFF-AUDIT": "auditor", "OFF-WARD42": "ward_officer"}[officer_id]
        db.add(Officer(id=officer_id, name=officer_id, role=role, active=True,
                       district=None if role in ("cm_cell", "auditor") else "Coimbatore",
                       ward="Gandhipuram (Ward 42)" if role == "ward_officer" else None,
                       password_hash=auth.hash_password("demo1234")))
        db.commit()
    db.close()
    r = client.post("/api/v1/auth/officer/login",
                    json={"officer_id": officer_id, "password": "demo1234"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def file_payload(**over):
    payload = {"session_id": "sess-test", "ui_language": "en", "category": "streetlight",
               "ward": "Gandhipuram (Ward 42)", "landmark": "street 1",
               "description": "light off again", "severity": "medium"}
    payload.update(over)
    return payload


def test_filing_requires_a_verified_session(client):
    r = client.post("/api/v1/grievances", json=file_payload())
    assert r.status_code == 401


def test_reporter_identity_comes_from_the_token_not_the_body(client):
    """Spoofing someone else's number in the body must not attribute the
    grievance to them."""
    token = citizen_token(client, "9000000123")
    r = client.post("/api/v1/grievances",
                    json=file_payload(reporter_phone="9111111111"), headers=bearer(token))
    assert r.status_code == 200
    gid = r.json()["id"]

    from app.db import SessionLocal, Grievance
    from app import auth
    db = SessionLocal()
    g = db.get(Grievance, gid)
    assert g.reporter_phone_hash == auth.hash_phone("9000000123")
    assert g.reporter_phone_hash != auth.hash_phone("9111111111")
    assert g.reporter_last4 == "0123"
    db.close()


def test_citizen_cannot_track_someone_elses_grievance(client):
    mine = citizen_token(client, "9000000123")
    gid = client.post("/api/v1/grievances", json=file_payload(),
                      headers=bearer(mine)).json()["id"]
    assert client.get(f"/api/v1/grievances/{gid}", headers=bearer(mine)).status_code == 200

    other = citizen_token(client, "9000000999")
    resp = client.get(f"/api/v1/grievances/{gid}", headers=bearer(other))
    # 404, not 403 — a 403 would confirm the id exists to an enumerator.
    assert resp.status_code == 404


def test_grievance_ids_are_not_enumerable():
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    ids = {gov.new_id(db) for _ in range(500)}
    assert len(ids) == 500                       # no collisions
    suffixes = {i.rsplit("-", 1)[1] for i in ids}
    assert all(len(s) == 7 for s in suffixes)    # 32^7 keyspace, not 6000
    db.close()


def test_officer_role_cannot_be_asserted_by_a_header(client):
    """The pilot trusted `X-Role`. Sending it must now achieve nothing."""
    r = client.get("/api/v1/admin/grievances", headers={"X-Role": "cm_cell"})
    assert r.status_code == 401


def test_officer_login_and_sensitive_masking(client):
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    gov.file_grievance(db, reporter_phone="9333333333", ui_language="en",
                       category="water_supply", ward="Gandhipuram (Ward 42)", landmark="x",
                       description_raw="the officer demanded money", description_clean="bribe",
                       severity="high", sensitivity="sensitive", district="Coimbatore")
    gov.file_grievance(db, reporter_phone="9333333334", ui_language="en",
                       category="streetlight", ward="Gandhipuram (Ward 42)", landmark="y",
                       description_raw="light off", description_clean="light off",
                       severity="medium", sensitivity="normal", district="Coimbatore")
    db.close()

    cm = client.get("/api/v1/admin/grievances", headers=bearer(officer_token(client, "OFF-CMCELL")))
    assert cm.status_code == 200
    assert any(g["sensitivity"] == "sensitive" for g in cm.json()["grievances"])

    ward = client.get("/api/v1/admin/grievances", headers=bearer(officer_token(client, "OFF-WARD42")))
    assert ward.status_code == 200
    assert all(g["sensitivity"] != "sensitive" for g in ward.json()["grievances"])


def test_auditor_is_read_only(client):
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9444444444", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="z",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal")
    gid = g.id
    db.close()
    tok = officer_token(client, "OFF-AUDIT")
    assert client.get(f"/api/v1/admin/grievances/{gid}", headers=bearer(tok)).status_code == 200
    r = client.patch(f"/api/v1/admin/grievances/{gid}",
                     json={"status": "resolved"}, headers=bearer(tok))
    assert r.status_code == 403


def test_invalid_status_transition_is_rejected(client):
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9555555555", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="z",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal", district="Coimbatore")
    gid = g.id
    db.close()
    tok = bearer(officer_token(client, "OFF-CMCELL"))
    assert client.patch(f"/api/v1/admin/grievances/{gid}",
                        json={"status": "banana"}, headers=tok).status_code == 400
    assert client.patch(f"/api/v1/admin/grievances/{gid}",
                        json={"status": "resolved"}, headers=tok).status_code == 200
    # resolved -> in_progress is not a legal move
    assert client.patch(f"/api/v1/admin/grievances/{gid}",
                        json={"status": "in_progress"}, headers=tok).status_code == 400


# ---------------------------------------------------------------------------
# Filing rules
# ---------------------------------------------------------------------------
def test_bypass_dedup_flag(client):
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    g1 = gov.file_grievance(db, reporter_phone="9999999991", ui_language="en",
                            category="streetlight", ward="Gandhipuram (Ward 42)", landmark="street 1",
                            description_raw="light off", description_clean="light off",
                            severity="medium", sensitivity="normal")
    assert gov.find_duplicate(db, "streetlight", "Gandhipuram (Ward 42)", "street 1").id == g1.id
    db.close()

    token = citizen_token(client, "9999999991")
    resp1 = client.post("/api/v1/grievances", json=file_payload(), headers=bearer(token))
    assert resp1.status_code == 200
    assert resp1.json().get("duplicate") is True

    resp2 = client.post("/api/v1/grievances", json=file_payload(bypass_dedup=True),
                        headers=bearer(token))
    assert resp2.status_code == 200
    assert resp2.json().get("duplicate") is not True
    assert resp2.json()["id"] != g1.id


def test_idempotent_filing_does_not_duplicate(client):
    """A retried request on a flaky mobile network must not dispatch two crews."""
    token = citizen_token(client, "9000000321")
    payload = file_payload(idempotency_key="abc-123")
    first = client.post("/api/v1/grievances", json=payload, headers=bearer(token))
    second = client.post("/api/v1/grievances", json=payload, headers=bearer(token))
    assert first.status_code == second.status_code == 200
    # The retry must return the grievance itself — not be told by the duplicate
    # engine that the citizen's own complaint duplicates itself.
    assert second.json().get("duplicate") is not True
    assert first.json()["id"] == second.json()["id"]


def test_dedup_window_expires():
    """An open ticket must not shadow its ward forever."""
    import datetime as dt
    from app.db import SessionLocal, now
    from app import config, governance as gov
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9666666666", ui_language="en",
                           category="garbage", ward="Peelamedu (Ward 71)", landmark=None,
                           description_raw="garbage", description_clean="garbage",
                           severity="medium", sensitivity="normal")
    assert gov.find_duplicate(db, "garbage", "Peelamedu (Ward 71)") is not None
    g.created_at = now() - dt.timedelta(days=config.DEDUP_WINDOW_DAYS + 1)
    db.commit()
    assert gov.find_duplicate(db, "garbage", "Peelamedu (Ward 71)") is None
    db.close()


def test_dedup_distinguishes_different_landmarks():
    """Two different broken streetlights in one ward are two grievances."""
    from app.db import SessionLocal
    from app import governance as gov
    db = SessionLocal()
    gov.file_grievance(db, reporter_phone="9777777777", ui_language="en",
                       category="streetlight", ward="Peelamedu (Ward 71)",
                       landmark="Kalapatti main road",
                       description_raw="light off", description_clean="light off",
                       severity="medium", sensitivity="normal")
    assert gov.find_duplicate(db, "streetlight", "Peelamedu (Ward 71)",
                              "Hope College bus stop") is None
    assert gov.find_duplicate(db, "streetlight", "Peelamedu (Ward 71)",
                              "kalapatti main road") is not None
    db.close()


# ---------------------------------------------------------------------------
# SLA calendar and escalation
# ---------------------------------------------------------------------------
def test_sla_skips_sundays_and_state_holidays():
    import datetime as dt
    from app.db import IST
    from app import governance as gov
    # Saturday 10 Jan 2026, 10:00 IST. A 2-day garbage SLA must skip Sunday the
    # 11th and the Pongal holidays (14-17), landing on Tuesday the 13th.
    created = dt.datetime(2026, 1, 10, 10, 0, tzinfo=IST).astimezone(dt.timezone.utc).replace(tzinfo=None)
    due = gov.sla_due("garbage", created, "medium")
    due_ist = due.replace(tzinfo=dt.timezone.utc).astimezone(IST)
    assert due_ist.date() == dt.date(2026, 1, 13)
    assert gov.is_working_day(dt.date(2026, 1, 11)) is False   # Sunday
    assert gov.is_working_day(dt.date(2026, 1, 15)) is False   # Pongal


def test_high_severity_shortens_the_clock():
    from app import governance as gov
    assert gov.sla_days_for("road", "high") < gov.sla_days_for("road", "medium")


def test_escalation_reassigns_to_the_next_tier():
    """Escalation has to move the file to a named officer, not just a counter."""
    import datetime as dt
    from app.db import SessionLocal, Officer, now
    from app import governance as gov
    db = SessionLocal()
    db.add_all([
        Officer(id="W1", name="Ward", role="ward_officer", district="Coimbatore",
                ward="Peelamedu (Ward 71)", department="Roads Wing", active=True),
        Officer(id="D1", name="Dept", role="dept_head", district="Coimbatore",
                department="Roads Wing", active=True),
    ])
    db.commit()
    g = gov.file_grievance(db, reporter_phone="9888888888", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal", district="Coimbatore")
    assert g.assigned_officer_id == "W1"
    g.sla_due_at = now() - dt.timedelta(days=2)
    db.commit()

    moved = gov.escalate_overdue(db)
    db.refresh(g)
    assert g.id in moved
    assert g.escalation_level == 1
    assert g.assigned_officer_id == "D1"        # actually handed over
    assert g.sla_due_at > now()                 # new owner gets a live clock
    db.close()


# ---------------------------------------------------------------------------
# Data protection
# ---------------------------------------------------------------------------
def test_phone_number_is_never_stored_in_the_clear():
    from app.db import SessionLocal, Grievance
    from app import governance as gov
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9812345678", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal")
    stored = " ".join(str(v) for v in g.__dict__.values() if v is not None)
    assert "9812345678" not in stored
    assert g.reporter_last4 == "5678"
    assert not hasattr(Grievance, "reporter_phone")
    db.close()


def test_retention_purge_erases_identity_but_keeps_the_record():
    import datetime as dt
    from app.db import SessionLocal, Grievance, now
    from app import governance as gov
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9812345670", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal")
    gid = g.id
    g.status = "closed"
    g.closed_at = now() - dt.timedelta(days=400)
    db.commit()

    assert gid in gov.purge_pii(db)
    db.refresh(g)
    assert g.reporter_phone_hash == ""
    assert db.get(Grievance, gid) is not None          # the record itself survives
    assert g.description_raw == "pothole"              # and so do the citizen's words
    assert gov.verify_chain(db, gid) is True
    db.close()


def test_expired_otp_is_rejected(client):
    import datetime as dt
    from app.db import SessionLocal, OtpChallenge, now
    from app import auth
    r = client.post("/api/v1/auth/request-otp", json={"phone": "9000000777"})
    code = r.json()["demo_code"]
    db = SessionLocal()
    rec = db.get(OtpChallenge, auth.hash_phone("9000000777"))
    rec.expires_at = now() - dt.timedelta(minutes=1)
    db.commit(); db.close()
    v = client.post("/api/v1/auth/verify-otp", json={"phone": "9000000777", "code": code})
    assert v.status_code == 400


def test_otp_cannot_be_replayed(client):
    r = client.post("/api/v1/auth/request-otp", json={"phone": "9000000778"})
    code = r.json()["demo_code"]
    assert client.post("/api/v1/auth/verify-otp",
                       json={"phone": "9000000778", "code": code}).status_code == 200
    assert client.post("/api/v1/auth/verify-otp",
                       json={"phone": "9000000778", "code": code}).status_code == 400


def test_token_signature_is_verified():
    from app import auth
    token = auth.issue_citizen_token("9000000001")
    assert auth.read_token(token) is not None
    body, sig = token.rsplit(".", 1)
    assert auth.read_token(f"{body}.{'a' * len(sig)}") is None
    assert auth.read_token("sess-9000000001") is None   # the pilot's token format


# ---------------------------------------------------------------------------
# Statewide directory
# ---------------------------------------------------------------------------
def test_directory_covers_the_state():
    from app import directory
    assert len(directory.DISTRICTS) == 38
    assert len(directory.ULBS) == 21
    assert {u.district for u in directory.ULBS} <= set(directory.DISTRICTS)
    assert directory.district_of("MDU") == "Madurai"
    # every ULB is usable on day one, mapped wards or not
    assert directory.wards_for("KRR") == [directory.UNLISTED_WARD]


def test_grievance_outside_the_pilot_city_routes_to_its_own_ulb():
    s = fresh("s-mdu")
    ie.step(s, "no water supply in Anna Nagar Madurai for three days")
    assert s.acc.ulb_code == "MDU"
    assert s.acc.district == "Madurai"


# ---------------------------------------------------------------------------
# Citizen notifications — the app promises SMS updates, so it has to send them
# ---------------------------------------------------------------------------
@_pytest.fixture()
def outbox(monkeypatch):
    """Capture what the SMS gateway would have been handed."""
    from app import config, notify
    sent = []
    notify.register_sender("test", lambda phone, body: sent.append((phone, body)))
    monkeypatch.setattr(config, "NOTIFY_SENDER", "test")
    return sent


def test_filing_queues_a_message_and_it_reaches_the_citizen(outbox):
    from app.db import SessionLocal
    from app import governance as gov, notify
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9812345611", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal")
    assert notify.pending_count(db) == 1
    assert notify.flush(db)["sent"] == 1
    phone, body = outbox[-1]
    assert phone == "9812345611"        # decrypted only at send time
    assert g.id in body and "Roads Wing" in body
    assert notify.pending_count(db) == 0
    db.close()


def test_message_is_written_in_the_citizens_language(outbox):
    from app.db import SessionLocal
    from app import governance as gov, notify
    db = SessionLocal()
    gov.file_grievance(db, reporter_phone="9812345612", ui_language="ta",
                       category="garbage", ward="Peelamedu (Ward 71)", landmark="a",
                       description_raw="குப்பை", description_clean="garbage",
                       severity="medium", sensitivity="normal", language_detected="ta")
    notify.flush(db)
    assert "தங்கள் புகார்" in outbox[-1][1]
    db.close()


def test_status_change_and_escalation_notify_the_citizen(outbox):
    import datetime as dt
    from app.db import SessionLocal, Officer, now
    from app import governance as gov, notify
    db = SessionLocal()
    db.add_all([
        Officer(id="W9", name="Ward", role="ward_officer", district="Coimbatore",
                ward="Peelamedu (Ward 71)", department="Roads Wing", active=True),
        Officer(id="D9", name="Dept", role="dept_head", district="Coimbatore",
                department="Roads Wing", active=True),
    ])
    db.commit()
    g = gov.file_grievance(db, reporter_phone="9812345613", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal", district="Coimbatore")
    notify.flush(db)
    outbox.clear()

    gov.set_status(db, g, "resolved", actor_id="W9", actor_role="ward_officer")
    db.commit()
    notify.flush(db)
    assert "resolved" in outbox[-1][1].lower()

    g.status = "assigned"
    g.sla_due_at = now() - dt.timedelta(days=2)
    db.commit()
    outbox.clear()
    gov.escalate_overdue(db)
    notify.flush(db)
    assert "escalated" in outbox[-1][1].lower()
    db.close()


def test_a_purged_citizen_is_no_longer_contactable(outbox):
    """Retention must actually cut off contact, not just blank a column."""
    import datetime as dt
    from app.db import SessionLocal, Notification, now
    from app import governance as gov, notify
    from sqlalchemy import select
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9812345614", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal")
    gid = g.id
    notify.flush(db)          # the filing message goes out normally
    outbox.clear()
    g.status = "closed"
    g.closed_at = now() - dt.timedelta(days=400)
    db.commit()
    gov.purge_pii(db)

    notify.queue(db, g, "status", {"to": "closed"})
    db.commit()
    result = notify.flush(db)
    assert result["sent"] == 0 and result["skipped"] == 1
    row = db.execute(select(Notification).where(Notification.grievance_id == gid)
                     .order_by(Notification.id.desc())).scalars().first()
    assert row.status == "failed" and row.last_error == "no contact on file"
    assert not outbox
    db.close()


def test_gateway_failure_is_retried_then_abandoned(monkeypatch):
    from app.db import SessionLocal
    from app import config, governance as gov, notify

    def boom(phone, body):
        raise RuntimeError("gateway down")

    notify.register_sender("broken", boom)
    monkeypatch.setattr(config, "NOTIFY_SENDER", "broken")
    monkeypatch.setattr(config, "NOTIFY_MAX_ATTEMPTS", 2)

    db = SessionLocal()
    gov.file_grievance(db, reporter_phone="9812345615", ui_language="en",
                       category="road", ward="Peelamedu (Ward 71)", landmark="a",
                       description_raw="pothole", description_clean="pothole",
                       severity="medium", sensitivity="normal")
    assert notify.flush(db) == {"sent": 0, "failed": 0, "skipped": 0}  # attempt 1: still pending
    assert notify.pending_count(db) == 1
    assert notify.flush(db)["failed"] == 1                             # attempt 2: abandoned
    assert notify.pending_count(db) == 0
    db.close()


def test_contact_is_encrypted_at_rest():
    from app.db import SessionLocal
    from app import crypto, governance as gov
    if not crypto.available():
        _pytest.skip("cryptography not installed")
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9812345616", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal")
    assert "9812345616" not in (g.reporter_contact_enc or "")
    assert crypto.decrypt(g.reporter_contact_enc) == "9812345616"
    assert crypto.decrypt("not-a-real-ciphertext") is None
    db.close()


# ---------------------------------------------------------------------------
# Audit sweep and scheduled maintenance
# ---------------------------------------------------------------------------
def test_tampering_is_caught_by_the_sweep_not_only_on_open():
    from app.db import SessionLocal, AuditEvent
    from app import governance as gov
    from sqlalchemy import select
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9812345617", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal")
    assert gov.verify_all_chains(db) == []

    # Someone with database access quietly edits history.
    ev = db.execute(select(AuditEvent).where(AuditEvent.grievance_id == g.id)).scalars().first()
    ev.note = "Routed to a different department"
    db.commit()
    assert g.id in gov.verify_all_chains(db)
    db.close()


def test_scheduled_run_does_every_job(outbox):
    import datetime as dt
    from app.db import SessionLocal, now
    from app import governance as gov, jobs
    db = SessionLocal()
    g = gov.file_grievance(db, reporter_phone="9812345618", ui_language="en",
                           category="road", ward="Peelamedu (Ward 71)", landmark="a",
                           description_raw="pothole", description_clean="pothole",
                           severity="medium", sensitivity="normal", district="Coimbatore")
    g.sla_due_at = now() - dt.timedelta(days=3)
    db.commit()

    report = jobs.run_all(db)
    assert g.id in report["escalated"]
    assert report["notifications"]["sent"] >= 1
    assert report["audit_chain_breaks"] == []
    db.close()


def test_system_jobs_endpoint_needs_the_shared_secret(client, monkeypatch):
    from app import config
    # Disabled entirely until a token is configured.
    monkeypatch.setattr(config, "SYSTEM_TOKEN", "")
    assert client.post("/api/v1/system/jobs").status_code == 404

    monkeypatch.setattr(config, "SYSTEM_TOKEN", "cron-secret")
    assert client.post("/api/v1/system/jobs").status_code == 401
    assert client.post("/api/v1/system/jobs",
                       headers={"X-System-Token": "wrong"}).status_code == 401
    ok = client.post("/api/v1/system/jobs", headers={"X-System-Token": "cron-secret"})
    assert ok.status_code == 200
    assert "escalated" in ok.json() and "notifications" in ok.json()


# ---------------------------------------------------------------------------
# Intake budget and derived fields
# ---------------------------------------------------------------------------
def test_intake_is_rate_limited_per_citizen(client, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "INTAKE_MAX_MESSAGES_PER_HOUR", 3)
    token = citizen_token(client, "9000000444")
    body = {"session_id": "rl", "ui_language": "en", "text": "garbage not collected"}
    codes = [client.post("/api/v1/intake/message", json=body, headers=bearer(token)).status_code
             for _ in range(5)]
    assert codes[:3] == [200, 200, 200]
    assert codes[3] == 429


def test_conversation_details_are_persisted_on_the_grievance(client):
    """sub_category, address_text and language_detected were columns that no
    code path ever wrote — every grievance claimed to be in English."""
    from app.db import SessionLocal, Grievance
    token = citizen_token(client, "9000000555")
    for text in ("குப்பை அள்ளவில்லை", "sathya nagar"):
        r = client.post("/api/v1/intake/message",
                        json={"session_id": "conv", "ui_language": "ta", "text": text},
                        headers=bearer(token))
        assert r.status_code == 200
    draft = r.json()["draft"]

    filed = client.post("/api/v1/grievances", json=file_payload(
        session_id="conv", ui_language="ta", category="garbage", ward="",
        landmark=draft["landmark"], description="குப்பை அள்ளவில்லை"), headers=bearer(token))
    assert filed.status_code == 200

    db = SessionLocal()
    g = db.get(Grievance, filed.json()["id"])
    assert g.language_detected == "ta"          # not the default "en"
    assert g.address_text == "sathya nagar"     # the words the citizen actually typed
    db.close()


def test_intake_session_survives_a_process_restart():
    """A citizen mid-complaint must not lose their turn to a restart or a
    request landing on a different worker."""
    s = fresh("s-restart")
    ie.step(s, "garbage not collected")
    ie._SESSIONS.clear()                    # simulate a fresh process
    revived = ie.get_session("s-restart", "en")
    assert revived.acc.category == "garbage"
    assert revived.acc.description_clean == "garbage not collected"
    r = ie.step(revived, "in Gandhipuram")
    assert r["mode"] == "confirm"
