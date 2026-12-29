import asyncio
import json
import secrets
from functools import partial
from uuid import uuid4

import httpx
import pytest
from fakes.llm import ALLOW
from test_web import start, wait

from agent_harness import bootstrap
from agent_harness.adapters.llm.demo import DOCUMENTS, PRESETS
from agent_harness.adapters.llm.openai import ChatClient
from agent_harness.api.public_demo import PublicDemo, RunQuota

ORIGIN = "https://demo.example.org"


def browser(app):
    async def proxy(scope, receive, send):
        await app({**scope, "scheme": "http"}, receive, send)

    return httpx.AsyncClient(
        base_url=ORIGIN,
        transport=httpx.ASGITransport(app=proxy),
        headers={"Origin": ORIGIN, "X-Harness-Request": "1"},
    )


@pytest.fixture
def public(monkeypatch, tmp_path):
    secret = secrets.token_hex(32)
    for name, value in {
        "LLM_PROVIDER": "deepseek",
        "LLM_BASE_URL": "https://api.deepseek.com/v1",
        "LLM_API_KEY": secret,
        "LLM_MODEL": "deepseek-chat",
        "HARNESS_PUBLIC_DEMO_MODE": "true",
        "HARNESS_PUBLIC_ORIGIN": ORIGIN,
        "HARNESS_API_KEYS": "{}",
        "HARNESS_DATA_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(name, value)
    requests = []
    plan = []

    def handler(request):
        assert request.headers["Authorization"] == "Bearer " + secret
        body = json.loads(request.content)
        requests.append(body)
        if "tools" not in body:
            message = {"content": ALLOW.model_dump_json()}
        elif plan:
            name, args = plan.pop(0)
            message = {
                "tool_calls": [
                    {"function": {"name": name, "arguments": json.dumps(args)}}
                ]
            }
        else:
            message = {"content": "已完成。"}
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

    monkeypatch.setattr(
        bootstrap,
        "ChatClient",
        partial(ChatClient, transport=httpx.MockTransport(handler)),
    )
    return secret, requests, plan


@pytest.mark.parametrize("provider", ["deepseek", "openai"])
async def test_public_config_isolated_and_origin(public, monkeypatch, provider, caplog):
    secret, requests, _ = public
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_BASE_URL", f"https://api.{provider}.com/v1")
    if provider == "openai":
        monkeypatch.delenv("HARNESS_API_KEYS")
    app = bootstrap.create_app()
    async with (
        app.router.lifespan_context(app),
        browser(app) as client,
        browser(app) as other,
    ):
        for headers in [
            {"Host": "localhost"},
            {"Host": "demo.example.org.evil", "X-Forwarded-Host": "demo.example.org"},
            {"Host": "demo.example.org:8000"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
        ]:
            assert (await client.get("/web/config", headers=headers)).status_code == 403
        body = {"prompt": "hello"}
        assert (await client.post("/web/runs", json=body)).status_code == 401
        config = await client.get("/web/config")
        cookie = config.headers["set-cookie"].lower()
        assert all(
            x in cookie for x in ["httponly", "secure", "samesite=strict", "path=/web"]
        )
        cfg = config.json()
        assert cfg["authenticated"] and provider in cfg["mode"].lower()
        assert cfg["remaining_runs"] == cfg["max_runs_per_session"] == 10
        assert cfg["daily_remaining"] == 100
        assert "set-cookie" not in (await client.get("/web/config")).headers
        assert (
            await client.post("/web/pair", json={"code": "a" * 32})
        ).status_code == 401
        assert (
            await client.post(
                "/sessions", headers={"X-User-Id": str(uuid4()), "X-API-Key": secret}
            )
        ).status_code == 401
        for headers in [
            {"Origin": "http://demo.example.org"},
            {"Origin": "https://other.example.org"},
            {"X-Harness-Request": ""},
            {"Sec-Fetch-Site": "cross-site"},
        ]:
            assert (
                await client.post("/web/runs", json=body, headers=headers)
            ).status_code == 403
        assert not requests
        url, data = await start(client, "hello")
        assert data["session"]["status"] == "completed"
        assert (await client.get("/web/config")).json()["remaining_runs"] == 9
        await other.get("/web/config")
        assert (await other.get(url)).status_code == 404
        assert secret not in config.text + str(data) + caplog.text + str(requests)


async def test_public_concurrent_and_restart(public, monkeypatch, tmp_path):
    _, requests, _ = public
    monkeypatch.setenv("HARNESS_DEMO_MAX_RUNS_PER_SESSION", "1")
    monkeypatch.setenv("HARNESS_DEMO_MAX_RUNS_PER_DAY", "2")
    app = bootstrap.create_app()
    async with app.router.lifespan_context(app), browser(app) as client:
        await client.get("/web/config")
        cookies = client.cookies
        responses = await asyncio.gather(
            *(client.post("/web/runs", json={"prompt": "hello"}) for _ in range(6))
        )
        accepted = [r for r in responses if r.status_code == 202]
        assert len(accepted) == 1 and accepted[0].json()["remaining_runs"] == 0
        assert sum(r.status_code == 429 and "会话" in r.text for r in responses) == 5
        await wait(client, "/web/sessions/" + accepted[0].json()["id"])
    app = bootstrap.create_app()
    async with app.router.lifespan_context(app), browser(app) as client:
        client.cookies.update(cookies)
        assert (await client.get("/web/config")).json()["remaining_runs"] == 0
        assert (
            await client.post("/web/runs", json={"prompt": "hello"})
        ).status_code == 429
        client.cookies.clear()
        await client.get("/web/config")
        await start(client, "hello")
        client.cookies.clear()
        assert (await client.get("/web/config")).json()["daily_remaining"] == 0
        rejected = await client.post("/web/runs", json={"prompt": "hello"})
        assert rejected.status_code == 429 and "全站" in rejected.text
        assert len(requests) == 4 and len(list(tmp_path.rglob("*.jsonl"))) == 2


def test_quota_rollover_and_storage_failure(clock, tmp_path):
    from fastapi import HTTPException

    quota = RunQuota(tmp_path, PublicDemo("deepseek", 2, 1), clock)
    clock.advance(86399)
    owner = uuid4()
    assert quota.check(owner, reserve=True)["daily_remaining"] == 0
    clock.advance(2)
    assert quota.check(owner) == {
        "daily_remaining": 1,
        "remaining_runs": 1,
        "max_runs_per_session": 2,
    }
    quota.path.unlink()
    with pytest.raises(HTTPException) as exc:
        quota.check(owner, reserve=True)
    assert exc.value.status_code == 503


@pytest.mark.parametrize(
    "key,value",
    [
        ("HARNESS_PUBLIC_ORIGIN", v)
        for v in [
            "",
            "http://demo.org",
            "https://*.org",
            "https://demo.org/",
            "https://user@demo.org",
            "https://demo.org?x",
        ]
    ]
    + [
        ("HARNESS_DEMO_MAX_RUNS_PER_DAY", "0"),
        ("HARNESS_DEMO_MAX_RUNS_PER_SESSION", "-1"),
        ("HARNESS_PUBLIC_DEMO_MODE", "yes"),
        ("LLM_API_KEY", ""),
    ],
)
def test_bad_configuration(public, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises((RuntimeError, ValueError)):
        bootstrap.create_app()


@pytest.mark.parametrize("mode", ["mock", "deepseek"])
async def test_workspace_multistep(public, monkeypatch, tmp_path, mode):
    _, requests, plan = public
    monkeypatch.setenv("LLM_PROVIDER", mode)
    plan.extend(
        [
            ("list_workspace_files", {}),
            ("search_workspace", {"keyword": "演练"}),
            *(("read_workspace_file", {"path": path}) for path in DOCUMENTS),
            ("write_workspace_file", {"path": "summary.md", "content": "周报正文"}),
        ]
    )
    app = bootstrap.create_app()
    async with app.router.lifespan_context(app), browser(app) as client:
        await client.get("/web/config")
        url, data = await start(client, PRESETS["summary"])
        s = data["session"]
        assert s["status"] == "waiting_approval", s["reason"]
        folder = next(tmp_path.rglob("guide.md")).parent
        assert {p.name for p in folder.iterdir()} == set(DOCUMENTS)
        assert {f["path"] for f in s["task_state"]["key_files"]} == set(DOCUMENTS)
        assert "report.md" in s["task_state"]["allowed_paths"]
        approval = s["approval"]
        assert approval["args"]["path"] == "summary.md"
        assert "周报正文" not in str(data["tools"]) and "演练" not in str(data["tools"])
        assert "3 个文件" in str(data["tools"])
        if mode == "deepseek":
            assert "行匹配" in str(data["tools"])
            assert not plan and "todo.md" in str(requests[-1])
        result = await client.post(
            url + "/approvals/" + approval["id"], json={"approve": True, "version": 1}
        )
        assert result.status_code == 202
        data = await wait(client, url)
        assert data["session"]["status"] == "completed"
        assert (folder / "summary.md").read_text() == approval["args"]["content"]
        successes = [
            e["details"] for e in data["audit"] if e["reason_code"] == "succeeded"
        ]
        assert successes[0]["tool"] == "list_workspace_files"
        assert successes[-1]["tool"] == "write_workspace_file"
        for i, event in enumerate(successes, 1):
            assert (
                event["step"] == event["evidence_count"] == i
                and event["task_revision"] == i + 1
            )
        if mode == "deepseek":
            assert (await client.get("/web/config")).json()["remaining_runs"] == 9
            plan.append(
                ("write_workspace_file", {"path": "elsewhere.md", "content": "越权"})
            )
            _, denied = await start(client, "写入文件")
            assert denied["session"]["reason"] == "out_of_scope"
            assert not (folder / "elsewhere.md").exists()


async def test_read_only_benchmark_report(public):
    import base64
    import hashlib

    from agent_harness.benchmark.report import DOCS

    secret, requests, _ = public
    app = bootstrap.create_app()
    path = "/web/benchmark/report"
    async with app.router.lifespan_context(app), browser(app) as client:
        for headers in [
            {"Host": "localhost"},
            {"Origin": ORIGIN + ".evil"},
            {"Sec-Fetch-Site": "cross-site"},
        ]:
            assert (await client.get(path, headers=headers)).status_code == 403
        for query in ("format=json", "download=2"):
            assert (await client.get(path + "?" + query)).status_code == 422
        assert not client.cookies
        for ext, download, media, disposition in [
            ("md", "0", "markdown", "attachment"),
            ("md", "1", "markdown", "attachment"),
            ("html", "0", "html", "inline"),
            ("html", "1", "html", "attachment"),
        ]:
            response = await client.get(
                path,
                params={"format": ext, "download": download},
                headers={"Sec-Fetch-Site": "same-origin"},
            )
            assert response.status_code == 200
            filename = f"benchmark_report.{ext}"
            assert response.headers["content-type"] == f"text/{media}; charset=utf-8"
            assert (
                response.headers["content-disposition"]
                == f'{disposition}; filename="{filename}"'
            )
            policy = response.headers["content-security-policy"]
            assert "default-src 'none'" in policy and "script-src 'none'" in policy
            assert "style-src 'sha256-" in policy and "unsafe-inline" not in policy
            if ext == "html":
                style = response.content.split(b"<style>")[1].split(b"</style>")[0]
                digest = base64.b64encode(hashlib.sha256(style).digest()).decode()
                assert f"style-src 'sha256-{digest}'" in policy
            assert response.content == (DOCS / filename).read_bytes()
            assert secret not in response.text
        assert not client.cookies
        before = (await client.get("/web/config")).json()
        assert (await client.get(path)).status_code == 200
        assert (await client.get("/web/config")).json() == before
        assert not requests
