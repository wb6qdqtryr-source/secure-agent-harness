import asyncio
import json
import sys
from pathlib import Path

from agent_harness.domain.models import TOOLS, ToolCall, digest

SCHEMAS = tuple(
    {
        "type": "function",
        "function": {
            "name": name,
            "parameters": model.model_json_schema(),
            "description": "Read a UTF-8 file."
            if name.startswith("read")
            else "Create or replace a UTF-8 file after human approval.",
        },
    }
    for name, model in TOOLS.items()
    if name != "write_memory"
)


class FileError(Exception):
    pass


class Workspace:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(mode=0o700, exist_ok=True)
        if root.is_symlink():
            raise ValueError("unsafe workspace root")

    def directory(self, owner):
        path = self.root / str(owner)
        path.mkdir(mode=0o700, exist_ok=True)
        return path

    async def execute(self, owner, call: ToolCall, op: str, expected=None):
        if digest(call.name, call.args) != call.args_digest:
            raise FileError("unsafe_file")
        if op == "write" and (
            call.risk != "danger_write" or call.status != "executing" or not expected
        ):
            raise FileError("file_denied")
        payload = dict(
            root=str(self.directory(owner)),
            op=op,
            key=call.idempotency_key,
            expected=expected,
            **call.args.model_dump(),
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            str(Path(__file__).with_name("worker.py")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
        )
        try:
            out, _ = await proc.communicate(json.dumps(payload).encode())
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if proc.returncode:
            raise FileError("io")
        reply = json.loads(out)
        if "error" in reply:
            raise FileError(reply["error"])
        return reply["result"]
