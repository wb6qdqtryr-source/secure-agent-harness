"""Short SQLite transactions. The outbox doubles as the durable call receipt."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import timedelta
from uuid import UUID, uuid4

from agent_harness.domain.models import MemoryItem

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    owner TEXT, topic TEXT, id TEXT UNIQUE, version INTEGER, expires REAL, body TEXT, session TEXT,
    PRIMARY KEY(owner,topic)
);
CREATE TABLE IF NOT EXISTS tombstones (
    id TEXT PRIMARY KEY, owner TEXT, version INTEGER, deleted_at TEXT, schema_version INTEGER
);
CREATE TABLE IF NOT EXISTS outbox (
    event TEXT PRIMARY KEY, owner TEXT, session TEXT, source TEXT, receipt TEXT,
    code TEXT, version INTEGER, delivered INTEGER DEFAULT 0, schema_version INTEGER DEFAULT 1,
    UNIQUE(owner,receipt), UNIQUE(owner,source)
);
"""


class MemoryStore:
    def __init__(self, path):
        if path.is_symlink():
            raise ValueError("unsafe memory volume")
        self.path = path
        self.lock = asyncio.Lock()
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)
        path.chmod(0o600)

    def _run(self, operation, args, kwargs):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA secure_delete = ON")
            return operation(db, *args, **kwargs)

    async def run(self, operation, *args, **kwargs):
        async with self.lock:
            return await asyncio.to_thread(self._run, operation, args, kwargs)

    @staticmethod
    def get(db, owner, mid):
        row = db.execute(
            "SELECT body FROM items WHERE owner=? AND id=?", (str(owner), str(mid))
        ).fetchone()
        if not row:
            raise KeyError
        item = MemoryItem.model_validate_json(row["body"])
        if item.owner_id != owner or item.id != mid:
            raise KeyError
        return item

    @staticmethod
    def origin(db, owner, mid):
        row = db.execute(
            "SELECT session FROM items WHERE owner=? AND id=?", (str(owner), str(mid))
        ).fetchone()
        if not row:
            raise KeyError
        return UUID(row["session"])

    @staticmethod
    def select(db, owner, now, topics=None):
        query = """SELECT * FROM items WHERE owner=? AND (expires IS NULL OR expires>?)
                   AND NOT EXISTS (SELECT 1 FROM tombstones WHERE tombstones.id=items.id)"""
        args = [str(owner), now.timestamp()]
        if topics is not None:
            if not topics:
                return []
            query += " AND topic IN (" + ",".join("?" for _ in topics) + ")"
            args.extend(topics)
        result = []
        for row in db.execute(query + " ORDER BY rowid DESC", args):
            try:
                item = MemoryItem.model_validate_json(row["body"])
            except ValueError:
                continue
            if (
                item.owner_id == owner
                and str(item.source_session_id) == row["session"]
                and item.topic == row["topic"]
                and str(item.id) == row["id"]
                and item.version == row["version"]
                and (item.expires_at is None or item.expires_at > now)
            ):
                result.append(item)
        return result

    @staticmethod
    def target(db, owner, topic, now):
        row = db.execute(
            "SELECT id,version FROM items WHERE owner=? AND topic=? AND (expires IS NULL OR expires>?)",
            (str(owner), topic, now.timestamp()),
        ).fetchone()
        if row:
            return f"{row['id']}:{row['version']}"
        # Invalidate outstanding create approvals even after create + delete (ABA).
        generation = db.execute(
            "SELECT count(*) FROM tombstones WHERE owner=?", (str(owner),)
        ).fetchone()[0]
        return f"absent-{generation}:0"

    @staticmethod
    def receipt(db, owner, key):
        return db.execute(
            "SELECT * FROM outbox WHERE owner=? AND receipt=?", (str(owner), str(key))
        ).fetchone()

    @classmethod
    def commit(
        cls,
        db,
        owner,
        sid,
        source,
        key,
        now,
        *,
        candidate=None,
        target=None,
        delete=None,
        gate_version=None,
    ):
        db.execute("BEGIN IMMEDIATE")
        existing = cls.receipt(db, owner, key)
        if existing:
            return existing
        if db.execute(
            "SELECT 1 FROM outbox WHERE owner=? AND source=?", (str(owner), str(source))
        ).fetchone():
            raise ValueError("source already consumed")
        uid = str(owner)
        if delete is not None:
            row = db.execute(
                "SELECT version FROM items WHERE owner=? AND id=?", (uid, str(delete))
            ).fetchone()
            if not row:
                raise KeyError
            version = row["version"] + 1
            db.execute("DELETE FROM items WHERE owner=? AND id=?", (uid, str(delete)))
            db.execute(
                "INSERT INTO tombstones VALUES (?,?,?,?,1)",
                (str(delete), uid, version, now.isoformat()),
            )
            code = "deleted"
        else:
            current = cls.target(db, owner, candidate.topic, now)
            mid, version = current.split(":")
            version = int(version)
            if version != candidate.expected_version or (target and target != current):
                code = "version_conflict"
            else:
                old = cls.get(db, owner, UUID(mid)) if version else None
                ttl = timedelta(days=candidate.ttl_days) if candidate.ttl_days else None
                expiry = now + ttl if ttl else None
                old_ttl = (
                    old.expires_at - old.updated_at if old and old.expires_at else None
                )
                if old and (old.kind, old.content, old_ttl) == (
                    candidate.kind,
                    candidate.content,
                    ttl,
                ):
                    code = "unchanged"
                else:
                    version += 1
                    item = MemoryItem(
                        id=old.id if old else uuid4(),
                        owner_id=owner,
                        topic=candidate.topic,
                        source_session_id=sid,
                        source_event_id=source,
                        kind=candidate.kind,
                        version=version,
                        content=candidate.content,
                        gate_version=gate_version,
                        created_at=old.created_at if old else now,
                        updated_at=now,
                        expires_at=expiry,
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,?,?)",
                        (
                            uid,
                            item.topic,
                            str(item.id),
                            version,
                            expiry.timestamp() if expiry else None,
                            item.model_dump_json(),
                            str(sid),
                        ),
                    )
                    code = "updated" if old else "created"
        db.execute(
            "INSERT INTO outbox(event,owner,session,source,receipt,code,version) VALUES(?,?,?,?,?,?,?)",
            (str(uuid4()), uid, str(sid), str(source), str(key), code, version),
        )
        return cls.receipt(db, owner, key)

    @staticmethod
    def pending(db):
        return db.execute(
            "SELECT * FROM outbox WHERE delivered=0 ORDER BY rowid"
        ).fetchall()

    @staticmethod
    def acknowledge(db, event):
        db.execute("UPDATE outbox SET delivered=1 WHERE event=?", (event,))
