"""Seed officers (one per role) and demo grievances that make every governance
feature visible in a 90-second demo.

Officer accounts now carry a password. In demo mode they all get the same
well-known one so the console is walk-up usable; with DEMO_MODE off, each
account is created with a random password that is printed once and never
recoverable — which is the behaviour a real onboarding needs.
"""
from __future__ import annotations
import datetime as dt
import secrets
from .db import SessionLocal, Officer, Grievance, init_db, now
from . import auth, config, governance as gov

DEMO_PASSWORD = "demo1234"


def _password() -> tuple[str, str]:
    plain = DEMO_PASSWORD if config.DEMO_MODE else secrets.token_urlsafe(12)
    return plain, auth.hash_password(plain)


def run():
    init_db()
    db = SessionLocal()
    if db.query(Officer).count() > 0:
        db.close(); return "already-seeded"

    district = config.DEFAULT_DISTRICT
    specs = [
        ("OFF-WARD42", "R. Anitha", "ward_officer", "Street Lighting Wing", district, "Gandhipuram (Ward 42)"),
        ("OFF-WARD55", "K. Murugan", "ward_officer", "Solid Waste Management", district, "R.S. Puram (Ward 55)"),
        ("OFF-SWM", "S. Devi", "dept_head", "Solid Waste Management", district, None),
        ("OFF-CMSR", "P. Rajan", "commissioner", None, district, None),
        ("OFF-COLL", "Dr. Meena IAS", "collector", None, district, None),
        ("OFF-CMCELL", "CM Cell Desk", "cm_cell", None, None, None),   # statewide
        ("OFF-AUDIT", "Vigilance Audit", "auditor", None, None, None),  # statewide, read-only
    ]
    issued = []
    for oid, name, role, dept, dist, ward in specs:
        plain, hashed = _password()
        db.add(Officer(id=oid, name=name, role=role, department=dept,
                       district=dist, ward=ward, password_hash=hashed, active=True))
        issued.append((oid, role, plain))
    db.commit()

    # 1) Open streetlight in Gandhipuram → triggers the LIVE de-dup flow in the demo.
    gov.file_grievance(db, reporter_phone="9000000001", ui_language="ta",
                       category="streetlight", ward="Gandhipuram (Ward 42)", landmark="near bus stop",
                       description_raw="தெருவிளக்கு 3 நாட்களாக எரியவில்லை",
                       description_clean="Streetlight not working for 3 days", severity="high",
                       sensitivity="normal", language_detected="ta")

    # 2) Garbage in R.S.Puram, back-dated so it is ALREADY breaching SLA → escalation demo.
    g2 = gov.file_grievance(db, reporter_phone="9000000002", ui_language="en",
                            category="garbage", ward="R.S. Puram (Ward 55)", landmark="4th cross",
                            description_raw="Garbage not collected for a week",
                            description_clean="Garbage uncollected for a week", severity="medium",
                            sensitivity="normal")
    g2.created_at = now() - dt.timedelta(days=6)
    g2.sla_due_at = now() - dt.timedelta(days=4)
    db.commit()

    # 3) A SENSITIVE grievance (alleges an official took a bribe) → restricted + routed to collector.
    gov.file_grievance(db, reporter_phone="9000000003", ui_language="en",
                       category="water_supply", ward="Ukkadam (Ward 20)", landmark=None,
                       description_raw="The water officer demanded money to fix our supply line",
                       description_clean="Alleged bribe demand by water officer", severity="high",
                       sensitivity="sensitive")

    db.close()
    if config.DEMO_MODE:
        return f"seeded (demo officer password for every account: {DEMO_PASSWORD})"
    lines = "\n".join(f"  {oid:12} {role:12} {pw}" for oid, role, pw in issued)
    return "seeded — record these passwords now, they are not stored:\n" + lines


if __name__ == "__main__":
    print(run())
