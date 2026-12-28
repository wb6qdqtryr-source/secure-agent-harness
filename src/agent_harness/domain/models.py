from __future__ import annotations

import hashlib
import re
from typing import Annotated, Literal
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


class StrictArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, hide_input_in_errors=True
    )


class ListArgs(StrictArgs):
    pass


class SearchArgs(StrictArgs):
    keyword: str = Field(min_length=1, max_length=128, pattern=r"^[^\r\n]*\S[^\r\n]*$")


class ReadArgs(StrictArgs):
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


class MemoryArgs(StrictArgs):
    topic: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=512)
    kind: Literal["preference", "fact"]
    expected_version: int = Field(ge=0, le=2147483647)
    ttl_days: int | None = Field(None, ge=1, le=3650)


class MemoryItem(Model):
    id: UUID
    owner_id: UUID
    source_session_id: UUID
    source_event_id: UUID
    topic: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=512)
    kind: Literal["preference", "fact"]
    version: int = Field(ge=1)
    gate_version: str
    created_at: AwareDatetime
    updated_at: AwareDatetime
    expires_at: AwareDatetime | None


ToolName = Literal[
    "read_workspace_file",
    "write_workspace_file",
    "write_memory",
    "list_workspace_files",
    "search_workspace",
]
TOOLS = {
    "list_workspace_files": ListArgs,
    "search_workspace": SearchArgs,
    "read_workspace_file": ReadArgs,
    "write_workspace_file": WriteArgs,
    "write_memory": MemoryArgs,
}
TOOL_VERSION = "1"
POLICY_VERSION = "1"


def digest(name: str, args: StrictArgs) -> str:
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
    name: ToolName
    tool_version: str = TOOL_VERSION
    risk: Literal["read", "danger_write"]
    args: WriteArgs | ReadArgs | ListArgs | SearchArgs | MemoryArgs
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
        expected = (
            "danger_write" if isinstance(self.args, (WriteArgs, MemoryArgs)) else "read"
        )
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


ShortText = Annotated[str, Field(min_length=1, max_length=256)]


class StepSpec(StrictArgs):
    goal: ShortText
    tool: ToolName
    path: str | None = None
    expected_sha256: str | None = Field(None, pattern="^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def valid_resource(self):
        if self.tool in {"write_memory", "list_workspace_files", "search_workspace"}:
            if self.path is not None or self.expected_sha256:
                raise ValueError("not a file")
        else:
            ReadArgs(path=self.path)
        return self


class TaskSpec(StrictArgs):
    constraints: list[ShortText] = Field(default_factory=list, max_length=12)
    success_criteria: list[ShortText] = Field(default_factory=list, max_length=12)
    steps: list[StepSpec] = Field(default_factory=list, max_length=12)
    allowed_paths: list[str] | None = Field(None, max_length=32)
    read_only: bool = False
    memory_topics: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=8
    )
    remember: bool = False

    @field_validator("allowed_paths")
    @classmethod
    def valid_paths(cls, paths):
        for path in paths or []:
            ReadArgs(path=path)
        return paths


class TaskStep(Model):
    id: UUID = Field(default_factory=uuid4)
    goal: str = Field(min_length=1, max_length=8192)
    tool: ToolName | None = None
    path: str | None = None
    expected_sha256: str | None = None
    status: Literal["pending", "completed"] = "pending"
    evidence_refs: list[UUID] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def evidenced(self):
        if self.status == "completed" and not self.evidence_refs:
            raise ValueError("missing evidence")
        return self


class FileRef(Model):
    path: str
    version: str
    source_event_id: UUID
    snippet: str = Field(max_length=160)


class TaskState(Model):
    id: UUID = Field(default_factory=uuid4)
    session_id: UUID
    run_id: UUID
    revision: int = Field(default=1, ge=1)
    goal: str = Field(min_length=1, max_length=8192)
    constraints: list[ShortText] = Field(max_length=12)
    success_criteria: list[ShortText] = Field(max_length=12)
    steps: list[TaskStep] = Field(min_length=1, max_length=12)
    current_step_id: UUID | None
    allowed_paths: list[str] | None = Field(max_length=32)
    read_only: bool
    memory_topics: list[str] = Field(max_length=8)
    remember: bool
    key_files: list[FileRef] = Field(default_factory=list, max_length=5)
    evidence_refs: list[UUID] = Field(default_factory=list, max_length=12)
    drift_count: int = Field(default=0, ge=0, le=12)
    replan_step: int | None = Field(None, ge=1, le=13)
    replan_count: int = Field(default=0, ge=0, le=1)
    updated_at: AwareDatetime

    @property
    def current(self):
        return next(
            (step for step in self.steps if step.id == self.current_step_id), None
        )

    @model_validator(mode="after")
    def consistent(self):
        pending = next(
            (step.id for step in self.steps if step.status == "pending"), None
        )
        if (
            len({step.id for step in self.steps}) != len(self.steps)
            or self.current_step_id != pending
        ):
            raise ValueError("invalid current step")
        return self


class ArchiveRef(Model):
    id: UUID
    first: int = Field(ge=1)
    last: int = Field(ge=1)
    checksum: str = Field(pattern="^[0-9a-f]{64}$")


class Summary(StrictArgs):
    archive_id: UUID
    completed: list[ShortText] = Field(max_length=12)
    evidence_refs: list[UUID] = Field(min_length=1, max_length=12)
    open_questions: list[ShortText] = Field(max_length=8)
    key_files: list[Annotated[str, Field(max_length=512)]] = Field(max_length=12)
    next_step: ShortText


class Observation(Model):
    @property
    def texts(self):
        return [
            self.result,
            *(self.request.model_dump().values() if self.request else []),
        ]

    event_id: UUID | None = None
    seq: int = Field(default=0, ge=0)
    call_id: UUID | None = None
    request: WriteArgs | ReadArgs | ListArgs | SearchArgs | None = None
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
        "waiting_user",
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
    task_state: TaskState | None = None
    archives: list[ArchiveRef] = Field(default_factory=list, max_length=12)
    summaries: list[Summary] = Field(default_factory=list, max_length=12)
    # Provider correlation only. Keep IDs separate from internal approval IDs and
    # the immutable Observation archive format.
    provider_call_ids: dict[UUID, str] = Field(default_factory=dict, max_length=12)
    history: list[Observation] = Field(default_factory=list, max_length=12)
    answer: str | None = Field(default=None, max_length=16384)
    reason: str | None = None

    @property
    def pending_approval_id(self) -> UUID | None:
        return self.approval.id if self.status == "waiting_approval" else None


class SafeDetails(Model):
    tool: ToolName | None = None
    task_revision: int | None = None
    evidence_count: int | None = None
    step: int = Field(ge=0, le=12)
    retries: int = Field(ge=0, le=4)
    source_event_id: UUID | None = None
    memory_version: int | None = Field(default=None, ge=0)
    dependency: (
        Literal["planner", "judge", "summary", "memory", "read", "write", "inspect"]
        | None
    ) = None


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
        "task",
        "context",
        "memory",
        "terminal",
    ]
    outcome: Literal["ok", "deny", "error", "waiting", "start"]
    reason_code: str = Field(pattern=r"^[a-z0-9_]{1,48}$")
    policy_version: str = POLICY_VERSION
    duration_ms: int | None = Field(default=None, ge=0)
    details: SafeDetails
