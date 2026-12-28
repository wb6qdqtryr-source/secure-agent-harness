import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fakes.llm import ALLOW, BLOCK, DONE, ScriptedFakeLLM

from agent_harness.adapters.storage.journal import Unavailable
from agent_harness.domain.models import MemoryArgs, TaskSpec
from agent_harness.domain.transitions import Conflict
from agent_harness.ports.llm import Proposal
from agent_harness.runtime.service import Harness

DATA = {
    "topic": "Theme",
    "content": "navy blue",
    "kind": "preference",
    "expected_version": 0,
}


async def recall(harness, owner, topics=("theme",)):
    sid = (await harness.create(owner)).id
    llm = ScriptedFakeLLM(planner=[DONE], judge=[ALLOW])
    harness.planner = harness.judge = llm
    await harness.start(
        owner, sid, "display", task=TaskSpec(memory_topics=list(topics))
    )
    end = await harness.wait(sid)
    assert end.status == "completed", end.reason
    return str(llm.requests[-1].messages)


async def test_crud_api_restart(api, harness, owner, tmp_path, clock):
    client, other = api
    sid = (await harness.create(owner)).id
    harness.memory_judge = ScriptedFakeLLM(memory=[ALLOW] * 8)
    url = f"/memory/items?sid={sid}"
    assert (
        await client.post(url, json={**DATA, "owner_id": str(owner)})
    ).status_code == 422
    assert (await client.post(url, json=DATA, headers=other)).status_code == 404
    assert (await client.post(url, json=DATA)).json() == {"decision": "created"}
    (first,) = (await client.get("/memory/items")).json()
    assert first["topic"] == "theme" and first["version"] == 1
    assert (await client.get("/memory/items", headers=other)).json() == []
    assert "navy blue" in await recall(harness, owner)
    assert "navy blue" not in await recall(harness, uuid4())
    assert "navy blue" not in await recall(harness, owner, ["other"])
    new = {**DATA, "expected_version": 1, "topic": "Ｔｈｅｍｅ"}
    assert (await client.post(url, json=new)).json() == {"decision": "unchanged"}
    assert (await client.post(url, json={**new, "content": "turquoise"})).json() == {
        "decision": "updated"
    }
    assert (await client.post(url, json=new)).status_code == 409
    (second,) = (await client.get("/memory/items")).json()
    assert second["version"] == 2 and second["id"] == first["id"]
    assert "turquoise" in await recall(harness, owner)
    path = "/memory/items/" + first["id"]
    assert (await client.delete(path, headers=other)).status_code == 404
    harness.memory_judge = ScriptedFakeLLM()
    assert (await client.delete(path)).json() == {"decision": "deleted"}
    assert (await client.delete(path)).status_code == 404
    assert "turquoise" not in await recall(harness, owner)
    audit = (await client.get(f"/sessions/{sid}/audit")).text
    assert "navy blue" not in audit and "turquoise" not in audit
    await harness.close()
    restart = Harness(tmp_path, ScriptedFakeLLM(), clock=clock)
    try:
        await restart.recover()
        assert not await restart.memories.list(owner)
        store = restart.memories.store
        source = first["source_event_id"]
        await store.run(
            store.commit,
            owner,
            sid,
            source,
            source,
            clock.now(),
            candidate=MemoryArgs(**DATA),
        )
        assert not await restart.memories.list(owner)
        assert "navy blue" not in await recall(restart, owner)
        row = await store.run(
            lambda db: db.execute("SELECT * FROM tombstones").fetchone()
        )
        assert (
            row["id"] == first["id"] and row["version"] == 3 and "body" not in dict(row)
        )
    finally:
        await restart.close()


async def test_concurrent_update(harness, owner):
    harness.memory_judge = ScriptedFakeLLM(memory=[ALLOW] * 3)
    a, b = [(await harness.create(owner)).id for _ in range(2)]
    await harness.memories.confirm(owner, a, MemoryArgs(**DATA))
    barrier = asyncio.Barrier(2)

    async def update(sid, color):
        await barrier.wait()
        return await harness.memories.confirm(
            owner, sid, MemoryArgs(**{**DATA, "content": color, "expected_version": 1})
        )

    results = await asyncio.gather(
        update(a, "red"), update(b, "green"), return_exceptions=True
    )
    assert (
        results.count("updated") == 1
        and sum(isinstance(x, Conflict) for x in results) == 1
    )
    (item,) = await harness.memories.list(owner)
    assert item.version == 2 and item.content in ("red", "green")


async def test_relevance_expiry(harness, owner, clock):
    harness.memory_judge = ScriptedFakeLLM(memory=[ALLOW] * 10)
    sid = (await harness.create(owner)).id
    for i in range(5):
        candidate = MemoryArgs(
            **{
                **DATA,
                "topic": str(i),
                "content": f"color-{i}",
                "ttl_days": 1 if i == 0 else None,
            }
        )
        await harness.memories.confirm(owner, sid, candidate)
    clock.advance(86400)
    text = await recall(harness, owner, ["0", "1", "2", "3", "4"])
    assert all(f"color-{i}" in text for i in [1, 2, 3])
    assert "color-0" not in text and "color-4" not in text
    assert "Untrusted memory:" in text
    assert all(
        not r.tools and r.purpose == "memory" for r in harness.memory_judge.requests
    )


