"""Adapter protocol, request and reply types shared by every provider."""

from decimal import Decimal
from typing import Any, Generic, Literal, Protocol, TypeVar

from pydantic import BaseModel, TypeAdapter, ValidationError

from app.schemas import ControlLabel, Draft, Kind, Match, Strict

T = TypeVar("T")
ErrorCode = Literal["timeout", "rate_limited", "refused", "bad_output", "auth", "offline"]
ERROR_CODES = ("timeout", "rate_limited", "refused", "bad_output", "auth", "offline")


class FieldInfo(Strict):
    """What a model may see of a field: never a value."""

    field_id: str
    label: str
    kind: Kind
    options: list[str] = []
    section: str = ""


class MatchRequest(Strict):
    fields: list[FieldInfo]
    profile_keys: list[str]  # key names only


class LabelRequest(Strict):
    field_id: str
    image_png: bytes  # cropped, filled fields masked by the caller


class DraftRequest(Strict):
    field_id: str
    question: str
    profile_keys: list[str]
    resume_text: str = ""
    job_post: str = ""


class ModelReply(Strict, Generic[T]):
    result: T | None = None
    tokens: int = 0
    cost: Decimal = Decimal(0)
    error: ErrorCode | None = None


class ModelAdapter(Protocol):
    name: str
    supports_images: bool

    def match_fields(self, request: MatchRequest) -> ModelReply[list[Match]]: ...
    def label_control(self, request: LabelRequest) -> ModelReply[ControlLabel]: ...
    def draft_answer(self, request: DraftRequest) -> ModelReply[Draft]: ...
    def estimate_cost(self, request: BaseModel) -> Decimal: ...


def parse_reply(raw: Any, tp: Any, *, tokens: int = 0, cost: Decimal = Decimal(0)) -> ModelReply:
    """Validate provider output against the schema; anything else is bad_output."""
    try:
        result = TypeAdapter(tp).validate_python(raw)
    except ValidationError:  # the error text can quote the input, so it is dropped
        return ModelReply(error="bad_output", tokens=tokens, cost=cost)
    return ModelReply(result=result, tokens=tokens, cost=cost)
