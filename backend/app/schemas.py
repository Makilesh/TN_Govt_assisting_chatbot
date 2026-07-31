"""Pydantic v2 schemas. IntakeResult is passed to Gemini as `response_format`
so extraction is schema-guaranteed, and is also the contract the intake engine
and API speak."""
from __future__ import annotations
from enum import Enum
from typing import Optional, Literal
from pydantic import BaseModel, Field


class Category(str, Enum):
    streetlight = "streetlight"
    garbage = "garbage"
    water_supply = "water_supply"
    drainage = "drainage"
    sewage = "sewage"
    road = "road"
    other = "other"


class Severity(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"


SlotState = Literal["filled", "missing", "ambiguous"]


class Location(BaseModel):
    ward: Optional[str] = None
    landmark: Optional[str] = None
    address_text: Optional[str] = None


class Extraction(BaseModel):
    category: Optional[Category] = None
    sub_category: Optional[str] = None
    description_clean: Optional[str] = None
    location: Location = Field(default_factory=Location)
    severity: Optional[Severity] = None
    language_detected: Literal["ta", "ta-latin", "en", "mixed"] = "en"


class RequiredStatus(BaseModel):
    category: SlotState = "missing"
    location: SlotState = "missing"
    description: SlotState = "missing"


class IntakeResult(BaseModel):
    """Exact shape Gemini must return (response_format) and the engine consumes."""
    assistant_message: str
    extraction: Extraction = Field(default_factory=Extraction)
    required_status: RequiredStatus = Field(default_factory=RequiredStatus)
    sensitivity_hint: Literal["normal", "sensitive"] = "normal"
    action: Literal["ask", "ready_to_file"] = "ask"


# ---- API request/response models ----
class IntakeMessageIn(BaseModel):
    session_id: str
    ui_language: Literal["ta", "en"] = "en"
    text: str
    gps: Optional[dict] = None


class ConfirmIn(BaseModel):
    session_id: str
    ui_language: Literal["ta", "en"] = "en"
    # NOTE: reporter_phone is accepted for backwards compatibility with older
    # clients and then IGNORED. The reporter is whoever holds the verified
    # session token — a body field would let anyone file in anyone's name.
    reporter_phone: Optional[str] = None
    category: Category
    ward: Optional[str] = None
    landmark: Optional[str] = None
    description: str = Field(min_length=1, max_length=4000)
    severity: Severity = Severity.medium
    ulb_code: Optional[str] = None
    gps: Optional[dict] = None
    add_support_to: Optional[str] = None  # existing grievance id when co-reporting
    bypass_dedup: Optional[bool] = False
    consent_given: bool = True           # DPDP Act 2023 — explicit, per filing
    idempotency_key: Optional[str] = Field(default=None, max_length=80)


class OtpIn(BaseModel):
    phone: str = Field(min_length=6, max_length=20)


class OtpVerifyIn(BaseModel):
    phone: str = Field(min_length=6, max_length=20)
    code: str = Field(min_length=4, max_length=10)


class OfficerLoginIn(BaseModel):
    officer_id: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class FeedbackIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: str = Field(default="", max_length=2000)


class AdminUpdateIn(BaseModel):
    status: Optional[str] = None
    officer_id: Optional[str] = None
    note: Optional[str] = Field(default=None, max_length=2000)
