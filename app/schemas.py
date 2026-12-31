"""Data contracts shared by every module. Names may be extended but not removed."""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field as PField, model_validator


class Sensitivity(StrEnum):
    USER_ENTERS = "user_enters"
    USER_DECIDES = "user_decides"
    USER_APPROVES = "user_approves"
    NORMAL = "normal"


class State(StrEnum):
    CONFIRMING_JOB = "confirming_job"
    READING = "reading"
    FILLING = "filling"
    VERIFYING = "verifying"
    WAITING_FOR_USER = "waiting_for_user"
    USER_CONTROL = "user_control"
    ADVANCING = "advancing"
    REVIEWING = "reviewing"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    SUBMIT_UNCLEAR = "submit_unclear"
    PAUSED = "paused"
    STOPPED = "stopped"


Kind = Literal[
    "text", "long_text", "select", "combobox", "radio", "checkbox", "date", "file", "unknown"
]
LabelSource = Literal[
    "label_element", "aria_labelledby", "aria_label", "title",
    "placeholder", "nearby_text", "screenshot", "none",
]
PageType = Literal["single", "step", "review", "sign_in", "confirmation", "unknown"]
Status = Literal["verified", "confirmed_by_user", "failed", "could_not_confirm", "skipped"]
AnsweredBy = Literal["profile", "user", "draft_approved", "site_prefill"]
Action = Literal["fill", "advance", "submit"]


class Strict(BaseModel):
    """Rejects unknown keys, so extra instructions in model output fail validation."""

    # Pydantic puts the rejected input in its error text, which could reach a log.
    model_config = ConfigDict(
        extra="forbid", validate_assignment=True, hide_input_in_errors=True
    )


class Field(Strict):
    field_id: str
    page_id: str
    frame_path: list[int] = []
    section: str = ""
    section_index: int = 0
    label: str = ""
    label_source: LabelSource = "none"
    autocomplete: str = ""
    kind: Kind = "unknown"
    options: list[str] = []
    required: bool = False
    disabled: bool = False
    max_length: int | None = None
    accept: str = ""  # a file input's own list of types
    current_value: str | None = None
    is_empty: bool = True
    help_text: str = ""
    error_text: str | None = None
    locator: str = PField(default="", repr=False)
    sensitivity: Sensitivity = Sensitivity.NORMAL
    sensitivity_reason: str = ""

    @model_validator(mode="after")
    def _no_value_for_user_enters(self):
        if self.sensitivity == Sensitivity.USER_ENTERS and (
            self.current_value is not None or self.error_text is not None
        ):
            raise ValueError("a user_enters field cannot hold a value or error text")
        return self


class Match(Strict):
    field_id: str
    profile_key: str | None
    confidence: float = PField(ge=0, le=1)
    suggested_sensitivity: Sensitivity = Sensitivity.NORMAL


class ControlLabel(Strict):
    field_id: str
    label: str
    confidence: float = PField(ge=0, le=1)


class Claim(Strict):
    text: str
    source_key: str | None = None


class Draft(Strict):
    field_id: str
    text: str
    claims: list[Claim] = []


class ApprovalToken(Strict):
    token_id: str
    run_id: str
    action: Action
    target: str
    page_fingerprint: str
    answers_hash: str | None = None
    expires_at: datetime
    used: bool = False


class Result(Strict):
    field_id: str
    status: Status
    evidence: list[str] = []
    attempts: int = 1
    answered_by: AnsweredBy | None = None


class RunState(Strict):
    run_id: str
    url: str
    confirmed_domains: list[str] = []
    company: str = ""
    job_title: str = ""
    state: State = State.CONFIRMING_JOB
    resume_state: State | None = None
    wait_reason: str | None = None
    page_index: int = 0
    verified_pages: list[int] = []
    submit_pressed: bool = False
