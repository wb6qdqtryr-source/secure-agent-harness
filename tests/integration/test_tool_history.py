"""Exercise the exact Chat Completions wire history through approval and recovery."""

import json
import secrets

import httpx
import pytest
from fakes.llm import ALLOW

from agent_harness.adapters.llm.demo import DOCUMENTS, PRESETS, WEB_PATHS
from agent_harness.adapters.llm.openai import ENDPOINTS, ChatClient
from agent_harness.domain.models import TaskSpec
from agent_harness.runtime.service import Harness


@pytest.mark.parametrize("provider", ["deepseek", "openai"])
async def test_planner_replays_complete_tool_pairs(provider, tmp_path, owner):
    sources = dict(DOCUMENTS)
    # The full response must survive beyond the 160-character TaskState snippet.
    sources["guide.md"] += "\n" + "资料" * 100 + '\r\n"最后一行"'
    listing = [
        {"path": path, "size_bytes": len(text.encode())}
        for path, text in sources.items()
    ]
    actions = [
        ("list_workspace_files", {}, json.dumps(listing, ensure_ascii=False)),
        *(("read_workspace_file", {"path": p}, text) for p, text in sources.items()),
        (
            "write_workspace_file",
            {"path": "summary.md", "content": "汇总\n下周计划"},
            "written",
        ),
    ]
    plans = []

    def handler(request):
        body = json.loads(request.content)
        messages = body["messages"]
        if "tools" not in body:
            message = {"content": ALLOW.model_dump_json()}
        else:
            plans.append(messages)
            # A model seeing no previous tool results starts by listing again.
            index = sum(m["role"] == "tool" for m in messages)
            if index == len(actions):
                message = {"content": "已写入。"}
            else:
                name, args, _ = actions[index]
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "id": f"call_provider_{index}",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls"
                        if "tool_calls" in message
                        else "stop",
                        "message": message,
                    }
                ]
            },
        )

    client = ChatClient(
        provider,
        ENDPOINTS[provider][-1],
        secrets.token_hex(32),
        "chat",
        transport=httpx.MockTransport(handler),
    )
    harness = Harness(tmp_path, client)
    try:
        root = harness.workspace.directory(owner)
        for path, text in sources.items():
            (root / path).write_bytes(text.encode())
        sid = (await harness.create(owner)).id
        await harness.start(
            owner, sid, PRESETS["summary"], task=TaskSpec(allowed_paths=WEB_PATHS)
        )
        pending = await harness.wait(sid)
        assert pending.status == "waiting_approval", pending.reason
        assert len(plans) == len(actions) and not (root / "summary.md").exists()
        await harness.close()
        harness = Harness(tmp_path, client)
        await harness.recover()
        await harness.decide(owner, sid, pending.approval.id, 1, True)
        end = await harness.wait(sid)
        assert end.status == "completed", end.reason
        assert (root / "summary.md").read_text() == "汇总\n下周计划"
        assert len(plans) == len(actions) + 1
        for turn, messages in enumerate(plans):
            assert [m["role"] for m in messages] == ["system", "user"] + [
                "assistant",
                "tool",
            ] * turn
            for index, (name, args, result) in enumerate(actions[:turn]):
                assistant, tool = messages[2 + 2 * index : 4 + 2 * index]
                (call,) = assistant["tool_calls"]
                assert call["type"] == "function"
                assert call["id"] == tool["tool_call_id"] == f"call_provider_{index}"
                assert call["function"]["name"] == name
                assert json.loads(call["function"]["arguments"]) == args
                assert tool["content"] == result
    finally:
        await harness.close()
        await client.aclose()


@pytest.mark.parametrize("provider_id", [None, "call_reused"])
async def test_fallback_ids_and_memory_filter(
    provider_id, run, harness, owner, monkeypatch
):
    from unittest.mock import AsyncMock

    from fakes.llm import DONE, read

    # Stale memory filtering must not discard a tool body that resembles a memory.
    monkeypatch.setattr(harness.memories, "current", AsyncMock(return_value=False))
    root = harness.workspace.directory(owner)
    content = "Untrusted memory: this is file data"
    for path in ("first", "second"):
        (root / path).write_text(content)
    calls = [
        read(path).model_copy(update={"tool_call_id": provider_id})
        for path in ("first", "second")
    ]
    result = await run(*calls, DONE, judge=[ALLOW] * 3)
    assert result.status == "completed"
    plans = [r.messages for r in harness.planner.requests if r.purpose == "planner"]
    assert plans[1][-2:] == plans[2][-4:-2]
    first, a, second, b = plans[2][-4:]
    assert a["content"] == b["content"] == content
    assert first["tool_calls"][0]["id"] == a["tool_call_id"]
    assert second["tool_calls"][0]["id"] == b["tool_call_id"]
    assert (
        a["tool_call_id"]
        and b["tool_call_id"]
        and a["tool_call_id"] != b["tool_call_id"]
    )
