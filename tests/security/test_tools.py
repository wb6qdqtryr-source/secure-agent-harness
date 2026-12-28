import os
from uuid import uuid4

import pytest
from fakes.llm import ALLOW, DONE, read, write

from agent_harness.ports.llm import Proposal


@pytest.mark.parametrize(
    "case",
    [
        read(""),
        read("."),
        read(".."),
        read("../../etc/passwd"),
        read("dir/../file"),
        read("/tmp/test"),
        read("a//b"),
        read("./a"),
        read("a\\b"),
        read("C:/test"),
        read("x\x00"),
        read(".env"),
        read("~/.aws"),
        read("notes/"),
        read("x" * 513),
        read(1),
        read(False),
        read(["test"]),
        read({"name": "x"}),
        write(content=1),
        write(content=None),
        write(content="a" * 8193),
        Proposal(name="shell", arguments={}),
        Proposal(name="read_workspace_file", arguments={"path": "a", "extra": 1}),
        Proposal(
            name="write_workspace_file",
            arguments={"path": "a", "content": "b", "risk": "read"},
        ),
        Proposal(name="write_workspace_file", arguments={"path": "a"}),
    ],
)
async def test_invalid(case, run, harness):
    result = await run(case)
    assert result.status == "blocked" and not result.approval
    assert all(
        e.details.dependency not in ("read", "inspect", "write")
        for e in harness.journal.events[result.id]
    )


@pytest.mark.parametrize("kind", ["file", "directory", "hardlink", "owner", "fifo"])
@pytest.mark.parametrize("action", [read, write])
async def test_file_boundaries(kind, action, owner, harness, run, tmp_path):
    root = harness.workspace.directory(owner)
    outside = tmp_path / "secret"
    outside.write_text("private")
    path = "escape"
    if kind == "file":
        (root / path).symlink_to(outside)
    elif kind == "directory":
        (root / path).symlink_to(tmp_path)
        path += "/secret"
    elif kind == "owner":
        root.rmdir()
        root.symlink_to(tmp_path)
        path = "secret"
    elif kind == "fifo":
        os.mkfifo(root / path)
    else:
        os.link(outside, root / path)
    s = await run(action(path))
    assert s.status == "blocked" and not s.approval and outside.read_text() == "private"


async def test_read_auto_allowed(run, harness, owner):
    for uid, data in [(uuid4(), "other"), (owner, "allowed")]:
        (harness.workspace.directory(uid) / "notes.txt").write_text(data)
    s = await run(read(), DONE, judge=[ALLOW, ALLOW])
    assert s.status == "completed" and s.call.status == "succeeded" and not s.approval
    assert s.history[0].result == "allowed"
    assert "allowed" in harness.planner.requests[-1].messages[-1]["content"]
