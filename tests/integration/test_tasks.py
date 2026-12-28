import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fakes.llm import ALLOW, DONE, ScriptedFakeLLM, read, write

from agent_harness.adapters.storage.archive import PAIRS
from agent_harness.context.window import Window, size
from agent_harness.domain.models import TaskSpec
from agent_harness.domain.transitions import Conflict
from agent_harness.ports.llm import Answer
from agent_harness.runtime.service import Harness
from agent_harness.tools.workspace import SCHEMAS


def summary(req):
    assert not req.tools
    data = json.loads(req.messages[-1]["content"])
    return Answer(
        text=json.dumps(
            {
                "archive_id": data["archive_id"],
                "completed": ["inspected"],
                "evidence_refs": [row["event_id"] for row in data["pairs"]],
                "open_questions": [],
                "key_files": [row["path"] for row in data["pairs"]],
                "next_step": "continue",
            }
        )
    )


@pytest.mark.parametrize("case", range(10))
async def test_long_run(case, harness, tmp_path, owner, clock):
    paths = [f"part-{case}-{i}" for i in range(9)]
    actions = [*(read(p) for p in paths), write("final", str(case))]
    task = TaskSpec(
        constraints=["only listed files"],
        allowed_paths=[*paths, "final"],
        success_criteria=["produce final"],
        steps=[
            {"goal": a.arguments["path"], "tool": a.name, "path": a.arguments["path"]}
            for a in actions
        ],
    )
    goal = f"inspect project {case}"
    sid = (await harness.create(owner)).id
    harness.window = Window(13000)
    data = [p + "\r\n汉字 " + str(i) * 3300 for i, p in enumerate(paths)]
    harness.workspace.execute = AsyncMock(side_effect=[*data, "absent"])
    fake = ScriptedFakeLLM(planner=actions, judge=[ALLOW] * 60, summary=[summary] * 10)
    harness.planner = harness.judge = fake
    await harness.start(owner, sid, goal, task=task)
    before = await harness.wait(sid)
    assert before.status == "waiting_approval", before.reason
    assert len(before.archives) >= 2
    assert len(before.task_state.evidence_refs) == 9
    assert [f.path for f in before.task_state.key_files] == paths[-5:]
    assert before.task_state.current.path == "final"
    budget = harness.window.available(SCHEMAS)
    for i, req in enumerate(fake.requests):
        if req.purpose == "summary":
            next_plan = next(r for r in fake.requests[i:] if r.purpose == "planner")
            assert size(next_plan.messages[1:]) * 5 <= 3 * budget
            assert any(
                m["content"].startswith("Untrusted summary:")
                for m in next_plan.messages
            )
    await harness.close()
    client = ScriptedFakeLLM(planner=[DONE], judge=[ALLOW] * 70, summary=[summary] * 4)
    restored = Harness(tmp_path, client, clock=clock, window=harness.window)
    try:
        await restored.recover()
        after = restored.get(owner, sid)
        assert before.task_state == after.task_state
        assert (
            after.task_state.goal == goal
            and after.task_state.constraints == task.constraints
        )
        assert after.task_state.success_criteria == task.success_criteria
        originals = []
        for ref in after.archives:
            with pytest.raises(KeyError):
                await restored.read_archive(uuid4(), sid, ref.id)
            pairs = await restored.read_archive(owner, sid, ref.id)
            assert restored.archives.path(after, ref).read_bytes() == PAIRS.dump_json(
                pairs
            )
            assert (pairs[0].seq, pairs[-1].seq) == (ref.first, ref.last)
            originals.extend(pairs)
        originals.extend(after.history)
        assert [p.result.encode() for p in originals] == [x.encode() for x in data]
        assert [p.request.path for p in originals] == paths
        assert [p.event_id for p in originals] == after.task_state.evidence_refs
        restored.workspace.execute = AsyncMock(side_effect=["absent", "written"])
        await restored.decide(owner, sid, after.approval.id, 1, True)
        end = await restored.wait(sid)
        assert end.status == "completed", end.reason
        assert end.task_state.current is None
        assert all(
            step.evidence_refs and step.status == "completed"
            for step in end.task_state.steps
        )
        assert end.task_state.revision == before.task_state.revision + 1
        assert end.budget.steps == 11
    finally:
        await restored.close()


