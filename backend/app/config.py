"""Central configuration: settings, the pilot-city directory, and the Gemini pool.

Everything a deployment would change lives here or in env vars — no city data or
model limits are hardcoded inside business logic.
"""
from __future__ import annotations
import os, secrets, warnings
from dataclasses import dataclass, field
from dotenv import load_dotenv

load_dotenv()


def _flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


# ----------------------------------------------------------------------------
# Runtime settings (env-overridable)
# ----------------------------------------------------------------------------
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
# When no key is present we run in deterministic MOCK mode so the app is fully
# demoable without credentials. Set a real key to use the live Gemini pool.
LLM_MODE = os.getenv("LLM_MODE", "auto")  # auto | mock | live
DB_URL = os.getenv("DB_URL", "sqlite:///./nagar_kuraiteer.db")
QUESTION_BUDGET = int(os.getenv("QUESTION_BUDGET", "3"))
MOCK_OTP = os.getenv("MOCK_OTP", "123456")

# The deployment's home district / ULB. A statewide rollout runs one process per
# state and stamps every grievance with its own district+ULB (see directory.py);
# these are only the defaults used when the citizen's area cannot be resolved.
CITY_NAME = os.getenv("CITY_NAME", "Coimbatore")
CITY_CODE = os.getenv("CITY_CODE", "CBE")
DEFAULT_DISTRICT = os.getenv("DEFAULT_DISTRICT", "Coimbatore")

# ----------------------------------------------------------------------------
# Security. SECRET_KEY signs citizen/officer session tokens and hashes the
# reporter phone number at rest. It MUST be set in any real deployment — an
# ephemeral key means every restart invalidates live sessions and makes the
# phone-number hashes unjoinable across restarts.
# ----------------------------------------------------------------------------
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if not SECRET_KEY:
    SECRET_KEY = secrets.token_urlsafe(48)
    warnings.warn(
        "SECRET_KEY is not set — generated an ephemeral one. Sessions will not "
        "survive a restart and will not work across multiple workers. Set "
        "SECRET_KEY in the environment before deploying.",
        RuntimeWarning, stacklevel=2,
    )

# DEMO_MODE relaxes exactly two things, both of which must be off in production:
#   * /auth/request-otp echoes the OTP back in the response,
#   * seeded officers get well-known demo passwords.
DEMO_MODE = _flag("DEMO_MODE", "1")

CITIZEN_TOKEN_TTL_MIN = int(os.getenv("CITIZEN_TOKEN_TTL_MIN", "120"))
OFFICER_TOKEN_TTL_MIN = int(os.getenv("OFFICER_TOKEN_TTL_MIN", "480"))
OTP_TTL_MIN = int(os.getenv("OTP_TTL_MIN", "5"))
OTP_MAX_ATTEMPTS = int(os.getenv("OTP_MAX_ATTEMPTS", "5"))
# Per-phone OTP send throttle: at most N requests per window.
OTP_MAX_SENDS = int(os.getenv("OTP_MAX_SENDS", "5"))
OTP_SEND_WINDOW_MIN = int(os.getenv("OTP_SEND_WINDOW_MIN", "15"))

# Browser origins allowed to call the API. Comma-separated; "*" only for demo.
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]

# ----------------------------------------------------------------------------
# Citizen notifications
# ----------------------------------------------------------------------------
# The citizen is told "you will receive SMS updates", so something has to send
# them. Delivery goes through an outbox so a gateway outage is a retry, not a
# lost promise. NOTIFY_SENDER selects the adapter: "console" writes to the log
# (demo/dev), "none" disables sending, and a real gateway registers its own.
NOTIFY_ENABLED = _flag("NOTIFY_ENABLED", "1")
NOTIFY_SENDER = os.getenv("NOTIFY_SENDER", "console").strip().lower()
NOTIFY_MAX_ATTEMPTS = int(os.getenv("NOTIFY_MAX_ATTEMPTS", "3"))

# Shared secret for the unattended maintenance endpoint (escalation, retention,
# notification flush) that a cron job calls. Empty disables the endpoint — a
# scheduler has no human to sign in, so it must not reuse an officer login.
SYSTEM_TOKEN = os.getenv("SYSTEM_TOKEN", "").strip()

# Per-citizen ceiling on intake turns. Every turn is an LLM call billed to the
# state; a verified citizen should still not be able to run up the bill.
INTAKE_MAX_MESSAGES_PER_HOUR = int(os.getenv("INTAKE_MAX_MESSAGES_PER_HOUR", "60"))

# ----------------------------------------------------------------------------
# Retention / data protection (DPDP Act 2023)
# ----------------------------------------------------------------------------
# Closed grievances keep their record forever (government record), but the
# personal identifier is erasable after this many days — see governance.purge_pii.
PII_RETENTION_DAYS = int(os.getenv("PII_RETENTION_DAYS", "365"))

# ----------------------------------------------------------------------------
# Intake session / dedup tuning
# ----------------------------------------------------------------------------
SESSION_TTL_MIN = int(os.getenv("SESSION_TTL_MIN", "60"))
# A grievance only shadows a new one if it was filed within this many days.
# Without a window, one open streetlight ticket blocks that ward forever.
DEDUP_WINDOW_DAYS = int(os.getenv("DEDUP_WINDOW_DAYS", "14"))

