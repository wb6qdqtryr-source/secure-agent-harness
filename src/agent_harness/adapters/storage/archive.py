"""Immutable per-owner ranges. A crash before JSONL commit may leave a reusable file."""

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid5

from pydantic import TypeAdapter

from agent_harness.domain.models import ArchiveRef, Observation

PAIRS = TypeAdapter(list[Observation])


def reference(session, pairs):
    first, last = pairs[0].seq, pairs[-1].seq
    return ArchiveRef(
        id=uuid5(session.run_id, f"{session.owner_id}/{session.id}/{first}/{last}"),
        first=first,
        last=last,
        checksum=hashlib.sha256(PAIRS.dump_json(pairs)).hexdigest(),
    )


class Archives:
    def __init__(self, root: Path):
        self.root = root

    def path(self, session, ref):
        directory = self.root
        if directory.is_symlink():
            raise ValueError
        directory.mkdir(mode=0o700, exist_ok=True)
        for key in (session.owner_id, session.id):
            directory = directory / key.hex
            if directory.is_symlink():
                raise ValueError
            directory.mkdir(mode=0o700, exist_ok=True)
        return directory / (ref.id.hex + ".json")

    def read(self, session, ref):
        path = self.path(session, ref)
        with open(
            path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)
        ) as file:
            data = file.read(2_000_000)
        if hashlib.sha256(data).hexdigest() != ref.checksum:
            raise ValueError("archive checksum")
        pairs = PAIRS.validate_json(data)
        if not pairs or reference(session, pairs) != ref:
            raise ValueError("archive range")
        return pairs

    def save(self, session, pairs):
        ref = reference(session, pairs)
        path = self.path(session, ref)
        with NamedTemporaryFile(dir=path.parent) as file:
            file.write(PAIRS.dump_json(pairs))
            file.flush()
            os.fsync(file.fileno())
            try:
                os.link(file.name, path)
            except FileExistsError:
                pass
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if self.read(session, ref) != pairs:
            raise ValueError("archive mismatch")
        return ref
