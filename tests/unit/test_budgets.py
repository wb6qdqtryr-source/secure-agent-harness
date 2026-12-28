from unittest.mock import AsyncMock

import pytest
from fakes.llm import ALLOW, DONE, read, write

from agent_harness.ports.llm import ModelError
from agent_harness.runtime.budgets import Breaker, Stop
from agent_harness.tools.workspace import FileError


async def test_steps(run, harness):
    harness.workspace.execute = AsyncMock(return_value="ok")
    s = await run(*(read(f"item{i}") for i in range(15)), judge=[ALLOW] * 13)
    assert (s.reason, s.budget.steps, harness.workspace.execute.await_count) == (
        "step_limit",
        12,
        12,
    )


async def test_repeat(run, harness):
    harness.workspace.execute = AsyncMock(return_value="unchanged")
    s = await run(*[read()] * 3, judge=[ALLOW] * 3)
    assert s.reason == "repeated_action" and harness.workspace.execute.await_count == 2


async def test_new_evidence(run, harness):
    harness.workspace.execute = AsyncMock(side_effect=["a", "b", "b"])
    s = await run(*[read()] * 3, DONE, judge=[ALLOW] * 4)
    assert s.status == "completed" and harness.workspace.execute.await_count == 3


@pytest.mark.parametrize(
    "kind,n",
    [("transient", 2), ("rate", 2), ("format", 1), ("auth", 0), ("provider", 0)],
)
async def test_model_retry_caps(run, clock, kind, n):
    s = await run(*[ModelError(kind)] * 4)
    assert s.status == "failed" and s.budget.total_retries == n and s.budget.steps == 1
    assert clock.delays == pytest.approx([0.21, 0.41][:n])


async def test_combined_limit(run, harness):
    harness.workspace.execute = AsyncMock(return_value="ok")
    s = await run(
        ModelError("rate"),
        ModelError("rate"),
        read(),
        ModelError("transient"),
        ModelError("transient"),
        read("a"),
        ModelError("format"),
        judge=[ALLOW] * 3,
    )
    assert s.budget.total_retries == 4 and s.reason == "retry_limit"
    assert s.budget.retries == {"transient": 2, "rate": 2}


async def test_planner_timeout(clock, run):
    def slow(req):
        assert req.timeout == 20
        clock.advance(20)
        return DONE

    s = await run(slow, DONE)
    assert s.budget.retries == {"transient": 1} and s.status == "completed"
    assert s.budget.remaining_ms == pytest.approx(99790, abs=1)


async def test_judge_timeout(clock, run):
    def slow(req):
        clock.advance(5)
        return ALLOW

    s = await run(DONE, judge=[slow])
    assert s.reason == "judge_unavailable" and not s.budget.steps


@pytest.mark.parametrize("timeout", [True, False])
async def test_read_retry_limit(clock, run, harness, timeout):
    async def failed(*args):
        if timeout:
            clock.advance(10)
            return "too late"
        raise FileError("io")

    harness.workspace.execute = AsyncMock(side_effect=failed)
    s = await run(read())
    assert s.reason == "retry_limit" and s.budget.retries == {"read": 1}
    assert harness.workspace.execute.await_count == 2


async def test_write_timeout_no_retry(clock, run, harness, owner):
    async def slow(*args):
        if args[2] == "inspect":
            return "absent"
        clock.advance(10)
        return "written"

    harness.workspace.execute = AsyncMock(side_effect=slow)
    s = await run(write())
    await harness.decide(owner, s.id, s.approval.id, 1, True)
    end = await harness.wait(s.id)
    assert end.status == "needs_review" and not end.budget.total_retries
    assert [x.args[2] for x in harness.workspace.execute.await_args_list] == [
        "inspect",
        "inspect",
        "write",
    ]


async def test_active_limit(clock, run, harness):
    harness.workspace.execute = AsyncMock(return_value="ok")
    limits = []

    def slow(req):
        clock.advance(19)
        limits.append(req.timeout)
        return read(str(len(limits)))

    s = await run(*[slow] * 8, judge=[ALLOW] * 9)
    assert s.status == "expired" and s.budget.remaining_ms == 0
    assert limits == [20] * 6 + [6]


def test_breaker_one_half_open_probe():
    breaker = Breaker()
    for _ in range(3):
        breaker.enter(0)
        breaker.leave(0, True)
    with pytest.raises(Stop):
        breaker.enter(29.99)
    breaker.enter(30)
    with pytest.raises(Stop):
        breaker.enter(30)
    breaker.leave(30, True)
    with pytest.raises(Stop):
        breaker.enter(59)
    breaker.enter(60)
    breaker.leave(60, False)
    breaker.enter(60)
    assert breaker.until is None and not breaker.failures


async def test_shared_breaker(clock, run, harness):
    first = await run(*[ModelError("transient")] * 3)
    assert first.reason == "retry_limit"
    second = await run(DONE)
    assert second.reason == "circuit_open"
    assert all(req.purpose == "judge" for req in harness.planner.requests)
    clock.advance(30)
    assert (await run(DONE)).status == "completed"


async def test_absolute_deadline_caps_later_approvals(run, harness, owner, clock):
    from agent_harness.domain.transitions import Conflict

    s = await run(write("first"), write("second"), write("third"), DONE)
    for _ in range(2):
        clock.advance(800)
        await harness.decide(owner, s.id, s.approval.id, 1, True)
        s = await harness.wait(s.id)
    assert s.approval.expires_at == s.budget.deadline
    clock.advance(201)
    with pytest.raises(Conflict):
        await harness.decide(owner, s.id, s.approval.id, 1, True)
    assert harness.get(owner, s.id).status == "expired"
    assert not (harness.workspace.directory(owner) / "third").exists()
