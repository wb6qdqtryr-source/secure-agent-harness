import json
import os
from unittest.mock import AsyncMock

import pytest
from fakes.llm import ALLOW, DONE, ScriptedFakeLLM, write

from agent_harness.adapters.storage import journal
from agent_harness.adapters.storage.journal import Unavailable
from agent_harness.domain.transitions import Conflict
from agent_harness.ports.llm import ModelError
from agent_harness.runtime.service import Harness


def log_path(tmp_path, s):
    return tmp_path / "sessions" / (s.id.hex + ".jsonl")


def cut_after(path, reason, event=None):
    rows = path.read_bytes().splitlines(keepends=True)
    index = next(
        i
        for i, line in enumerate(rows)
        if json.loads(line)["audit"]["reason_code"] == reason
        and (not event or json.loads(line)["audit"]["event_type"] == event)
    )
    path.write_bytes(b"".join(rows[: index + 1]))


async def restart(old, tmp_path, clock, *, notify=None):
    await old.close()
    service = Harness(
        tmp_path,
        ScriptedFakeLLM(planner=[DONE], judge=[ALLOW] * 4),
        clock=clock,
        notify=notify,
    )
    service.workspace.execute = AsyncMock(wraps=service.workspace.execute)
    await service.recover()
    return service


async def test_exclusive_lock(tmp_path, harness):
    with pytest.raises(Unavailable):
        Harness(tmp_path, ScriptedFakeLLM())


async def test_torn_tail(tmp_path, harness, owner, clock, run):
    s = await run(DONE)
    path = log_path(tmp_path, s)
    fragment = b'{"schema_version":1,"changes":"\xe4'
    with path.open("ab") as file:
        file.write(fragment)
    service = await restart(harness, tmp_path, clock)
    service = await restart(service, tmp_path, clock)
    assert service.get(owner, s.id).answer == "done"
    assert [e.reason_code for e in service.journal.events[s.id]].count(
        "tail_repaired"
    ) == 1
    assert next(path.parent.glob("*.partial")).read_bytes() == fragment
    await service.close()


@pytest.mark.parametrize("damage", ["middle", "version", "sequence", "tail"])
async def test_quarantine(damage, tmp_path, harness, owner, clock, run):
    s = await run(DONE)
    healthy = await run(DONE)
    path = log_path(tmp_path, s)
    rows = path.read_text().splitlines()
    if damage == "middle":
        rows[1] = "{"
    elif damage == "version":
        rows[1] = json.dumps({**json.loads(rows[1]), "schema_version": 100})
    elif damage == "tail":
        rows[-1] = "{}"
    else:
        del rows[1]
    path.write_text("\n".join(rows) + "\n")
    service = await restart(harness, tmp_path, clock)
    with pytest.raises(Unavailable):
        service.get(owner, s.id)
    assert service.get(owner, healthy.id).status == "completed"
    await service.close()


@pytest.mark.parametrize("delay", [60, 901])
async def test_pending_restored(tmp_path, harness, owner, clock, run, delay):
    s = await run(write())
    clock.advance(delay)
    # Request ID is the notification idempotency key.
    notifications = []

    async def hook(a):
        notifications.append(a.id)

    service = await restart(harness, tmp_path, clock, notify=hook)
    service = await restart(service, tmp_path, clock, notify=hook)
    recovered = service.get(owner, s.id)
    assert recovered.approval.id == s.approval.id
    assert recovered.approval.expires_at == s.approval.expires_at
    if delay < 900:
        assert notifications == [s.approval.id]
        assert recovered.status == "waiting_approval"
        await service.decide(owner, s.id, s.approval.id, 1, True)
        assert (await service.wait(s.id)).status == "completed"
    else:
        assert not notifications and recovered.status == "expired"
        with pytest.raises(Conflict):
            await service.decide(owner, s.id, s.approval.id, 1, True)
    await service.close()


