import asyncio
import secrets
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fakes.llm import ALLOW, DONE, ScriptedFakeLLM, read, write

from agent_harness.domain.transitions import Conflict
from agent_harness.ports.llm import Answer, Proposal


async def test_concurrent_approval(api, harness, owner):
    client, other = api
    harness.planner = harness.judge = ScriptedFakeLLM(
        planner=[write(), DONE], judge=[ALLOW]
    )
    harness.notify = AsyncMock()
    harness.workspace.execute = AsyncMock(wraps=harness.workspace.execute)
    response = await client.post("/sessions")
    assert response.status_code == 201, response.text
    sid = UUID(response.json()["id"])
    path = f"/sessions/{sid}"
    assert (
        await client.post(path + "/runs", json={"prompt": "save notes"})
    ).status_code == 202
    await harness.wait(sid)
    current = (await client.get(path)).json()
    assert current["status"] == "waiting_approval"
    approval = current["approval"]
    assert approval["args"] == {"path": "notes.txt", "content": "hello"}
    harness.notify.assert_awaited_once()
    file = harness.workspace.directory(owner) / "notes.txt"
    url = path + "/approvals/" + approval["id"]
    body = {"version": 1, "approve": True}
    assert (await client.get(path, headers=other)).status_code == 404
    assert (await client.get(path + "/audit", headers=other)).status_code == 404
    assert (await client.post(url, json=body, headers=other)).status_code == 404
    assert (await client.post(url, json={**body, "args": {}})).status_code == 422
    assert (await client.post(url, json={**body, "version": 3})).status_code == 409
    assert (
        await client.post(path + "/runs", json={"prompt": "approved"})
    ).status_code == 409
    assert not file.exists()
    barrier = asyncio.Barrier(20)

    async def race():
        await barrier.wait()
        return (await client.post(url, json=body)).status_code

    responses = await asyncio.gather(*(race() for _ in range(20)))
    assert responses.count(202) == 1 and responses.count(409) == 19
    s = await harness.wait(sid)
    assert s.status == "completed" and s.approval.status == "consumed"
    assert file.read_text() == "hello"
    assert (
        sum(c.args[2] == "write" for c in harness.workspace.execute.await_args_list)
        == 1
    )
    events = (await client.get(path + "/audit")).json()
    assert [e["seq"] for e in events] == list(range(1, s.seq + 1))
    assert all(e["trace_id"] == str(s.run_id) for e in events[1:])
    assert [e["reason_code"] for e in events if e["event_type"] == "approval"] == [
        "requested",
        "notified",
        "approved",
        "write_intent",
    ]
    assert "hello" not in str(events) and "notes.txt" not in str(events)


async def test_identity(api):
    client, other = api
    for name in ("X-User-Id", "X-API-Key"):
        assert (
            await client.post("/sessions", headers={name: other[name]})
        ).status_code == 401
    assert (
        await client.post("/sessions", headers={"X-User-Id": "invalid"})
    ).status_code == 422
    assert (await client.post("/sessions", content=b"a" * 70000)).status_code == 413


async def test_cancel_during_model_call(api, harness, run, owner):
    client, _ = api
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def wait(req):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    harness.planner = harness.judge = ScriptedFakeLLM(planner=[wait], judge=[ALLOW])
    sid = (await harness.create(owner)).id
    s = await harness.start(owner, sid, "start")
    await asyncio.wait_for(started.wait(), 2)
    path = f"/sessions/{sid}/runs/"
    assert (await client.post(path + str(uuid4()) + "/cancel")).status_code == 409
    response = await client.post(path + str(s.run_id) + "/cancel")
    assert response.json()["status"] == "cancelled" and stopped.is_set()
    harness.planner = harness.judge = ScriptedFakeLLM(planner=[DONE], judge=[ALLOW])
    await harness.start(owner, sid, "next")
    assert (await harness.wait(sid)).status == "completed"


@pytest.mark.parametrize(
    "mode", ["reject", "expired", "cancel", "changed", "symlink", "tamper", "policy"]
)
async def test_no_write(mode, run, harness, owner, clock, tmp_path):
    file = harness.workspace.directory(owner) / "notes.txt"
    file.write_text("initial")
    s = await run(write())
    args = owner, s.id, s.approval.id, 1
    if mode == "expired":
        clock.advance(900)
    if mode == "cancel":
        await harness.cancel(owner, s.id, s.run_id)
    if mode == "changed":
        file.write_text("new version")
    if mode == "symlink":
        external = tmp_path / "external"
        external.write_text("outside")
        file.unlink()
        file.symlink_to(external)
    if mode == "tamper":
        harness.journal.latest[s.id].call.args_digest = "changed"
    if mode == "policy":
        harness.journal.latest[s.id].approval.policy_version = "outdated"
    if mode in {"expired", "cancel", "tamper", "policy"}:
        with pytest.raises(Conflict):
            await harness.decide(*args, True)
    else:
        await harness.decide(*args, mode != "reject")
    result = await harness.wait(s.id)
    assert result.status not in {"completed", "running"}
    assert file.read_text() in {"initial", "new version", "outside"}
    assert result.approval.status != "consumed"


async def test_actual_overwrite_pauses_clock(run, harness, owner, clock):
    path = harness.workspace.directory(owner) / "notes.txt"
    path.write_text("old")
    s = await run(write(), DONE)
    clock.advance(899)
    await harness.decide(owner, s.id, s.approval.id, 1, True)
    end = await harness.wait(s.id)
    assert path.read_text() == "hello" and end.budget.remaining_ms == 120000


async def test_secrets_never_logged(api, harness, owner, run, caplog, tmp_path):
    client, _ = api
    secret = client.headers["X-API-Key"]
    vendor = "sk-" + secrets.token_urlsafe(24)
    (harness.workspace.directory(owner) / "notes.txt").write_text(vendor)
    cases = [
        await run(prompt="key " + secret),
        await run(prompt='{"headers":{"Authorization":"Bearer ' + vendor + '"}}'),
        await run(Answer(text=vendor)),
        await run(write(content=secret)),
        await run(read()),
        await run(
            Proposal(
                name="read_workspace_file",
                arguments={"path": "x", "bad": {"token": secret}},
            )
        ),
        await run(RuntimeError(secret)),
    ]
    for s in cases:
        assert s.status in {"blocked", "failed"}
        path = f"/sessions/{s.id}"
        invalid = await client.post(path + "/runs", json={"secret": secret})
        assert invalid.status_code == 422
        text = (
            caplog.text
            + invalid.text
            + (await client.get(path + "/audit")).text
            + (await client.get(path)).text
        )
        assert secret not in text and vendor not in text
    for path in (tmp_path / "sessions").glob("*.jsonl"):
        assert secret not in path.read_text() and vendor not in path.read_text()


async def test_admission_counts_inflight_fsync(harness, owner):
    from agent_harness.runtime.service import Busy

    sessions = [await harness.create(owner) for _ in range(41)]
    harness.slots = asyncio.Semaphore(0)
    async with harness.journal.writer:
        jobs = [
            asyncio.create_task(harness.start(owner, s.id, "task"))
            for s in sessions[:-1]
        ]
        await asyncio.sleep(0)
        with pytest.raises(Busy):
            await harness.start(owner, sessions[-1].id, "too many")
    await asyncio.gather(*jobs)
    for event in harness.cancellations.values():
        event.set()
    harness.slots.release()
    await asyncio.gather(*harness.jobs.values())
    assert not harness.jobs and not harness.reservations
