"""One file operation in a killable, isolated Python interpreter. POSIX only."""

import errno
import json
import os
import stat
import sys
import uuid
from contextlib import contextmanager, suppress

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def parent(root, path):
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError
    fd = os.open(root, DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def regular(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError


def version(fd, name):
    directory = os.fstat(fd)
    prefix = f"{directory.st_dev}:{directory.st_ino}:"
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return prefix + "absent"
    regular(info)
    return prefix + f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}:{info.st_size}"


def read(fd, name, request):
    regular(os.stat(name, dir_fd=fd, follow_symlinks=False))
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as file:
        regular(os.fstat(file.fileno()))
        limit = 32768 if request["op"] == "confirm" else 16384
        data = file.read(limit + 1)
        if len(data) > limit:
            raise ValueError
        if request["op"] == "confirm":
            if not hasattr(os, "getxattr"):
                return False
            marker = os.getxattr(file.fileno(), "user.harness_call")
            return (
                marker == request["key"].encode()
                and data == request["content"].encode()
            )
        return data.decode("utf-8")


def write(fd, name, request):
    # No in-place edits. The optional marker and the bytes move together.
    temp = ".pending-" + uuid.uuid4().hex
    flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
    raw = os.open(temp, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(raw, "wb") as file:
            file.write(request["content"].encode())
            file.flush()
            with suppress(OSError, AttributeError):
                os.setxattr(raw, "user.harness_call", request["key"].encode())
            os.fsync(raw)
        if version(fd, name) != request["expected"]:
            return "changed"
        if request["expected"].endswith(":absent"):
            os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            os.unlink(temp, dir_fd=fd)
        else:
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
        return "written"
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=fd)


def execute(req):
    with parent(req["root"], req["path"]) as (fd, name):
        match req["op"]:
            case "inspect":
                return version(fd, name)
            case "read" | "confirm":
                return read(fd, name, req)
            case "write":
                return write(fd, name, req)
            case _:
                raise ValueError


if __name__ == "__main__":
    try:
        print(json.dumps({"result": execute(json.load(sys.stdin))}))
    except ValueError:
        print(json.dumps({"error": "unsafe_file"}))
    except OSError as exc:
        transient = exc.errno in {
            errno.EIO,
            errno.EINTR,
            errno.EBUSY,
            errno.EAGAIN,
            errno.ETIMEDOUT,
        }
        print(json.dumps({"error": "io" if transient else "file_denied"}))
