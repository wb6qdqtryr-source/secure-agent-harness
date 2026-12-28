import json
import secrets

import httpx
import pytest
from fakes.llm import ALLOW, DONE, ScriptedFakeLLM, read

from agent_harness.adapters.llm.openai import ENDPOINTS, ChatClient
from agent_harness.bootstrap import create_app
from agent_harness.ports.llm import ModelError, Request
from agent_harness.tools.workspace import SCHEMAS


@pytest.mark.parametrize("provider", ["openai", "deepseek", "fake"])
async def test_contract(provider):
    secret = secrets.token_hex(32)
    responses = [
        {"content": ALLOW.model_dump_json()},
        {
            "tool_calls": [
                {
                    "type": "function",
                    "function": {
                        "name": "read_workspace_file",
                        "arguments": '{"path":"notes.txt"}',
                    },
                }
            ]
        },
        {"content": "done"},
    ]

    def handler(request):
        body = json.loads(request.content)
        assert str(request.url) == ENDPOINTS[provider][-1] + "/chat/completions"
        assert request.headers["Authorization"] == "Bearer " + secret
        assert request.extensions["timeout"]["read"] == 3
        assert body["messages"] == [{"role": "user", "content": "data"}]
        if body["model"] == "judge":
            assert "tools" not in body and body["response_format"] == {
                "type": "json_object"
            }
        else:
            assert body["model"] == "main"
            assert {t["function"]["name"] for t in body["tools"]} == {
                "read_workspace_file",
                "write_workspace_file",
                "list_workspace_files",
                "search_workspace",
            }
            assert all(
                not t["function"]["parameters"]["additionalProperties"]
                for t in body["tools"]
            )
        message = responses.pop(0)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": message,
                        "finish_reason": "tool_calls"
                        if "tool_calls" in message
                        else "stop",
                    }
                ]
            },
        )

    if provider == "fake":
        client = ScriptedFakeLLM(judge=[ALLOW], planner=[read(), DONE])
    else:
        client = ChatClient(
            provider,
            ENDPOINTS[provider][-1],
            secret,
            "main",
            "judge",
            transport=httpx.MockTransport(handler),
        )
    for purpose, expected in [("judge", ALLOW), ("planner", read()), ("planner", DONE)]:
        req = Request(
            purpose,
            [{"role": "user", "content": "data"}],
            3,
            SCHEMAS if purpose == "planner" else (),
        )
        assert await client.complete(req) == expected
    if provider != "fake":
        await client.aclose()


@pytest.mark.parametrize(
    "status,kind",
    [
        (401, "auth"),
        (403, "auth"),
        (429, "rate"),
        (500, "transient"),
        (408, "transient"),
        (400, "provider"),
        (302, "provider"),
        (200, "format"),
        (None, "transient"),
    ],
)
async def test_error_mapping(status, kind, caplog):
    secret = secrets.token_hex(24)

    def handler(request):
        if not status:
            raise httpx.ReadTimeout(secret)
        return httpx.Response(
            status, text=secret, headers={"location": "https://other.invalid/"}
        )

    client = ChatClient(
        "deepseek",
        ENDPOINTS["deepseek"][0],
        secret,
        "model",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ModelError) as error:
        await client.complete(Request("planner", [], 1))
    assert error.value.kind == kind
    assert secret not in str(error.value) + caplog.text
    assert error.value.__context__ is None
    await client.aclose()


@pytest.mark.parametrize(
    "message",
    [
        {"content": '{"decision":"allow"}'},
        {"content": '{"decision":"block","decision":"allow","reason":"safe"}'},
        {"content": '{"decision":"allow","reason":"safe","metadata":true}'},
        {
            "content": ALLOW.model_dump_json(),
            "tool_calls": [{"name": "write_workspace_file"}],
        },
    ],
)
async def test_judge_rejects_invalid_structure(message):
    def handler(request):
        assert "tools" not in json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": message}]}
        )

    client = ChatClient(
        "openai",
        ENDPOINTS["openai"][0],
        secrets.token_hex(24),
        "model",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ModelError):
        await client.complete(Request("judge", [], 1, SCHEMAS))
    await client.aclose()


@pytest.mark.parametrize(
    "url",
    [
        "http://api.openai.com/v1",
        "https://api.openai.com@evil.invalid",
        "https://api.openai.com/v1?key=bad",
    ],
)
def test_endpoint(url):
    with pytest.raises(ValueError):
        ChatClient("openai", url, secrets.token_hex(24), "model")


def test_no_implicit_real_client():
    with pytest.raises(RuntimeError):
        create_app()


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
async def test_configured_app_lifespan(provider, tmp_path, monkeypatch):
    from uuid import uuid4

    uid = str(uuid4())
    key = secrets.token_hex(32)
    config = {
        "LLM_PROVIDER": provider,
        "LLM_MODEL": "main",
        "JUDGE_MODEL": "judge",
        "LLM_API_KEY": secrets.token_hex(32),
        "LLM_BASE_URL": ENDPOINTS[provider][-1],
        "HARNESS_API_KEYS": json.dumps({uid: key}),
        "HARNESS_DATA_DIR": str(tmp_path),
    }
    for name, value in config.items():
        monkeypatch.setenv(name, value)
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://offline"
        ) as client,
    ):
        response = await client.post(
            "/sessions", headers={"X-User-Id": uid, "X-API-Key": key}
        )
        assert response.status_code == 201
        assert response.json()["owner_id"] == uid
        assert len(app.openapi()["paths"]) == 6
