import asyncio
import fcntl
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from agent_harness.domain.models import AuditEvent, SafeDetails, Session, digest
from agent_harness.domain.transitions import Conflict


class Unavailable(Exception):
    """Do not continue from memory after an uncertain append."""


def append(path, data):
    new = not path.exists()
    with open(
        path, "ab", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW, 0o600)
    ) as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    if new:
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def check_state(s):
    # Never resume an incomplete or misbound write, even if the JSON parses.
    task = s.task_state
    if task and (
        task.session_id != s.id or task.run_id != s.run_id or task.goal != s.prompt
    ):
        raise ValueError
    a, c = s.approval, s.call
    if s.status != "idle" and (s.run_id is None or s.budget is None):
        raise ValueError
    if c and (
        c.session_id != s.id
        or c.run_id != s.run_id
        or c.args_digest != digest(c.name, c.args)
    ):
        raise ValueError
    if a and (
        not c
        or c.risk != "danger_write"
        or a.owner_id != s.owner_id
        or a.session_id != s.id
        or a.run_id != s.run_id
        or a.call_id != c.id
        or a.args_digest != c.args_digest
    ):
        raise ValueError
    if s.status == "waiting_approval" and not (
        a and a.status == "pending" and c.status == "pending_approval"
    ):
        raise ValueError
    if s.status == "running" and c and c.risk == "danger_write":
        required = {
            "ready": "approved",
            "executing": "consumed",
            "succeeded": "consumed",
        }
        if c.status != "validated" and (not a or a.status != required.get(c.status)):
            raise ValueError


def check_revision(previous, s, event):
    if not previous or previous.run_id != s.run_id or not previous.task_state:
        return
    old, task = previous.task_state, s.task_state
    if task == old:
        return
    if not task or task.id != old.id or task.revision != old.revision + 1:
        raise ValueError("stale task")
    confirmed = (
        previous.status == "waiting_user"
        and event.event_type == "task"
        and event.reason_code == "clarified"
        and event.actor_id == s.owner_id
        and event.actor_type == "user"
    )
    scope = (
        "goal",
        "constraints",
        "success_criteria",
        "allowed_paths",
        "read_only",
        "remember",
        "memory_topics",
    )
    if not confirmed and any(getattr(task, k) != getattr(old, k) for k in scope):
        raise ValueError("unconfirmed task change")
    if task.evidence_refs != old.evidence_refs and (
        task.evidence_refs != [*old.evidence_refs, event.id]
        or event.reason_code not in {"succeeded", "write_confirmed"}
    ):
        raise ValueError("unverified evidence")


def replay(path):
    state, events = {}, []
    previous = None
    repaired = False
    if path.is_symlink():
        raise ValueError
    with path.open("r+b") as file:
        while line := file.readline():
            if not line.endswith(b"\n"):
                # Only newline-terminated records count as committed.
                append(path.with_suffix(f".{uuid4()}.partial"), line)
                file.truncate(file.tell() - len(line))
                os.fsync(file.fileno())
                repaired = True
                break
            row = json.loads(line)
            event = AuditEvent.model_validate(row["audit"])
            state.update(row["changes"])
            s = Session.model_validate_json(json.dumps(state))
            check_state(s)
            check_revision(previous, s, event)
            previous = s
            if (
                row["schema_version"] != 1
                or s.seq != len(events) + 1
                or event.seq != s.seq
                or event.session_id != s.id
                or s.id.hex != path.stem
                or event.owner_id != s.owner_id
                or (events and events[0].owner_id != s.owner_id)
                or event.run_id != s.run_id
                or event.trace_id != (s.run_id or s.id)
                or event.call_id != (s.call.id if s.call else None)
                or event.approval_id != (s.approval.id if s.approval else None)
            ):
                raise ValueError
            events.append(event)
    if not events:
        raise ValueError
    return s, events, repaired


class Journal:
    """Single process, one serialized writer. Publish a snapshot only after fsync."""

    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = root
        self.lock = (root / ".lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            raise Unavailable from None
        self.writer = asyncio.Lock()
        self.latest: dict[UUID, Session] = {}
        self.events: dict[UUID, list[AuditEvent]] = {}
        self.quarantined = set()

    def close(self):
        self.lock.close()

    async def load(self):
        repaired = set()
        for path in self.root.glob("*.jsonl"):
            try:
                s, events, fixed = await asyncio.to_thread(replay, path)
            except (KeyError, TypeError, ValueError, OSError, RecursionError):
                self.quarantined.add(path.stem)
                continue
            self.latest[s.id] = s
            self.events[s.id] = events
            if fixed:
                repaired.add(s.id)
        return repaired

    def get(self, sid):
        if sid.hex in self.quarantined:
            raise Unavailable
        return self.latest[sid].model_copy(deep=True)

    async def record(
        self,
        s: Session,
        now,
        event,
        code,
        outcome="ok",
        *,
        user=False,
        dep=None,
        duration=None,
        event_id=None,
        source_event_id=None,
        memory_version=None,
    ):
        async with self.writer:
            if s.id.hex in self.quarantined or self.lock.closed:
                raise Unavailable
            previous = self.latest.get(s.id)
            if s.seq != (previous.seq if previous else 0):
                raise Conflict
            check_state(s)
            s.seq += 1
            s.updated_at = now
            audit = AuditEvent(
                id=event_id or uuid4(),
                session_id=s.id,
                owner_id=s.owner_id,
                run_id=s.run_id,
                trace_id=s.run_id or s.id,
                seq=s.seq,
                occurred_at=now,
                event_type=event,
                reason_code=code,
                outcome=outcome,
                actor_type="user" if user else "system",
                actor_id=s.owner_id if user else None,
                call_id=s.call.id if s.call else None,
                approval_id=s.approval.id if s.approval else None,
                duration_ms=duration,
                details=SafeDetails(
                    tool=s.call.name
                    if s.call and event in {"tool", "approval"}
                    else None,
                    task_revision=s.task_state.revision if s.task_state else None,
                    evidence_count=len(s.task_state.evidence_refs)
                    if s.task_state
                    else None,
                    step=s.budget.steps if s.budget else 0,
                    retries=s.budget.total_retries if s.budget else 0,
                    dependency=dep,
                    source_event_id=source_event_id,
                    memory_version=memory_version,
                ),
            )
            check_revision(previous, s, audit)
            changes = s.model_dump(mode="json")
            if previous:
                old = previous.model_dump(mode="json")
                changes = {k: v for k, v in changes.items() if v != old[k]}
            row = {
                "schema_version": 1,
                "changes": changes,
                "audit": audit.model_dump(mode="json"),
            }
            data = (
                json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
                + b"\n"
            )
            try:
                await asyncio.to_thread(append, self.root / (s.id.hex + ".jsonl"), data)
            except (OSError, asyncio.CancelledError):
                self.quarantined.add(s.id.hex)
                raise Unavailable from None
            self.latest[s.id] = s.model_copy(deep=True)
            self.events.setdefault(s.id, []).append(audit)
