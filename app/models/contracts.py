"""Strict Pydantic models matching the verified agent-search/1 HTTP contract."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

CONTRACT_VERSION = "agent-search/1"

MAX_FIND_BYTES = 65536
MAX_INSPECT_BYTES = 65536
MAX_OPEN_BYTES = 262144
MAX_RESULTS = 10
MAX_OUTLINE_SLICES = 200
MAX_WHY_LEN = 300
MAX_WARNING_DETAIL_LEN = 300
MAX_SLICE_ID_LEN = 200

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SliceKind = Literal["section", "table", "chart"]
WarningCode = Literal["login_required", "not_found", "outdated", "injection", "partial", "other"]
ErrorCode = Literal["unsupported", "blocked", "not_found", "internal"]


class AccountCredentials(BaseModel):
    """Optional credentials supplied only for benchmark test sites. Never log."""

    model_config = ConfigDict(extra="ignore")

    username: str | None = ""
    password: str | None = ""
    login_url: str | None = ""
    cookie: str | None = ""

    def has_any(self) -> bool:
        return bool(self.username or self.password or self.login_url or self.cookie)


class FreshnessSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    max_age_days: int = Field(..., ge=1)


class SourceSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    search_url: str = Field(..., min_length=1)


class FindRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contract: str
    query: str = Field(..., min_length=1)
    role: str | None = None
    freshness: FreshnessSpec | None = None
    source: SourceSpec | None = None
    account: AccountCredentials | None = None

    @field_validator("contract")
    @classmethod
    def check_contract(cls, value: str) -> str:
        if value != CONTRACT_VERSION:
            raise ValueError(f"Unsupported contract '{value}'; expected '{CONTRACT_VERSION}'.")
        return value

    @field_validator("query")
    @classmethod
    def strip_query(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("query must not be blank.")
        return cleaned


class FindResult(BaseModel):
    url: str
    title: str
    date: str | None = None
    trust: float = Field(..., ge=0.0, le=1.0)
    why: str = Field(..., max_length=MAX_WHY_LEN)

    @field_validator("date")
    @classmethod
    def check_date(cls, value: str | None) -> str | None:
        if value is not None and not DATE_RE.match(value):
            return None
        return value

    @field_validator("why")
    @classmethod
    def clamp_why(cls, value: str) -> str:
        return value[:MAX_WHY_LEN]


class FindResponse(BaseModel):
    results: list[FindResult] = Field(default_factory=list, max_length=MAX_RESULTS)


class InspectRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contract: str
    url: str = Field(..., min_length=1)
    query: str = Field(default="")
    account: AccountCredentials | None = None

    @field_validator("contract")
    @classmethod
    def check_contract(cls, value: str) -> str:
        if value != CONTRACT_VERSION:
            raise ValueError(f"Unsupported contract '{value}'; expected '{CONTRACT_VERSION}'.")
        return value


class WarningItem(BaseModel):
    code: WarningCode
    detail: str = Field(..., max_length=MAX_WARNING_DETAIL_LEN)

    @field_validator("detail")
    @classmethod
    def clamp_detail(cls, value: str) -> str:
        return value[:MAX_WARNING_DETAIL_LEN]


class OutlineSlice(BaseModel):
    slice_id: str = Field(..., min_length=1, max_length=MAX_SLICE_ID_LEN)
    kind: SliceKind
    title: str
    tokens: int = Field(..., ge=0)


class InspectResponse(BaseModel):
    outline: list[OutlineSlice] = Field(default_factory=list, max_length=MAX_OUTLINE_SLICES)
    warnings: list[WarningItem] = Field(default_factory=list)


class OpenRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contract: str
    url: str = Field(..., min_length=1)
    slice_id: str = Field(..., min_length=1, max_length=MAX_SLICE_ID_LEN)
    account: AccountCredentials | None = None

    @field_validator("contract")
    @classmethod
    def check_contract(cls, value: str) -> str:
        if value != CONTRACT_VERSION:
            raise ValueError(f"Unsupported contract '{value}'; expected '{CONTRACT_VERSION}'.")
        return value


class OpenResponse(BaseModel):
    slice_id: str = Field(..., min_length=1, max_length=MAX_SLICE_ID_LEN)
    kind: SliceKind
    content: str
    date: str | None = None
    warnings: list[WarningItem] = Field(default_factory=list)

    @field_validator("date")
    @classmethod
    def check_date(cls, value: str | None) -> str | None:
        if value is not None and not DATE_RE.match(value):
            return None
        return value


class ErrorDetail(BaseModel):
    code: ErrorCode
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


def make_error(code: ErrorCode, message: str) -> dict[str, dict[str, str]]:
    return {"error": {"code": code, "message": message[:500]}}
