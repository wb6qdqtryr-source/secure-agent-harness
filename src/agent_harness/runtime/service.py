import asyncio
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from agent_harness.adapters.storage.archive import Archives
from agent_harness.adapters.storage.journal import Journal, Unavailable
from agent_harness.adapters.storage.memory import MemoryStore
from agent_harness.context.memory import Memories
from agent_harness.context.window import Window
from agent_harness.domain import transitions
from agent_harness.domain.models import MemoryArgs, Session, TaskSpec
from agent_harness.domain.transitions import Conflict
from agent_harness.ports.llm import LLMClient, Request, Verdict
from agent_harness.security.guard import Guard, judge_messages
from agent_harness.tools.workspace import FileError, Workspace

from . import tasks
from .budgets import LIMITS, Breaker, Clock
from .loop import AgentLoop


class Busy(Exception):
    pass


class Harness:
    loop_class = AgentLoop

    def __init__(
        self,
        root: Path,
        planner: LLMClient,
        *,
        judge: LLMClient | None = None,
        summarizer: LLMClient | None = None,
        memory_judge: LLMClient | None = None,
        window: Window | None = None,
        secrets=(),
        clock=None,
        notify=None,
    ):
        self.clock = clock or Clock()
        self.planner = planner
        self.judge = judge or planner
        self.guard = Guard(secrets)
        self.window = window or Window()
        self.summarizer = summarizer
        self.memory_judge = memory_judge
        self.archives = Archives(root / "archives")
        self.notify = notify
        self.journal = Journal(root / "sessions")
        self.memories = Memories(self, MemoryStore(root / "memory.sqlite3"))
        self.workspace = Workspace(root / "workspaces")
        self.breakers = {dep: Breaker() for dep in LIMITS}
        self.locks = defaultdict(asyncio.Lock)
        self.write_locks = defaultdict(asyncio.Lock)
        self.jobs = {}
        self.reservations = 0
        self.cancellations = {}
        self.slots = asyncio.Semaphore(8)
        self.timer = None

    async def create(self, owner):
        now = self.clock.now()
        s = Session(owner_id=owner, created_at=now, updated_at=now)
        await self.journal.record(s, now, "session", "created", user=True)
        return s

    def get(self, owner, sid):
        s = self.journal.get(sid)
        if s.owner_id != owner:
            raise KeyError
        return s

    @contextmanager
    def reserve(self, sid):
        # Include accepted requests still awaiting their first fsync.
        if sid in self.jobs:
            raise Conflict
        if len(self.jobs) + self.reservations >= 40:
            raise Busy
        self.reservations += 1
        try:
            yield
        finally:
            self.reservations -= 1

    async def start(self, owner, sid, prompt, *, task: TaskSpec | None = None):
        if self.get(owner, sid).status in {
            "running",
            "waiting_approval",
            "waiting_user",
            "needs_review",
        }:
            raise Conflict
        async with self.locks[sid]:
            hit = self.guard.rule(prompt)
            now = self.clock.now()
            # Never store a rejected raw input, even in the first checkpoint.
            s = transitions.start(self.get(owner, sid), now, "" if hit else prompt)
            if not hit:
                s.task_state = tasks.create(s, now, task or TaskSpec())
                hit = self.guard.rule(tasks.input_text(prompt, s.task_state))
            if hit:
                s.task_state, s.prompt = None, ""
                transitions.finish(s, "blocked", hit)
                await self.journal.record(s, now, "guard", hit, "deny", user=True)
                await self.journal.record(s, now, "terminal", hit, "deny")
            else:
                with self.reserve(sid):
                    await self.journal.record(s, now, "run", "started", user=True)
                    self.schedule(sid)
            return s

    async def clarify(self, owner, sid, rid, revision, *, prompt=None, task=None):
        async with self.locks[sid]:
            s = self.get(owner, sid)
            if s.run_id != rid or await self.expire(s):
                raise Conflict
            now = self.clock.now()
            tasks.clarify(s, revision, now, prompt, task)
            if self.guard.rule(tasks.input_text(s.prompt, s.task_state)):
                raise Conflict
            with self.reserve(sid):
                await self.journal.record(s, now, "task", "clarified", user=True)
                self.schedule(sid)
            return s

    async def _load_archive(self, s, ref, check):
        pairs = await asyncio.to_thread(self.archives.read, s, ref)
        events = self.journal.events[s.id]
        for pair in pairs:
            event = events[pair.seq - 1]
            if (
                event.id != pair.event_id
                or event.owner_id != s.owner_id
                or event.run_id != s.run_id
            ):
                raise Conflict
            for text in pair.texts:
                await check(text)
        return pairs

    async def read_archive(self, owner, sid, archive_id):
        s = self.get(owner, sid)
        ref = next((r for r in s.archives if r.id == archive_id), None)
        if not ref:
            raise KeyError

        async def check(text):
            if self.guard.rule(text):
                raise Conflict
            async with asyncio.timeout(5):
                verdict = await self.judge.complete(
                    Request("judge", judge_messages(text), 5, max_tokens=128)
                )
            if verdict != Verdict(decision="allow", reason="safe"):
                raise Conflict

        return await self._load_archive(s, ref, check)

    def schedule(self, sid, *, recovered=False):
        stop = asyncio.Event()
        self.cancellations[sid] = stop
        self.jobs[sid] = asyncio.create_task(self.drive(sid, stop, recovered))

    async def drive(self, sid, stop, recovered):
        pending = None
        try:
            async with self.slots, self.locks[sid]:
                s = self.journal.get(sid)
                if s.status != "running":
                    return
                try:
                    await self.loop_class(self, s, stop).run(recovered)
                except Unavailable:
                    raise
                except Exception:  # noqa: BLE001 - fail closed at the task boundary
                    # Unexpected failures must not dump an untrusted payload or rerun a write.
                    s = self.journal.get(sid)
                    transitions.finish(s, "failed", "internal_error")
                    await self.journal.record(
                        s, self.clock.now(), "terminal", "internal_error", "error"
                    )
                if s.status == "waiting_approval":
                    pending = s.approval
        except Unavailable:
            return
        finally:
            self.cancellations.pop(sid, None)
            self.jobs.pop(sid, None)
        if pending:
            await self.send_notification(pending)

    async def send_notification(self, approval):
        if self.notify and not approval.notified_at:
            try:
                async with asyncio.timeout(3):
                    await self.notify(approval.model_copy(deep=True))
            except Exception:  # noqa: BLE001 - optional notification hook
                # The durable request remains visible through polling and replay.
                return

            # Only acknowledge the original pending request. Delivery may race approval.
            async with self.locks[approval.session_id]:
                try:
                    current = self.journal.get(approval.session_id)
                    if current.pending_approval_id == approval.id:
                        now = self.clock.now()
                        current.approval.notified_at = now
                        await self.journal.record(current, now, "approval", "notified")
                except Unavailable:
                    return

    async def wait(self, sid):
        job = self.jobs.get(sid)
        if job:
            await asyncio.shield(job)
        return self.journal.get(sid)

    async def decide(self, owner, sid, aid, version, approve):
        if self.get(owner, sid).pending_approval_id != aid:
            raise Conflict
        async with self.locks[sid]:
            s = self.get(owner, sid)
            if s.pending_approval_id != aid or s.approval.version != version:
                raise Conflict
            if await self.expire(s):
                raise Conflict
            transitions.decide(s, approve, self.clock.now())
            if approve:
                with self.reserve(sid):
                    await self.journal.record(
                        s, self.clock.now(), "approval", "approved", user=True
                    )
                    self.schedule(sid)
            else:
                await self.journal.record(
                    s, self.clock.now(), "approval", "rejected", "deny", user=True
                )
                await self.journal.record(
                    s, self.clock.now(), "terminal", "rejected", "deny"
                )
            return s

    async def cancel(self, owner, sid, rid):
        s = self.get(owner, sid)
        if s.run_id != rid or s.status not in {
            "running",
            "waiting_approval",
            "waiting_user",
        }:
            raise Conflict
        if sid in self.cancellations:
            self.cancellations[sid].set()
        async with self.locks[sid]:
            s = self.get(owner, sid)
            if s.run_id != rid:
                raise Conflict
            if s.status in {"running", "waiting_approval", "waiting_user"}:
                transitions.finish(s, "cancelled", "cancelled")
                await self.journal.record(
                    s, self.clock.now(), "terminal", "cancelled", user=True
                )
            return s

    async def expire(self, s):
        if s.status == "waiting_user" and s.budget.deadline <= self.clock.now():
            transitions.finish(s, "expired", "time_limit")
            await self.journal.record(
                s, self.clock.now(), "terminal", "time_limit", "deny"
            )
            return True
        if s.status == "waiting_approval" and s.approval.expires_at <= self.clock.now():
            transitions.finish(s, "expired", "approval_expired")
            await self.journal.record(
                s, self.clock.now(), "terminal", "approval_expired", "deny"
            )
            return True
        return False

    async def sweep(self):
        while True:
            await asyncio.sleep(1)
            for sid, s in list(self.journal.latest.items()):
                if (
                    s.status == "waiting_approval"
                    and s.approval.expires_at <= self.clock.now()
                ) or (
                    s.status == "waiting_user" and s.budget.deadline <= self.clock.now()
                ):
                    async with self.locks[sid]:
                        try:
                            await self.expire(self.journal.get(sid))
                        except Unavailable:
                            continue

    async def reconcile(self, s):
        """A matching file alone does not prove which call created it."""
        call = s.call
        confirmed = transitions.matches(s) and s.approval.status == "consumed"
        result = "written"
        if confirmed and isinstance(call.args, MemoryArgs):
            store = self.memories.store
            receipt = await store.run(store.receipt, s.owner_id, call.id)
            confirmed = (
                receipt
                and receipt["session"] == str(s.id)
                and receipt["code"] in {"created", "updated", "unchanged"}
            )
            if confirmed:
                await self.memories.deliver(s, receipt)
                result = receipt["code"]
        elif confirmed:
            try:
                async with asyncio.timeout(10):
                    confirmed = await self.workspace.execute(
                        s.owner_id, call, "confirm"
                    )
            except (OSError, TimeoutError, FileError, ValueError):
                confirmed = False
        if not confirmed:
            transitions.finish(s, "needs_review", "write_unknown")
            await self.journal.record(
                s, self.clock.now(), "recovery", "write_unknown", "error"
            )
            return
        event_id = tasks.observe(s, result, self.clock.now())
        await self.journal.record(
            s, self.clock.now(), "recovery", "write_confirmed", event_id=event_id
        )

    async def recover(self):
        repaired = await self.journal.load()
        await self.memories.recover()
        for sid in list(self.journal.latest):
            s = self.journal.get(sid)
            if sid in repaired:
                await self.journal.record(
                    s, self.clock.now(), "recovery", "tail_repaired"
                )
            if s.status in {"running", "waiting_approval"} and not s.task_state:
                s.task_state = tasks.create(s, self.clock.now(), TaskSpec())
                await self.journal.record(
                    s, self.clock.now(), "recovery", "task_restored"
                )
            if s.status == "waiting_user":
                await self.expire(s)
            elif s.status == "waiting_approval":
                if not await self.expire(s):
                    await self.journal.record(
                        s, self.clock.now(), "recovery", "pending_restored"
                    )
                    await self.send_notification(s.approval)
            elif s.status == "running":
                if (
                    s.call
                    and s.call.risk == "danger_write"
                    and s.call.status == "executing"
                ):
                    await self.reconcile(s)
                    if s.status != "running":
                        continue
                now = self.clock.now()
                elapsed = max(
                    0, int((now - s.budget.checkpoint).total_seconds() * 1000)
                )
                s.budget.remaining_ms = max(0, s.budget.remaining_ms - elapsed)
                s.budget.checkpoint = now
                await self.journal.record(s, now, "recovery", "resumed")
                self.schedule(sid, recovered=True)
        self.timer = asyncio.create_task(self.sweep())

    async def close(self):
        if self.timer:
            self.timer.cancel()
            await asyncio.gather(self.timer, return_exceptions=True)
        for cancel in self.cancellations.values():
            cancel.set()
        await asyncio.gather(*list(self.jobs.values()))
        self.journal.close()
