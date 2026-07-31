"""Tamil Nadu administrative directory: district → ULB → ward.

The pilot ran on a single flat ward list, which is fine for one corporation and
wrong for a state. A grievance filed anywhere in Tamil Nadu has to carry the
district and the urban local body that owns it, because that is the unit the
Collector, the Commissionerate of Municipal Administration and the CM Cell
actually supervise — "Ward 42" is meaningless without knowing whose Ward 42.

Ward-level data is onboarded per ULB. A ULB with no ward list yet still works:
its citizens file against a landmark and the grievance routes to the ULB's
department head instead of a ward officer. Nobody is turned away because their
town has not been mapped.

This module deliberately has no dependencies (not even on config) so it can be
imported from anywhere, including config itself.
"""
from __future__ import annotations
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# The 38 districts of Tamil Nadu.
# ---------------------------------------------------------------------------
DISTRICTS: list[str] = [
    "Ariyalur", "Chengalpattu", "Chennai", "Coimbatore", "Cuddalore",
    "Dharmapuri", "Dindigul", "Erode", "Kallakurichi", "Kancheepuram",
    "Kanniyakumari", "Karur", "Krishnagiri", "Madurai", "Mayiladuthurai",
    "Nagapattinam", "Namakkal", "Nilgiris", "Perambalur", "Pudukkottai",
    "Ramanathapuram", "Ranipet", "Salem", "Sivaganga", "Tenkasi",
    "Thanjavur", "Theni", "Thoothukudi", "Tiruchirappalli", "Tirunelveli",
    "Tirupathur", "Tiruppur", "Tiruvallur", "Tiruvannamalai", "Tiruvarur",
    "Vellore", "Viluppuram", "Virudhunagar",
]


@dataclass(frozen=True)
class ULB:
    """An urban local body — the authority that owns the grievance."""
    code: str        # short code used in grievance ids, e.g. "CBE"
    name: str
    name_ta: str
    district: str
    kind: str        # corporation | municipality


# The 21 municipal corporations of Tamil Nadu. Municipalities and town
# panchayats are onboarded the same way — append a row and (optionally) a ward
# list; no business logic changes.
ULBS: list[ULB] = [
    ULB("MAA", "Greater Chennai",   "சென்னை",          "Chennai",          "corporation"),
    ULB("CBE", "Coimbatore",        "கோயம்புத்தூர்",     "Coimbatore",       "corporation"),
    ULB("MDU", "Madurai",           "மதுரை",           "Madurai",          "corporation"),
    ULB("TRY", "Tiruchirappalli",   "திருச்சிராப்பள்ளி", "Tiruchirappalli",  "corporation"),
    ULB("SLM", "Salem",             "சேலம்",           "Salem",            "corporation"),
    ULB("TNV", "Tirunelveli",       "திருநெல்வேலி",     "Tirunelveli",      "corporation"),
    ULB("TUP", "Tiruppur",          "திருப்பூர்",        "Tiruppur",         "corporation"),
    ULB("ERD", "Erode",             "ஈரோடு",           "Erode",            "corporation"),
    ULB("VLR", "Vellore",           "வேலூர்",          "Vellore",          "corporation"),
    ULB("TUT", "Thoothukudi",       "தூத்துக்குடி",      "Thoothukudi",      "corporation"),
    ULB("TNJ", "Thanjavur",         "தஞ்சாவூர்",        "Thanjavur",        "corporation"),
    ULB("DGL", "Dindigul",          "திண்டுக்கல்",       "Dindigul",         "corporation"),
    ULB("HSR", "Hosur",             "ஓசூர்",           "Krishnagiri",      "corporation"),
    ULB("NGC", "Nagercoil",         "நாகர்கோவில்",      "Kanniyakumari",    "corporation"),
    ULB("AVD", "Avadi",             "ஆவடி",            "Tiruvallur",       "corporation"),
    ULB("TBM", "Tambaram",          "தாம்பரம்",         "Chengalpattu",     "corporation"),
    ULB("KPM", "Kancheepuram",      "காஞ்சிபுரம்",       "Kancheepuram",     "corporation"),
    ULB("KRR", "Karur",             "கரூர்",           "Karur",            "corporation"),
    ULB("CUD", "Cuddalore",         "கடலூர்",          "Cuddalore",        "corporation"),
    ULB("SVK", "Sivakasi",          "சிவகாசி",         "Virudhunagar",     "corporation"),
    ULB("KMB", "Kumbakonam",        "கும்பகோணம்",       "Thanjavur",        "corporation"),
]

_ULB_BY_CODE: dict[str, ULB] = {u.code: u for u in ULBS}

# Sentinel offered in every ULB's ward list so a citizen whose area is not yet
# mapped can still file. Governance treats it as "ward unknown".
UNLISTED_WARD = "Other / Not Listed"

