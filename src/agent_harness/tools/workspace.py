import asyncio
import json
import sys
from pathlib import Path

from agent_harness.domain.models import TOOLS, ToolCall, digest

DESCRIPTIONS = {
    "list_workspace_files": "List permitted existing files and byte sizes. No arguments.",
    "search_workspace": "Search permitted UTF-8 files for a literal keyword. Return matching lines with path and line number.",
    "read_workspace_file": "Read one UTF-8 file. Use a path returned by list_workspace_files.",
    "write_workspace_file": "Propose creating or replacing one UTF-8 file. The service requests human approval before writing.",
}

SCHEMAS = tuple(
    {
        "type": "function",
        "function": {
            "name": name,
            "parameters": model.model_json_schema(),
            "description": DESCRIPTIONS[name],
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

    async def execute(
        self, owner, call: ToolCall, op: str, expected=None, *, allowed_paths=None
    ):
        if digest(call.name, call.args) != call.args_digest:
            raise FileError("unsafe_file")
        if op == "write" and (
            call.risk != "danger_write" or call.status != "executing" or not expected
        ):
            raise FileError("file_denied")
        if call.name in {"list_workspace_files", "search_workspace"} and op != "read":
            raise FileError("file_denied")
        payload = dict(
            tool=call.name,
            allowed_paths=allowed_paths,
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
