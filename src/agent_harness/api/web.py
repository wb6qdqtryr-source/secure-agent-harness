"""Browser sessions for local pairing, Mock and opt-in public HTTPS demos."""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryFile
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from agent_harness.adapters.llm.demo import DOCUMENTS, PRESETS, WEB_PATHS
from agent_harness.api.public_demo import RunQuota
from agent_harness.benchmark import report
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
    for name, content in DOCUMENTS.items():
        try:
            with (directory / name).open("x", encoding="utf-8") as file:
                file.write(content)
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


def tool_summaries(session):
    """Display only known paths and counts, never raw tool output or search terms."""
    calls = {}
    for obs in session.history:
        if obs.name in {"list_workspace_files", "search_workspace"}:
            rows = json.loads(obs.result)
            unit = "个文件" if obs.name == "list_workspace_files" else "行匹配"
            summary = f"{len(rows)} {unit}"
            if obs.name == "list_workspace_files":
                names = [r["path"] for r in rows if r["path"] in WEB_PATHS]
                if names:
                    summary += " · " + "、".join(names)
        elif obs.name == "read_workspace_file":
            summary = f"{len(obs.result.splitlines())} 行 · {len(obs.result)} 字符"
        elif obs.name == "write_workspace_file":
            summary = "文件已写入"
        else:
            summary = "记忆操作已完成"
        calls[str(obs.call_id)] = {"result": summary, "args": safe_args(obs.request)}
    if session.call:
        calls.setdefault(str(session.call.id), {"args": safe_args(session.call.args)})
    return calls


def safe_args(args):
    path = getattr(args, "path", None)
    if path in WEB_PATHS:
        if hasattr(args, "content"):
            return f"path={path} · 正文已隐藏（{len(args.content)} 字符）"
        return f"path={path}"
    if hasattr(args, "keyword"):
        return f"keyword=•••（{len(args.keyword)} 字符）"
    return "参数已隐藏" if args is None or args.model_dump() else "无参数"


def mount_web(app, harness, mock, view, decision_model, *, demo=None, origin=None):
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

    quota = RunQuota(root, demo, harness.clock) if demo else None
    if demo:
        mode = (
            "Live DeepSeek Agent"
            if demo.provider == "deepseek"
            else "Live OpenAI Agent"
        )

    # Render terminates TLS before forwarding HTTP to the container.
    render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").lower() if mock else ""
    if not re.fullmatch(r"[a-z0-9-]+\.onrender\.com", render_host):
        render_host = None
    trusted = origin or (f"https://{render_host}" if render_host else None)

    trusted_host = trusted.removeprefix("https://") if trusted else None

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
        owner = uuid4()
        value = f"{owner}.{int(time.time()) + TTL}"
        response.set_cookie(
            COOKIE,
            f"{value}.{signature(value)}",
            max_age=TTL,
            httponly=True,
            secure=secure,
            samesite="strict",
            path="/web",
        )

        return owner

    def same_origin(request: Request):
        hosts = request.headers.getlist("host")
        if len(hosts) != 1:
            raise HTTPException(403, "invalid host")
        host = hosts[0].lower()
        if trusted and host in {trusted_host, trusted_host + ":443"}:
            expected = trusted
        elif not origin and re.fullmatch(
            r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", host
        ):
            expected = str(request.base_url).rstrip("/")
        else:
            raise HTTPException(403, "untrusted host")
        origins = request.headers.getlist("origin")
        if (
            origins not in ([], [expected])
            or request.headers.getlist("sec-fetch-site") not in ([], ["same-origin"])
            or (
                request.method != "GET"
                and (
                    not origins or request.headers.getlist("x-harness-request") != ["1"]
                )
            )
        ):
            raise HTTPException(403, "origin rejected")
        request.state.secure = expected.startswith("https://")

    router = APIRouter(
        prefix="/web", dependencies=[Depends(same_origin)], include_in_schema=False
    )

    Owner = Annotated[UUID, Depends(authenticate)]

    @router.get("/benchmark/report")
    def benchmark_report(
        format: Literal["md", "html"] = "html", download: Literal["0", "1"] = "0"
    ):
        markdown = format == "md"
        render = report.render_markdown if markdown else report.render_html
        try:
            content = render(*report.read_snapshot())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(503, "benchmark snapshot unavailable") from exc
        disposition = "attachment" if markdown or download == "1" else "inline"
        return Response(
            content,
            media_type="text/markdown" if markdown else "text/html",
            headers={
                "Content-Disposition": f'{disposition}; filename="benchmark_report.{format}"',
                "Content-Security-Policy": report.CSP,
            },
        )

    @router.get("/config")
    async def config(request: Request, response: Response):
        try:
            owner = authenticate(request)
        except HTTPException:
            owner = (
                sign_in(response, secure=request.state.secure) if mock or demo else None
            )
        info = {
            "mode": mode,
            "authenticated": owner is not None,
            "presets": {
                k: PRESETS[k] for k in ("summary", "injection", "write", "memory")
            },
        }
        if quota:
            info.update(await asyncio.to_thread(quota.check, owner))
        return info

    @router.post("/pair")
    async def pair(body: Pair, response: Response):
        path = root / "pairing"
        try:
            if (
                not mock
                and not demo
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
        limits = (
            await asyncio.to_thread(quota.check, owner, reserve=True) if quota else {}
        )
        async with harness.write_locks[owner]:
            await asyncio.to_thread(seed, harness.workspace, owner)
        s = await harness.create(owner)
        task = TaskSpec(
            allowed_paths=WEB_PATHS,
            remember="记住" in body.prompt or "remember" in body.prompt.lower(),
        )
        result = view(await harness.start(owner, s.id, body.prompt, task=task))
        return {**result, **limits}

    @router.get("/sessions/{sid}")
    async def status(sid: UUID, owner: Owner):
        s = harness.get(owner, sid)
        return {
            "session": view(s),
            "audit": harness.journal.events[sid][: s.seq],
            "tools": tool_summaries(s),
        }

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