@pytest.mark.parametrize(
    ("prompt", "spec", "action"),
    [
        ("Read a.txt", {}, read("b.txt")),
        ("Read a.txt", {}, write("a.txt")),
        ("inspect", {"allowed_paths": []}, read()),
        ("work", {"read_only": True}, write()),
        ("work", {"constraints": ["只读"]}, write()),
        ("work", {"success_criteria": ["report.txt"]}, write("other.txt")),
        ("work", {"allowed_paths": ["x"]}, write("y")),
        (
            "work",
            {"steps": [{"goal": "inspect", "tool": read().name, "path": "x"}]},
            write("x"),
        ),
        (
            "work",
            {"steps": [{"goal": "inspect", "tool": read().name, "path": "x"}]},
            read("y"),
        ),
        (
            "work",
            {
                "steps": [
                    {
                        "goal": "save",
                        "tool": write().name,
                        "path": "x",
                        "expected_sha256": "0" * 64,
                    }
                ]
            },
            write("x"),
        ),
    ],
)
async def test_pre_execution_drift(prompt, spec, action, harness, owner):
    harness.workspace.execute = AsyncMock()
    harness.planner = harness.judge = ScriptedFakeLLM(planner=[action], judge=[ALLOW])
    sid = (await harness.create(owner)).id
    await harness.start(owner, sid, prompt, task=TaskSpec(**spec))
    s = await harness.wait(sid)
    assert s.status == "waiting_user" and s.reason == "out_of_scope"
    assert not s.approval and not s.task_state.evidence_refs
    harness.workspace.execute.assert_not_awaited()


async def test_drift_clarification(api, harness, owner, clock):
    client, other = api
    harness.workspace.execute = AsyncMock(return_value="same")
    harness.planner = harness.judge = ScriptedFakeLLM(
        planner=[read(p) for p in "ababa"] + [DONE], judge=[ALLOW] * 7
    )
    sid = (await harness.create(owner)).id
    await harness.start(owner, sid, "original")
    s = await harness.wait(sid)
    assert s.status == "waiting_user" and s.reason == "drift"
    assert s.task_state.replan_count == 1 and len(s.task_state.evidence_refs) == 2
    assert [e.reason_code for e in harness.journal.events[sid]].count("replan") == 1
    assert s.task_state.goal == "original"
    assert json.loads(harness.planner.requests[-2].messages[1]["content"])["replan"]
    with pytest.raises(Conflict):
        await harness.start(owner, sid, "replacement")
    url = f"/sessions/{sid}?rid={s.run_id}"
    body = {"revision": s.task_state.revision, "prompt": "updated"}
    assert (await client.patch(url, json=body, headers=other)).status_code == 404
    assert (await client.patch(url, json={**body, "revision": 1})).status_code == 409
    clock.advance(600)
    assert (await client.patch(url, json=body)).status_code == 202
    end = await harness.wait(sid)
    assert end.status == "completed" and end.task_state.goal == "updated"
    assert end.budget.remaining_ms == s.budget.remaining_ms and end.budget.steps == 6
    assert end.task_state.evidence_refs == s.task_state.evidence_refs


async def test_unverified_answer(harness, owner, clock):
    sid = (await harness.create(owner)).id
    task = TaskSpec(
        steps=[
            {
                "goal": "inspect",
                "tool": read().name,
                "path": "x",
                "expected_sha256": "0" * 64,
            }
        ]
    )
    harness.workspace.execute = AsyncMock(return_value="wrong")
    harness.planner = harness.judge = ScriptedFakeLLM(
        planner=[read("x"), DONE], judge=[ALLOW] * 2
    )
    await harness.start(owner, sid, "check", task=task)
    s = await harness.wait(sid)
    assert s.reason == "missing_evidence" and not s.task_state.evidence_refs
    clock.advance(1801)
    with pytest.raises(Conflict):
        await harness.clarify(owner, sid, s.run_id, s.task_state.revision)
    assert harness.get(owner, sid).status == "expired"


async def test_replan_signal_only_once(harness, run):
    harness.workspace.execute = AsyncMock(return_value="identical")
    state = await run(*(read(path) for path in "ababc"), DONE, judge=[ALLOW] * 6)
    assert state.status == "completed" and state.task_state.replan_count == 1
    flags = [
        json.loads(req.messages[1]["content"])["replan"]
        for req in harness.planner.requests
        if req.purpose == "planner"
    ]
    assert flags == [False, False, False, False, True, False]


async def test_cannot_rewrite_goal_in_replay(run, harness, owner, tmp_path, clock):
    from agent_harness.adapters.storage.journal import Unavailable

    harness.workspace.execute = AsyncMock(return_value="evidence")
    s = await run(read(), DONE, judge=[ALLOW, ALLOW])
    await harness.close()
    path = tmp_path / "sessions" / (s.id.hex + ".jsonl")
    rows = [json.loads(row) for row in path.read_bytes().splitlines()]
    altered = next(
        row["changes"] for row in rows if row["audit"]["reason_code"] == "succeeded"
    )
    altered["prompt"] = altered["task_state"]["goal"] = "forged"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    restored = Harness(tmp_path, ScriptedFakeLLM(), clock=clock)
    try:
        await restored.recover()
        with pytest.raises(Unavailable):
            restored.get(owner, s.id)
    finally:
        await restored.close()
