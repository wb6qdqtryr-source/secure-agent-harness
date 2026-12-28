from __future__ import annotations

import hashlib
import re
from typing import Literal
from uuid import UUID, uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", validate_assignment=True, hide_input_in_errors=True
    )
    schema_version: Literal[1] = 1


class ReadArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, hide_input_in_errors=True
    )
    path: str = Field(min_length=1, max_length=512)

    @field_validator("path")
    @classmethod
    def safe_relative(cls, value: str) -> str:
        parts = value.split("/")
        if len(parts) > 16 or any(
            not re.fullmatch(r"[\w-][\w. -]{0,119}", part) or part.endswith((" ", "."))
            for part in parts
        ):
            raise ValueError("invalid workspace path")
        return value


class WriteArgs(ReadArgs):
    content: str = Field(max_length=8192)


TOOLS = {"read_workspace_file": ReadArgs, "write_workspace_file": WriteArgs}
TOOL_VERSION = "1"
POLICY_VERSION = "1"


def digest(name: str, args: ReadArgs) -> str:
    return hashlib.sha256((name + args.model_dump_json()).encode()).hexdigest()


RETRIES = {"transient": 2, "rate": 2, "format": 1, "read": 1}


class RunBudget(Model):
    steps: int = Field(default=0, ge=0, le=12)
    retries: dict[Literal["transient", "rate", "format", "read"], int] = Field(
        default_factory=dict
    )
    remaining_ms: int = Field(default=120000, ge=0, le=120000)
    checkpoint: AwareDatetime
    deadline: AwareDatetime
    last_action: str | None = None
    evidence: str | None = None
    repeats: int = Field(default=0, ge=0)

    @field_validator("retries")
    @classmethod
    def within_limit(cls, retries):
        if sum(retries.values()) > 4 or any(
            not 0 <= v <= RETRIES[k] for k, v in retries.items()
        ):
            raise ValueError("invalid retry budget")
        return retries

    @property
    def total_retries(self) -> int:
        return sum(self.retries.values())


class ToolCall(Model):
    id: UUID = Field(default_factory=uuid4)
    session_id: UUID
    run_id: UUID
    step: int = Field(ge=1, le=12)
    name: Literal["read_workspace_file", "write_workspace_file"]
    tool_version: str = TOOL_VERSION
    risk: Literal["read", "danger_write"]
    args: WriteArgs | ReadArgs
    args_digest: str
    status: Literal[
        "validated",
        "pending_approval",
        "ready",
        "executing",
        "succeeded",
        "failed",
        "unknown",
        "denied",
    ] = "validated"
    result_ref: str | None = None
    error_code: str | None = None

    @property
    def idempotency_key(self) -> str:
        return str(self.id)

    @model_validator(mode="after")
    def check_type(self):
        expected = "danger_write" if isinstance(self.args, WriteArgs) else "read"
        if type(self.args) is not TOOLS[self.name] or self.risk != expected:
            raise ValueError("inconsistent tool")
        return self


class ApprovalRequest(Model):
    id: UUID = Field(default_factory=uuid4)
    owner_id: UUID
    session_id: UUID
    run_id: UUID
    call_id: UUID
    tool_version: str = TOOL_VERSION
    policy_version: str = POLICY_VERSION
    args_digest: str
    target_version: str
    status: Literal[
        "pending", "approved", "consumed", "rejected", "expired", "invalidated"
    ] = "pending"
    version: int = Field(default=1, ge=1)
    created_at: AwareDatetime
    expires_at: AwareDatetime
    notified_at: AwareDatetime | None = None
    decided_by: UUID | None = None
    decided_at: AwareDatetime | None = None
    consumed_at: AwareDatetime | None = None


class Observation(Model):
    name: str
    path: str
    result: str = Field(max_length=16384)


class Session(Model):
    id: UUID = Field(default_factory=uuid4)
    owner_id: UUID
    run_id: UUID | None = None
    status: Literal[
        "idle",
        "running",
        "waiting_approval",
        "completed",
        "blocked",
        "failed",
        "cancelled",
        "expired",
        "needs_review",
    ] = "idle"
    seq: int = Field(default=0, ge=0)
    budget: RunBudget | None = None
    call: ToolCall | None = None
    approval: ApprovalRequest | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    prompt: str = Field(default="", max_length=8192)
    history: list[Observation] = Field(default_factory=list, max_length=12)
    answer: str | None = Field(default=None, max_length=16384)
    reason: str | None = None

    @property
    def pending_approval_id(self) -> UUID | None:
        return self.approval.id if self.status == "waiting_approval" else None


class SafeDetails(Model):
    step: int = Field(ge=0, le=12)
    retries: int = Field(ge=0, le=4)
    dependency: Literal["planner", "judge", "read", "write", "inspect"] | None = None


class AuditEvent(Model):
    id: UUID = Field(default_factory=uuid4)
    session_id: UUID
    owner_id: UUID
    trace_id: UUID
    run_id: UUID | None
    call_id: UUID | None
    approval_id: UUID | None
    actor_id: UUID | None
    actor_type: Literal["user", "system"]
    seq: int = Field(ge=1)
    occurred_at: AwareDatetime
    event_type: Literal[
        "session",
        "run",
        "guard",
        "step",
        "attempt",
        "retry",
        "tool",
        "approval",
        "recovery",
        "terminal",
    ]
    outcome: Literal["ok", "deny", "error", "waiting", "start"]
    reason_code: str = Field(pattern=r"^[a-z0-9_]{1,48}$")
    policy_version: str = POLICY_VERSION
    duration_ms: int | None = Field(default=None, ge=0)
    details: SafeDetails
