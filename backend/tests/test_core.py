"""Core guarantees, all with the LLM in mock mode (no network)."""
import os, sys, pathlib
os.environ["LLM_MODE"] = "mock"
os.environ["DB_URL"] = "sqlite:///./test_nk.db"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest
from app import intake as ie
from app.config import QUESTION_BUDGET


@pytest.fixture(autouse=True)
def clean_db():
    from app.db import Base, engine, init_db
    Base.metadata.drop_all(bind=engine)
    init_db()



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
    from app.db import SessionLocal, init_db
    from app import governance as gov
    init_db()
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
    from app.db import SessionLocal, Officer, init_db
    from app import governance as gov
    init_db()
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
    r2 = ie.step(s, "kuniyamuthur")
    assert r2["mode"] == "confirm"
    assert s.acc.category == "garbage"
    # Ensure description was NOT overwritten by the location!
    assert s.acc.description_clean == "garbage not collected"
    # Ensure address_text was extracted
    assert s.acc.address_text == "kuniyamuthur"
    assert r2["draft"]["landmark"] == "kuniyamuthur"

