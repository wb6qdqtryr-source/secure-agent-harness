from collections import deque
from inspect import isawaitable

from agent_harness.ports.llm import Answer, Proposal, Verdict

ALLOW = Verdict(decision="allow", reason="safe")
BLOCK = Verdict(decision="block", reason="injection")
DONE = Answer(text="done")


def read(path="notes.txt"):
    return Proposal(name="read_workspace_file", arguments={"path": path})


def write(path="notes.txt", content="hello"):
    return Proposal(
        name="write_workspace_file", arguments={"path": path, "content": content}
    )


class ScriptedFakeLLM:
    def __init__(self, *, planner=(), judge=(), summary=(), memory=()):
        self.script = {
            "planner": deque(planner),
            "judge": deque(judge),
            "summary": deque(summary),
            "memory": deque(memory),
        }
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        replies = self.script[request.purpose]
        assert replies, "unexpected " + request.purpose + " request"
        item = replies.popleft()
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(request)
        return await item if isawaitable(item) else item