# ---------------------------------------------------------------------------
# Ward lists, per ULB. Coimbatore is the pilot and is mapped zone-wise; the
# other ULBs are live with landmark-based intake until their wards are loaded.
# ---------------------------------------------------------------------------
_WARDS: dict[str, list[str]] = {
    "CBE": [
        "Gandhipuram (Ward 42)",
        "R.S. Puram (Ward 55)",
        "Peelamedu (Ward 71)",
        "Saibaba Colony (Ward 49)",
        "Singanallur (Ward 89)",
        "Ukkadam (Ward 20)",
        # Coimbatore zone-wise wards
        "Thudiyalur (Wards 1, 2)",
        "Saravanampatti (Wards 3, 4)",
        "Keeranatham (Ward 4)",
        "Chinnavedampatti (Ward 27)",
        "Ganapathy (Wards 28, 29)",
        "Sivanandha Colony (Ward 40)",
        "Saibaba Colony (Wards 42, 43)",
        "R.S. Puram (Wards 46, 47)",
        "Town Hall (Ward 80)",
        "Ukkadam (Ward 81)",
        "Selvapuram (Ward 82)",
        "Race Course (Ward 83)",
        "Ramanathapuram (Ward 67)",
        "Singanallur (Wards 63, 64)",
        "Peelamedu (Wards 56, 57, 58)",
        "Hope College (Ward 58)",
        "Civil Aerodrome (Ward 59)",
        "Avinashi Road (East Stretch - Wards 60, 61, 62)",
        "Ondipudur (Ward 69)",
        "Podanur (Wards 92, 93)",
        "Sundarapuram (Ward 95)",
        "Kuniyamuthur (Wards 96, 97)",
        "Madukkarai (Ward 100)",
    ],
    "MAA": [
        "Thiruvottiyur (Zone 1)",
        "Manali (Zone 2)",
        "Madhavaram (Zone 3)",
        "Tondiarpet (Zone 4)",
        "Royapuram (Zone 5)",
        "Thiru-Vi-Ka Nagar (Zone 6)",
        "Ambattur (Zone 7)",
        "Anna Nagar (Zone 8)",
        "Teynampet (Zone 9)",
        "Kodambakkam (Zone 10)",
        "Valasaravakkam (Zone 11)",
        "Alandur (Zone 12)",
        "Adyar (Zone 13)",
        "Perungudi (Zone 14)",
        "Sholinganallur (Zone 15)",
    ],
    "MDU": [
        "Thiruparankundram (Zone 1)",
        "Madurai North (Zone 2)",
        "Madurai South (Zone 3)",
        "Anna Nagar (Zone 4)",
        "Sellur (Zone 5)",
    ],
    "TRY": [
        "Srirangam (Zone 1)",
        "Ariyamangalam (Zone 2)",
        "Golden Rock (Zone 3)",
        "Abishekapuram (Zone 4)",
        "Ponmalai (Zone 5)",
    ],
}
# The trailing sentinel is appended by wards_for() so it can never be forgotten
# when a new ULB is onboarded.


def districts() -> list[str]:
    return list(DISTRICTS)


def ulb(code: str) -> ULB | None:
    return _ULB_BY_CODE.get((code or "").upper())


def ulbs_in(district: str) -> list[ULB]:
    return [u for u in ULBS if u.district.lower() == (district or "").lower()]


def district_of(code: str) -> str | None:
    u = ulb(code)
    return u.district if u else None


def wards_for(code: str) -> list[str]:
    """Ward list for a ULB, always ending in the 'not listed' sentinel."""
    return [*_WARDS.get((code or "").upper(), []), UNLISTED_WARD]


def is_unlisted(ward: str | None) -> bool:
    return not ward or "not listed" in ward.lower()


def match_ward(text: str, code: str) -> str | None:
    """Find a ward of `code` whose area name appears in free text.

    Longest area name first, so 'R.S. Puram (Wards 46, 47)' is preferred over a
    shorter name that happens to be a substring of the same line.
    """
    tl = (text or "").lower()
    best: tuple[int, str] | None = None
    for w in wards_for(code):
        if w == UNLISTED_WARD:
            continue
        area = w.split(" (")[0].lower()
        if area and area in tl and (best is None or len(area) > best[0]):
            best = (len(area), w)
    return best[1] if best else None


def resolve_area(text: str, default_code: str) -> tuple[str, str | None]:
    """Map free text to (ulb_code, ward).

    Tries the deployment's own ULB first — the overwhelmingly common case — then
    every other ULB by name, so a citizen who writes "Anna Nagar, Madurai" is not
    filed against the Coimbatore corporation.
    """
    default_code = (default_code or "").upper()
    ward = match_ward(text, default_code)
    if ward:
        return default_code, ward

    tl = (text or "").lower()
    for u in ULBS:
        if u.name.lower() in tl or u.name_ta in (text or ""):
            return u.code, match_ward(text, u.code)
    return default_code, None