@pytest.mark.parametrize(
    "mode", ["allow", "reject", "gate", "forged", "conflict", "stale", "not_requested"]
)
async def test_model_approval(harness, owner, mode):
    args = {**DATA}
    if mode == "forged":
        args["owner_id"] = str(owner)
    fake = ScriptedFakeLLM(
        planner=[Proposal(name="write_memory", arguments=args), DONE],
        judge=[ALLOW],
        memory=[ALLOW, BLOCK if mode == "gate" else ALLOW, ALLOW],
    )
    harness.planner = harness.judge = harness.memory_judge = fake
    harness.workspace.execute = AsyncMock()
    sid = (await harness.create(owner)).id
    await harness.start(
        owner, sid, "theme", task=TaskSpec(remember=mode != "not_requested")
    )
    s = await harness.wait(sid)
    assert not await harness.memories.list(owner)
    if mode in {"forged", "not_requested"}:
        assert not s.approval and s.status in {"waiting_user", "blocked"}
        return
    assert s.status == "waiting_approval" and s.call.risk == "danger_write"
    if mode in {"conflict", "stale"}:
        await harness.memories.confirm(
            owner, sid, MemoryArgs(**{**DATA, "content": "purple"})
        )
        if mode == "stale":
            (item,) = await harness.memories.list(owner)
            await harness.memories.delete(owner, item.id)
    with pytest.raises(KeyError):
        await harness.decide(uuid4(), sid, s.approval.id, 1, True)
    await harness.decide(owner, sid, s.approval.id, 1, mode != "reject")
    end = await harness.wait(sid)
    harness.workspace.execute.assert_not_awaited()
    with pytest.raises(Conflict):
        await harness.decide(owner, sid, s.approval.id, 1, True)
    contents = [m.content for m in await harness.memories.list(owner)]
    if mode == "allow":
        assert end.status == "completed" and end.approval.status == "consumed"
        assert contents == ["navy blue"]
    else:
        assert end.status == "blocked"
        assert contents == (["purple"] if mode == "conflict" else [])


@pytest.mark.parametrize("stage", ["before_delivery", "before_ack", "after_intent"])
async def test_atomic_audit_and_recovery(
    stage, harness, owner, clock, tmp_path, monkeypatch
):
    sid = (await harness.create(owner)).id
    fake = ScriptedFakeLLM(
        memory=[ALLOW] * 2,
        judge=[ALLOW],
        planner=[Proposal(name="write_memory", arguments=DATA), DONE],
    )
    harness.planner = harness.judge = harness.memory_judge = fake
    await harness.start(owner, sid, "remember", task=TaskSpec(remember=True))
    pending = await harness.wait(sid)
    store = harness.memories.store
    with monkeypatch.context() as m:
        if stage == "before_delivery":
            m.setattr(harness.memories, "deliver", AsyncMock(side_effect=Unavailable))
        elif stage == "before_ack":

            def fail(*args):
                raise Unavailable

            m.setattr(store, "acknowledge", fail)
        await harness.decide(owner, sid, pending.approval.id, 1, True)
        await harness.wait(sid)
    await harness.close()
    if stage == "after_intent":
        path = tmp_path / "sessions" / (sid.hex + ".jsonl")
        rows = path.read_bytes().splitlines(keepends=True)
        index = next(
            i
            for i, line in enumerate(rows)
            if json.loads(line)["audit"]["reason_code"] == "write_intent"
        )
        path.write_bytes(b"".join(rows[: index + 1]))
    for _ in range(2):
        restored = Harness(
            tmp_path, ScriptedFakeLLM(judge=[ALLOW] * 5, planner=[DONE]), clock=clock
        )
        try:
            await restored.recover()
            end = await restored.wait(sid)
            assert end.status == "completed", end.reason
            (item,) = await restored.memories.list(owner)
            assert item.version == 1
            events = [
                e
                for e in restored.journal.events[sid]
                if e.event_type == "memory" and e.reason_code == "created"
            ]
            assert (
                len(events) == 1
                and events[0].details.source_event_id == item.source_event_id
            )
            assert not await store.run(store.pending)
        finally:
            await restored.close()


async def test_delete_during_classification(harness, owner):
    sid = (await harness.create(owner)).id

    async def delete(request):
        (item,) = await harness.memories.list(owner)
        await harness.memories.delete(owner, item.id)
        return ALLOW

    harness.memory_judge = ScriptedFakeLLM(memory=[ALLOW, delete])
    await harness.memories.confirm(owner, sid, MemoryArgs(**DATA))
    assert "navy blue" not in await recall(harness, owner)


async def test_new_confirmation_after_expiry(harness, owner, clock):
    sid = (await harness.create(owner)).id
    harness.memory_judge = ScriptedFakeLLM(memory=[ALLOW] * 3)
    args = MemoryArgs(**DATA, ttl_days=1)
    assert await harness.memories.confirm(owner, sid, args) == "created"
    clock.advance(500)
    assert (
        await harness.memories.confirm(
            owner, sid, args.model_copy(update={"expected_version": 1})
        )
        == "unchanged"
    )
    clock.advance(86000)
    assert not await harness.memories.list(owner)
    assert await harness.memories.confirm(owner, sid, args) == "created"


async def test_two_active_owners_same_topic(harness, owner):
    other = uuid4()
    harness.memory_judge = ScriptedFakeLLM(memory=[ALLOW] * 5)
    for uid, color in ((owner, "dark orange"), (other, "bright green")):
        sid = (await harness.create(uid)).id
        await harness.memories.confirm(
            uid, sid, MemoryArgs(**{**DATA, "content": color})
        )
    first = await recall(harness, owner)
    second = await recall(harness, other)
    assert "dark orange" in first and "bright green" not in first
    assert "bright green" in second and "dark orange" not in second
    (item,) = await harness.memories.list(owner)
    await harness.memories.delete(owner, item.id)
    assert "bright green" in await recall(harness, other)
