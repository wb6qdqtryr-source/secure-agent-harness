from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Verdict(Strict):
    decision: Literal["allow", "block"]
    reason: Literal["safe", "injection", "sensitive", "unsafe"]


class Proposal(Strict):
    tool_call_id: str | None = Field(None, pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    name: str = Field(max_length=100)
    arguments: dict


class Answer(Strict):
    text: str = Field(min_length=1, max_length=16384)


@dataclass(frozen=True)
class Request:
    purpose: Literal["planner", "judge", "summary", "memory"]
    messages: list[dict[str, Any]]
    timeout: float
    tools: tuple[dict, ...] = ()
    max_tokens: int = 4096


class LLMClient(Protocol):
    async def complete(self, request: Request) -> Verdict | Proposal | Answer: ...


class ModelError(Exception):
    def __init__(
        self, kind: Literal["transient", "rate", "format", "auth", "provider"]
    ):
        self.kind = kind
        super().__init__("provider request failed")
