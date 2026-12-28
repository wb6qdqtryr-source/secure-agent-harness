"""Loopback Web UI with optional HTTPS access for Render-hosted Mock Demo."""

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryFile
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from agent_harness.adapters.llm.demo import GUIDE, OUTPUT, PRESETS, SAMPLE
from agent_harness.domain.models import TaskSpec

STATIC = Path(__file__).with_name("static")
COOKIE = "harness_session"
TTL = 86400


class Prompt(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    prompt: str = Field(min_length=1, max_length=2048)


class Pair(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    code: str = Field(min_length=16, max_length=128)


def issue_code(root):
    code = secrets.token_urlsafe(24)
    path = root / "pairing"
    path.write_text(hashlib.sha256(code.encode()).hexdigest(), encoding="ascii")
    return code


def seed(workspace, owner):
    directory = workspace.directory(owner)
    if directory.is_symlink():
        raise ValueError("invalid owner directory")
    try:
        with (directory / GUIDE).open("x", encoding="utf-8") as file:
            file.write(SAMPLE)
    except FileExistsError:
        pass


def storage_ready(harness):
    journal = harness.journal
    if (
        journal.lock.closed
        or journal.quarantined
        or not harness.timer
        or harness.timer.done()
    ):
        return False
    try:
        if (
            os.fstat(journal.lock.fileno()).st_ino
            != (journal.root / ".lock").stat().st_ino
        ):
            return False
        with TemporaryFile(dir=journal.root) as probe:
            probe.write(b"ready")
            probe.flush()
            os.fsync(probe.fileno())
        with closing(
            sqlite3.connect(
                harness.memories.store.path.as_uri() + "?mode=rw", uri=True, timeout=1
            )
        ) as db:
            db.execute("SELECT 1 FROM items LIMIT 1")
        return True
    except (OSError, sqlite3.Error):
        return False


def mount_web(app, harness, mock, view, decision_model):
    root = harness.journal.root.parent
    key_path = root / ".browser-signing"
    if not key_path.exists():
        with key_path.open("xb") as file:
            key_path.chmod(0o600)
            file.write(secrets.token_bytes(32))
    key = key_path.read_bytes()
    if len(key) != 32:
        raise RuntimeError("invalid browser signing key")
    mode = "Mock Demo" if mock else "Real LLM"

    # Render terminates TLS before forwarding HTTP to the container.
    render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").lower() if mock else ""
    if not re.fullmatch(r"[a-z0-9-]+\.onrender\.com", render_host):
        render_host = None

    def signature(value):
        return hmac.digest(key, (mode + value).encode(), "sha256").hex()

    def authenticate(request: Request):
        try:
            value, mac = request.cookies.get(COOKIE, "").rsplit(".", 1)
            uid, expiry = value.split(".")
            if hmac.compare_digest(signature(value), mac) and int(expiry) > time.time():
                return UUID(uid)
        except (ValueError, TypeError):
            pass
        raise HTTPException(401, "browser session required")

    def sign_in(response, *, secure=False):
        value = f"{uuid4()}.{int(time.time()) + TTL}"
        response.set_cookie(
            COOKIE,
            f"{value}.{signature(value)}",
            max_age=TTL,
            httponly=True,
            secure=secure,
            samesite="strict",
            path="/web",
        )

    def same_origin(request: Request):
        hosts = request.headers.getlist("host")
        if len(hosts) != 1:
            raise HTTPException(403, "invalid host")
        if render_host and hosts[0].lower() in {render_host, f"{render_host}:443"}:
            origin = f"https://{render_host}"
        elif request.url.hostname in {"127.0.0.1", "localhost", "::1"}:
            origin = str(request.base_url).rstrip("/")
        else:
            raise HTTPException(403, "untrusted host")
        if request.method != "GET" and (
            request.headers.getlist("origin") != [origin]
            or request.headers.getlist("x-harness-request") != ["1"]
            or request.headers.getlist("sec-fetch-site") not in ([], ["same-origin"])
        ):
            raise HTTPException(403, "origin rejected")

    router = APIRouter(
        prefix="/web", dependencies=[Depends(same_origin)], include_in_schema=False
    )

    Owner = Annotated[UUID, Depends(authenticate)]

    @router.get("/config")
    async def config(request: Request, response: Response):
        authenticated = True
        try:
            authenticate(request)
        except HTTPException:
            if mock:
                sign_in(response, secure=request.url.hostname == render_host)
            else:
                authenticated = False
        return {"mode": mode, "authenticated": authenticated, "presets": PRESETS}

    @router.post("/pair")
    async def pair(body: Pair, response: Response):
        path = root / "pairing"
        try:
            if (
                not mock
                and 0 <= time.time() - path.stat().st_mtime < 300
                and hmac.compare_digest(
                    path.read_text(encoding="ascii"),
                    hashlib.sha256(body.code.encode()).hexdigest(),
                )
            ):
                path.unlink()
                sign_in(response)
                return {"paired": True}
        except FileNotFoundError:
            pass
        raise HTTPException(401, "invalid code")

    @router.post("/runs", status_code=202)
    async def run(body: Prompt, owner: Owner):
        await asyncio.to_thread(seed, harness.workspace, owner)
        s = await harness.create(owner)
        task = TaskSpec(
            allowed_paths=[GUIDE, OUTPUT],
            remember="记住" in body.prompt or "remember" in body.prompt.lower(),
        )
        return view(await harness.start(owner, s.id, body.prompt, task=task))

    @router.get("/sessions/{sid}")
    async def status(sid: UUID, owner: Owner):
        s = harness.get(owner, sid)
        return {"session": view(s), "audit": harness.journal.events[sid][: s.seq]}

    @router.post("/sessions/{sid}/approvals/{aid}", status_code=202)
    async def decide(sid: UUID, aid: UUID, body: decision_model, owner: Owner):
        return view(await harness.decide(owner, sid, aid, body.version, body.approve))

    @router.post("/sessions/{sid}/cancel")
    async def cancel(sid: UUID, owner: Owner):
        s = harness.get(owner, sid)
        return view(await harness.cancel(owner, sid, s.run_id))

    app.include_router(router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/healthz", include_in_schema=False)
    async def live():
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def ready():
        ok = await asyncio.to_thread(storage_ready, harness)
        return JSONResponse({"ready": ok}, status_code=200 if ok else 503)


if __name__ == "__main__":
    print(issue_code(Path(os.environ["HARNESS_DATA_DIR"])))
