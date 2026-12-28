import asyncio
from uuid import UUID, uuid4

from agent_harness.domain.transitions import Conflict
from agent_harness.runtime.budgets import Stop
from agent_harness.security.memory import (
    GATE_VERSION,
    allowed,
    classification,
    local_check,
    normalize,
)


class Memories:
    """All changes run under the source session lock. SQLite owns cross-session CAS."""

    def __init__(self, service, store):
        self.service = service
        self.store = store

    def confirmed(self, owner, sid, eid):
        journal = self.service.journal
        return sid.hex not in journal.quarantined and any(
            event.owner_id == owner
            and event.id == eid
            and event.actor_id == owner
            and event.actor_type == "user"
            and (event.event_type, event.reason_code)
            in {("approval", "approved"), ("memory", "confirmed")}
            for event in journal.events.get(sid, ())
        )

    def trusted_source(self, item):
        # A file approval alone is not evidence that the owner confirmed this memory.
        events = self.service.journal.events.get(item.source_session_id, ())
        return self.confirmed(
            item.owner_id, item.source_session_id, item.source_event_id
        ) and any(
            event.event_type == "memory"
            and event.reason_code in {"created", "updated"}
            and event.details.source_event_id == item.source_event_id
            and event.details.memory_version == item.version
            for event in events
        )

    async def gate(self, candidate, loop=None):
        if not local_check(self.service.guard, candidate):
            return False
        client = self.service.memory_judge or self.service.judge

        async def judge(timeout):
            return await client.complete(classification(candidate, timeout))

        if loop:
            return allowed(await loop.invoke("memory", judge))
        try:
            async with asyncio.timeout(5):
                return allowed(await judge(5))
        except Exception:  # noqa: BLE001 - untrusted classifier fails closed
            return False

    async def deliver(self, s, row):
        journal = self.service.journal
        eid = UUID(row["event"])
        if s.owner_id != UUID(row["owner"]) or s.id != UUID(row["session"]):
            raise Conflict
        if not any(e.id == eid for e in journal.events[s.id]):
            await journal.record(
                s,
                self.service.clock.now(),
                "memory",
                row["code"],
                "deny" if row["code"] == "version_conflict" else "ok",
                event_id=eid,
                source_event_id=UUID(row["source"]),
                memory_version=row["version"],
            )
        await self.store.run(self.store.acknowledge, row["event"])

    async def recover(self):
        for row in await self.store.run(self.store.pending):
            sid = UUID(row["session"])
            journal = self.service.journal
            if sid in journal.latest and sid.hex not in journal.quarantined:
                await self.deliver(journal.get(sid), row)

    async def commit(self, s, source, key, **changes):
        row = await self.store.run(
            self.store.commit,
            s.owner_id,
            s.id,
            source,
            key,
            self.service.clock.now(),
            gate_version=GATE_VERSION,
            **changes,
        )
        await self.deliver(s, row)
        return row["code"]

    async def confirm(self, owner, sid, candidate):
        service = self.service
        service.get(owner, sid)
        async with service.locks[sid]:
            s = service.get(owner, sid)
            if not await self.gate(candidate):
                await service.journal.record(
                    s,
                    service.clock.now(),
                    "memory",
                    "memory_rejected",
                    "deny",
                    user=True,
                    memory_version=candidate.expected_version,
                )
                raise Conflict
            candidate = candidate.model_copy(
                update={"topic": normalize(candidate.topic)}
            )
            source = uuid4()
            await service.journal.record(
                s,
                service.clock.now(),
                "memory",
                "confirmed",
                user=True,
                event_id=source,
            )
            code = await self.commit(s, source, source, candidate=candidate)
            if code == "version_conflict":
                raise Conflict
            return code

    async def delete(self, owner, mid):
        # No body parsing or judge call may prevent the owner from forgetting.
        sid = await self.store.run(self.store.origin, owner, mid)
        async with self.service.locks[sid]:
            s = self.service.get(owner, sid)
            source = uuid4()
            await self.service.journal.record(
                s,
                self.service.clock.now(),
                "memory",
                "forget",
                user=True,
                event_id=source,
            )
            return await self.commit(s, source, source, delete=mid)

    async def list(self, owner):
        return await self.store.run(self.store.select, owner, self.service.clock.now())

    async def retrieve(self, loop):
        s = loop.s
        topics = [normalize(t) for t in s.task_state.memory_topics]
        if not topics:
            return []
        candidates = await self.store.run(
            self.store.select, s.owner_id, self.service.clock.now(), topics
        )
        result = []
        for item in sorted(candidates, key=lambda x: topics.index(x.topic)):
            valid = (
                item.gate_version == GATE_VERSION
                and self.trusted_source(item)
                and await self.gate(item, loop)
            )
            await loop.record(
                "memory",
                "retrieved" if valid else "memory_rejected",
                "ok" if valid else "deny",
                source_event_id=item.source_event_id,
                memory_version=item.version,
            )
            if valid:
                result.append(item)
            if len(result) == 3:
                break
        return result

    async def current(self, owner, items):
        if not items:
            return True
        rows = await self.store.run(
            self.store.select,
            owner,
            self.service.clock.now(),
            [item.topic for item in items],
        )
        return all(item in rows for item in items)

    async def target(self, loop):
        s = loop.s
        args = s.call.args
        if s.call.status == "ready" and not await self.gate(args, loop):
            raise Stop("memory_rejected", "blocked")
        target = await self.store.run(
            self.store.target,
            s.owner_id,
            normalize(args.topic),
            self.service.clock.now(),
        )
        if int(target.split(":")[1]) != args.expected_version:
            raise Stop("version_conflict", "blocked")
        return target

    async def approved(self, s, target):
        source = next(
            e.id
            for e in self.service.journal.events[s.id]
            if e.approval_id == s.approval.id and e.reason_code == "approved"
        )
        if not self.confirmed(s.owner_id, s.id, source):
            raise Stop("invalid_source", "blocked")
        candidate = s.call.args.model_copy(
            update={"topic": normalize(s.call.args.topic)}
        )
        return await self.commit(
            s, source, s.call.id, candidate=candidate, target=target
        )
