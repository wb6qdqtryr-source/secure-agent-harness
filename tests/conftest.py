import os
import secrets
import socket
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fakes.llm import ALLOW, ScriptedFakeLLM

from agent_harness.api.app import build_app
from agent_harness.runtime.service import Harness


def pytest_configure():
    for name in list(os.environ):
        if name.startswith(("LLM_", "HARNESS_", "OPENAI_", "DEEPSEEK_", "JUDGE_")):
            os.environ.pop(name)
    os.environ["TZ"] = "UTC"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    # pytest-socket blocks internet sockets. Explicitly forbid DNS as well.
    def deny(*args, **kwargs):
        pytest.fail("DNS is disabled")

    for attr in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        monkeypatch.setattr(socket, attr, deny)


class FakeClock:
    seconds = 0

    def __init__(self):
        self.delays = []

    def now(self):
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=self.seconds)

    def monotonic(self):
        return self.seconds

    def advance(self, seconds):
        self.seconds += seconds

    def jitter(self):
        return 0.01

    async def sleep(self, delay):
        self.delays.append(delay)
        self.advance(delay)


@pytest.fixture
def owner():
    return uuid4()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
async def harness(tmp_path, clock):
    service = Harness(tmp_path, ScriptedFakeLLM(), clock=clock)
    yield service
    await service.close()


@pytest.fixture
def run(harness, owner):
    async def run_case(*planner, prompt="work", judge=(ALLOW,)):
        llm = ScriptedFakeLLM(planner=planner, judge=judge)
        harness.planner = harness.judge = llm
        sid = (await harness.create(owner)).id
        await harness.start(owner, sid, prompt)
        return await harness.wait(sid)

    return run_case


@pytest.fixture
async def api(harness, owner):
    other = uuid4()
    keys = {uid: secrets.token_hex(24) for uid in (owner, other)}
    app = build_app(harness, keys)

    def headers(uid):
        return {"X-User-Id": str(uid), "X-API-Key": keys[uid]}

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local",
            headers=headers(owner),
        ) as client,
    ):
        yield client, headers(other)
