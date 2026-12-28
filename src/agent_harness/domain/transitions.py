from datetime import timedelta
from uuid import uuid4

from .models import (
    POLICY_VERSION,
    TOOL_VERSION,
    ApprovalRequest,
    RunBudget,
    Session,
    ToolCall,
    digest,
)


class Conflict(Exception):
    """Stale or incompatible operation."""


def start(previous: Session, now, prompt: str) -> Session:
    if previous.status in {
        "running",
        "waiting_approval",
        "waiting_user",
        "needs_review",
    }:
        raise Conflict
    return Session(
        id=previous.id,
        owner_id=previous.owner_id,
        seq=previous.seq,
        created_at=previous.created_at,
        updated_at=now,
        run_id=uuid4(),
        status="running",
        prompt=prompt,
        budget=RunBudget(checkpoint=now, deadline=now + timedelta(minutes=30)),
    )


def suspend(s: Session, call: ToolCall, now, target: str):
    if (
        s.status != "running"
        or call.risk != "danger_write"
        or call.status != "validated"
    ):
        raise Conflict
    call.status = "pending_approval"
    s.approval = ApprovalRequest(
        owner_id=s.owner_id,
        session_id=s.id,
        run_id=s.run_id,
        call_id=call.id,
        args_digest=call.args_digest,
        target_version=target,
        created_at=now,
        expires_at=min(now + timedelta(minutes=15), s.budget.deadline),
    )
    s.status = "waiting_approval"


def matches(s: Session) -> bool:
    a, c = s.approval, s.call
    return bool(
        a
        and c
        and c.risk == "danger_write"
        and a.owner_id == s.owner_id
        and a.session_id == s.id == c.session_id
        and a.run_id == s.run_id == c.run_id
        and a.call_id == c.id
        and a.args_digest == c.args_digest == digest(c.name, c.args)
        and a.policy_version == POLICY_VERSION
        and a.tool_version == c.tool_version == TOOL_VERSION
        and c.step == s.budget.steps
    )


def decide(s: Session, approve: bool, now):
    a = s.approval
    if s.status != "waiting_approval" or a.status != "pending" or not matches(s):
        raise Conflict
    if a.expires_at <= now or s.call.status != "pending_approval":
        raise Conflict
    a.decided_at, a.decided_by = now, s.owner_id
    a.version += 1
    a.status = "approved" if approve else "rejected"
    s.budget.checkpoint = now
    if approve:
        s.status = "running"
        s.call.status = "ready"
    else:
        finish(s, "blocked", "rejected")


def consume(s: Session, now, target: str):
    a = s.approval
    if (
        not matches(s)
        or s.status != "running"
        or s.call.status != "ready"
        or a.status != "approved"
        or a.version != 2
        or a.decided_by != s.owner_id
        or a.expires_at <= now
        or a.target_version != target
    ):
        raise Conflict
    a.status = "consumed"
    a.version += 1
    a.consumed_at = now
    s.call.status = "executing"


def finish(s: Session, status: str, reason: str):
    if s.status not in {"running", "waiting_approval", "waiting_user"}:
        raise Conflict
    if s.approval and s.approval.status in {"pending", "approved"}:
        s.approval.status = "expired" if status == "expired" else "invalidated"
        s.approval.version += 1
    if s.call and s.call.status not in {"succeeded", "failed", "unknown"}:
        if s.call.risk == "danger_write" and s.call.status == "executing":
            s.call.status, status = "unknown", "needs_review"
        else:
            s.call.status = (
                "denied" if status in {"blocked", "cancelled", "expired"} else "failed"
            )
        s.call.error_code = reason
    s.status, s.reason = status, reason
