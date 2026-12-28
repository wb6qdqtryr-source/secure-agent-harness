import json
import os
import secrets
from uuid import uuid4

import httpx
import pytest
from fakes.llm import ALLOW

from agent_harness.adapters.llm.openai import ENDPOINTS, ChatClient
from agent_harness.ports.llm import Answer, Request
from agent_harness.tools import worker
from agent_harness.tools.workspace import SCHEMAS


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
@pytest.mark.parametrize("purpose", ["memory", "summary"])
async def test_no_tools_for_auxiliary_clients(provider, purpose):
    expected = ALLOW if purpose == "memory" else Answer(text='{"completed":[]}')

    def handler(request):
        body = json.loads(request.content)
        assert "tools" not in body and body["model"] == purpose
        assert body["response_format"] == {"type": "json_object"}
        text = ALLOW.model_dump_json() if purpose == "memory" else expected.text
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]},
        )

    client = ChatClient(
        provider,
        ENDPOINTS[provider][0],
        secrets.token_hex(24),
        "main",
        transport=httpx.MockTransport(handler),
        summary_model="summary",
        memory_model="memory",
    )
    try:
        # The provider adapter must also enforce the boundary on an overprivileged request.
        assert await client.complete(Request(purpose, [], 2, SCHEMAS)) == expected
    finally:
        await client.aclose()


def test_worker_without_xattr(monkeypatch, tmp_path):
    for name in ("setxattr", "getxattr", "listxattr"):
        monkeypatch.delattr(os, name, raising=False)
    req = {
        "root": str(tmp_path),
        "path": "记录.txt",
        "content": "a\n汉字",
        "key": str(uuid4()),
    }
    for _ in range(2):
        version = worker.execute({**req, "op": "inspect"})
        assert worker.execute({**req, "op": "write", "expected": version}) == "written"
        assert worker.execute({**req, "op": "read"}) == req["content"]
        assert worker.execute({**req, "op": "confirm"}) is False