# ----------------------------------------------------------------------------
# SLA calendar. Tamil Nadu government offices work Mon-Sat; SLA clocks must not
# burn down on a Sunday or a declared holiday, otherwise Pongal week manufactures
# a wave of false breaches that the escalation ladder then acts on.
# ----------------------------------------------------------------------------
SLA_WORKING_DAYS_ONLY = _flag("SLA_WORKING_DAYS_ONLY", "1")
SLA_WEEKLY_OFF = {6}  # Python weekday(): 6 = Sunday
# Fixed-date TN public holidays (MM-DD). Movable feasts (Deepavali, Bakrid,
# Ramzan, Ayudha Pooja) shift each year and are appended via SLA_EXTRA_HOLIDAYS
# as full YYYY-MM-DD dates when the state gazette publishes them.
SLA_FIXED_HOLIDAYS = {
    "01-01",  # New Year
    "01-14", "01-15", "01-16", "01-17",  # Pongal / Thiruvalluvar / Uzhavar Thirunal
    "01-26",  # Republic Day
    "04-14",  # Tamil New Year / Ambedkar Jayanti
    "05-01",  # May Day
    "08-15",  # Independence Day
    "10-02",  # Gandhi Jayanti
    "12-25",  # Christmas
}
SLA_EXTRA_HOLIDAYS = {
    d.strip() for d in os.getenv("SLA_EXTRA_HOLIDAYS", "").split(",") if d.strip()
}
# High-severity grievances (live wire, open manhole, sewage overflow) get a
# shortened clock — a 7-day road SLA is the wrong promise for a danger report.
SLA_HIGH_SEVERITY_FACTOR = float(os.getenv("SLA_HIGH_SEVERITY_FACTOR", "0.5"))


def llm_is_live() -> bool:
    if LLM_MODE == "mock":
        return False
    if LLM_MODE == "live":
        return True
    return bool(GEMINI_API_KEY)  # auto


# ----------------------------------------------------------------------------
# Gemini pool — real limits read off the project's AI Studio rate-limit page.
# rpm / tpm are per-minute; rpd is per-day. order = priority within a group.
# ----------------------------------------------------------------------------
@dataclass
class ModelCfg:
    name: str          # litellm model string (gemini/<id>)
    group: str         # "intake" (everyday) or "reason" (hard/sensitive)
    order: int         # lower = tried first
    rpm: int
    tpm: int
    rpd: int


GEMINI_POOL: list[ModelCfg] = [
    # Workhorse: highest daily budget by far — carries ordinary intake traffic.
    ModelCfg("gemini/gemini-3.1-flash-lite", "intake", 1, rpm=15, tpm=250_000, rpd=500),
    ModelCfg("gemini/gemini-2.5-flash-lite", "intake", 2, rpm=10, tpm=250_000, rpd=20),
    ModelCfg("gemini/gemini-2.5-flash",      "intake", 3, rpm=5,  tpm=250_000, rpd=20),
    # Reason tier: strongest models, used only for hard / sensitive turns.
    # Small daily budget is fine because these calls are rare.
    ModelCfg("gemini/gemini-3.5-flash",      "reason", 1, rpm=5,  tpm=250_000, rpd=20),
    ModelCfg("gemini/gemini-3-flash",        "reason", 2, rpm=5,  tpm=250_000, rpd=20),
]

# ----------------------------------------------------------------------------
# Category -> department + SLA, escalation ladder, sensitivity vocabulary.
# The ward/ULB/district directory lives in directory.py.
# ----------------------------------------------------------------------------
CATEGORIES = {
    "streetlight":  {"ta": "தெருவிளக்கு",        "en": "Streetlight",        "dept": "Street Lighting Wing",       "sla_days": 3},
    "garbage":      {"ta": "குப்பை / கழிவு",     "en": "Garbage / Solid Waste","dept": "Solid Waste Management",     "sla_days": 2},
    "water_supply": {"ta": "குடிநீர்",           "en": "Water Supply",        "dept": "Water Supply Wing",          "sla_days": 2},
    "drainage":     {"ta": "மழைநீர் வடிகால்",    "en": "Storm Water Drain",   "dept": "Storm Water Drain Wing",     "sla_days": 4},
    "sewage":       {"ta": "கழிவுநீர் / சாக்கடை","en": "Sewage",              "dept": "Underground Sewerage Wing",  "sla_days": 2},
    "road":         {"ta": "சாலை / பள்ளம்",      "en": "Road / Pothole",      "dept": "Roads Wing",                 "sla_days": 7},
    "other":        {"ta": "மற்றவை",             "en": "Other",               "dept": "Public Grievance Cell",      "sla_days": 5},
}

# Escalation ladder — each level is a role that owns the grievance if the
# previous level breaches SLA. Roles map to Officer.role in the DB.
ESCALATION_LADDER = ["ward_officer", "dept_head", "commissioner", "collector", "cm_cell"]

# Roles cleared to see a sensitive grievance (which typically names an official).
SENSITIVE_CLEARED_ROLES = ("collector", "cm_cell", "auditor")

# Roles that may only read — never mutate a grievance.
READ_ONLY_ROLES = ("auditor",)

# Topics that make a grievance sensitive -> restricted visibility + special routing.
SENSITIVE_KEYWORDS = [
    # English / Tanglish
    "bribe", "corrupt", "corruption", "harass", "molest", "assault", "threat",
    "safety", "unsafe", "women", "girl", "caste", "official took", "officer took",
    "engineer took", "demanded money", "money for", "kickback",
    # Tamil
    "லஞ்சம்", "ஊழல்", "மிரட்டல்", "தாக்குதல்", "பாதுகாப்பு", "பெண்", "சாதி", "பணம் கேட்டார்",
]

# Backwards-compatible alias: the pilot ULB's ward list. Anything statewide
# should go through directory.wards_for(ulb) instead.
from .directory import wards_for as _wards_for  # noqa: E402

WARDS = _wards_for(CITY_CODE)
