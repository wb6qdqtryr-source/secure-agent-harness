import hmac
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from agent_harness.adapters.storage.journal import Unavailable
from agent_harness.domain.transitions import Conflict
from agent_harness.runtime.service import Busy, Harness


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    prompt: str = Field(min_length=1, max_length=8192)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    approve: bool
    version: int = Field(ge=1)


def view(s):
    result = s.model_dump(
        mode="json", exclude={"prompt", "history", "call", "approval"}
    )
    if s.pending_approval_id:
        result["approval"] = {
            **s.approval.model_dump(mode="json"),
            "tool": s.call.name,
            "args": s.call.args.model_dump(),
        }
    return result


def build_app(harness: Harness, keys: dict[UUID, str], *, close_client=None):
    if (
        not keys
        or any(
            not isinstance(k, str)
            or not k.isascii()
            or len(k) < 24
            or not k.isprintable()
            or k != k.strip()
            for k in keys.values()
        )
        or len(set(keys.values())) != len(keys)
    ):
        raise ValueError("configure distinct user keys of at least 24 ASCII characters")
    keys = keys.copy()
    harness.guard.secrets += tuple(keys.values())

    @asynccontextmanager
    async def lifespan(app):
        try:
            await harness.recover()
            yield
        finally:
            await harness.close()
            if close_client:
                await close_client()

    app = FastAPI(lifespan=lifespan, debug=False)

    @app.middleware("http")
    async def limits(request: Request, call_next):
        if request.method == "POST":
            size = request.headers.get("content-length")
            if (
                not size
                or not size.isascii()
                or not size.isdigit()
                or len(size) > 5
                or int(size) > 65536
                or "transfer-encoding" in request.headers
            ):
                return JSONResponse({"detail": "body size rejected"}, 413)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    def identity(
        request: Request,
        x_user_id: Annotated[UUID, Header()],
        x_api_key: Annotated[str, Header()],
    ):
        expected = keys.get(x_user_id)
        if (
            not expected
            or not x_api_key.isascii()
            or not hmac.compare_digest(expected, x_api_key)
            or any(
                len(request.headers.getlist(h)) != 1 for h in ("x-user-id", "x-api-key")
            )
        ):
            raise HTTPException(401, "invalid identity")
        return x_user_id

    Owner = Annotated[UUID, Depends(identity)]

    async def safe_error(request, exc):
        code = {
            KeyError: 404,
            Conflict: 409,
            Unavailable: 503,
            Busy: 429,
            RequestValidationError: 422,
        }[type(exc)]
        return JSONResponse({"detail": "request rejected"}, code)

    for error in (KeyError, Conflict, Unavailable, Busy, RequestValidationError):
        app.add_exception_handler(error, safe_error)

    @app.post("/sessions", status_code=201)
    async def create(owner: Owner):
        return view(await harness.create(owner))

    @app.post("/sessions/{sid}/runs", status_code=202)
    async def start(sid: UUID, body: Start, owner: Owner):
        return view(await harness.start(owner, sid, body.prompt))

    @app.get("/sessions/{sid}")
    async def status(sid: UUID, owner: Owner):
        return view(harness.get(owner, sid))

    @app.post("/sessions/{sid}/runs/{rid}/cancel")
    async def cancel(sid: UUID, rid: UUID, owner: Owner):
        return view(await harness.cancel(owner, sid, rid))

    @app.post("/sessions/{sid}/approvals/{aid}", status_code=202)
    async def decide(sid: UUID, aid: UUID, body: Decision, owner: Owner):
        return view(await harness.decide(owner, sid, aid, body.version, body.approve))

    @app.get("/sessions/{sid}/audit")
    async def audit(sid: UUID, owner: Owner, after: int = 0):
        harness.get(owner, sid)
        if after < 0:
            raise HTTPException(422, "invalid cursor")
        return harness.journal.events[sid][after : after + 500]

    return app