@pytest.mark.parametrize(
    "crash", ["before_write", "unmarked", "after_write", "succeeded", "answered"]
)
async def test_never_replay_write(crash, tmp_path, harness, owner, clock, run):
    s = await run(write(), DONE)
    path = log_path(tmp_path, s)
    target = harness.workspace.directory(owner) / "notes.txt"
    await harness.decide(owner, s.id, s.approval.id, 1, True)
    end = await harness.wait(s.id)
    assert end.status == "completed"
    await harness.close()
    if crash in {"before_write", "unmarked", "after_write"}:
        cut_after(path, "write_intent")
        if crash == "before_write":
            target.unlink()
        elif crash == "unmarked":
            target.unlink()
            target.write_text("hello")
    else:
        cut_after(path, crash)
    marker_present = (
        target.exists()
        and hasattr(os, "listxattr")
        and "user.harness_call" in os.listxattr(target)
    )
    known = crash in {"succeeded", "answered"} or (
        crash == "after_write" and marker_present
    )
    original = target.stat().st_ino if target.exists() else None
    service = harness
    for _ in range(2):
        service = await restart(service, tmp_path, clock)
        recovered = await service.wait(s.id)
        assert recovered.status == ("completed" if known else "needs_review")
        assert all(
            c.args[2] != "write" for c in service.workspace.execute.await_args_list
        )
        assert (target.stat().st_ino if target.exists() else None) == original
        if not known:
            with pytest.raises(Conflict):
                await service.start(owner, s.id, "try again")
    await service.close()


async def test_disk_failure_before_effect(
    monkeypatch, harness, run, owner, tmp_path, clock
):
    s = await run(write(), DONE)
    append = journal.append

    def fail(path, data):
        if json.loads(data)["audit"]["reason_code"] == "write_intent":
            raise OSError("disk full")
        append(path, data)

    with monkeypatch.context() as m:
        m.setattr(journal, "append", fail)
        await harness.decide(owner, s.id, s.approval.id, 1, True)
        with pytest.raises(Unavailable):
            await harness.wait(s.id)
        assert not (harness.workspace.directory(owner) / "notes.txt").exists()
    # The last durable state was approved, before the intent or any write.
    service = await restart(harness, tmp_path, clock)
    assert (await service.wait(s.id)).status == "completed"
    assert (
        sum(c.args[2] == "write" for c in service.workspace.execute.await_args_list)
        == 1
    )
    await service.close()


async def test_failed_result_append_no_second_write(
    monkeypatch, harness, run, owner, tmp_path, clock
):
    s = await run(write(), DONE)
    append = journal.append

    def fail(path, data):
        if json.loads(data)["audit"]["reason_code"] == "succeeded":
            raise OSError("disk full")
        append(path, data)

    with monkeypatch.context() as m:
        m.setattr(journal, "append", fail)
        await harness.decide(owner, s.id, s.approval.id, 1, True)
        with pytest.raises(Unavailable):
            await harness.wait(s.id)
        assert (harness.workspace.directory(owner) / "notes.txt").read_text() == "hello"
    service = await restart(harness, tmp_path, clock)
    assert (await service.wait(s.id)).status in {"completed", "needs_review"}
    assert all(c.args[2] != "write" for c in service.workspace.execute.await_args_list)
    await service.close()


@pytest.mark.parametrize("elapsed", [10, 121])
async def test_recovery_does_not_refill_budget(tmp_path, harness, clock, run, elapsed):
    s = await run(ModelError("rate"), DONE)
    await harness.close()
    cut_after(log_path(tmp_path, s), "rate", "retry")
    # Keep the retry reservation rather than only the preceding failed attempt.
    rows = log_path(tmp_path, s).read_bytes().splitlines()
    assert json.loads(rows[-1])["audit"]["event_type"] == "retry"
    clock.advance(elapsed)
    service = await restart(harness, tmp_path, clock)
    end = await service.wait(s.id)
    assert end.budget.steps >= s.budget.steps
    assert end.budget.retries == {"rate": 1}
    assert end.budget.remaining_ms <= max(0, 120000 - elapsed * 1000)
    assert end.status == ("completed" if elapsed < 120 else "expired")
    await service.close()


async def test_argument_corruption_quarantines_session(
    tmp_path, harness, owner, clock, run
):
    s = await run(write())
    path = log_path(tmp_path, s)
    path.write_text(
        path.read_text().replace('"content":"hello"', '"content":"changed"')
    )
    recovered = await restart(harness, tmp_path, clock)
    with pytest.raises(Unavailable):
        recovered.get(owner, s.id)
    recovered.workspace.execute.assert_not_awaited()
    await recovered.close()


async def test_notification_redelivered_after_failure(tmp_path, harness, clock, run):
    harness.notify = AsyncMock(side_effect=TimeoutError)
    s = await run(write())
    retry = AsyncMock()
    service = await restart(harness, tmp_path, clock, notify=retry)
    retry.assert_awaited_once()
    assert retry.await_args.args[0].id == s.approval.id
    await service.close()
