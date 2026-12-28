"""Explicit HTTPS opt-in and durable, atomic run admission for browser visitors."""

import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta

from fastapi import HTTPException


def public_origin():
    origin = os.getenv("HARNESS_PUBLIC_ORIGIN", "")
    if not origin:
        return None
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(origin) > 261 or not re.fullmatch(rf"https://{label}(?:\.{label})+", origin):
        raise ValueError("invalid HARNESS_PUBLIC_ORIGIN")
    return origin


@dataclass(frozen=True)
class PublicDemo:
    provider: str
    per_session: int
    per_day: int

    @classmethod
    def from_env(cls, provider, origin):
        flag = os.getenv("HARNESS_PUBLIC_DEMO_MODE", "false").lower()
        if flag == "false":
            return None
        if flag != "true" or not origin or provider not in {"openai", "deepseek"}:
            raise ValueError("invalid public demo configuration")
        session = int(os.getenv("HARNESS_DEMO_MAX_RUNS_PER_SESSION", "10"))
        daily = int(os.getenv("HARNESS_DEMO_MAX_RUNS_PER_DAY", "100"))
        if min(session, daily) < 1:
            raise ValueError("invalid run limit")
        return cls(provider, session, daily)


class RunQuota:
    def __init__(self, root, settings, clock):
        self.settings = settings
        self.clock = clock
        self.path = root / "quota.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS runs (owner TEXT, day TEXT, used INTEGER, "
                "PRIMARY KEY (owner, day))"
            )

    def check(self, owner, *, reserve=False):
        try:
            with (
                closing(
                    sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)
                ) as db,
                db,
            ):
                if reserve:
                    db.execute("BEGIN IMMEDIATE")
                day = self.clock.now().date()
                # A 24-hour signed session can span two UTC dates.
                if reserve:
                    db.execute(
                        "DELETE FROM runs WHERE day < ?",
                        ((day - timedelta(days=1)).isoformat(),),
                    )
                session, daily = db.execute(
                    "SELECT SUM(CASE WHEN owner = ? THEN used ELSE 0 END), "
                    "SUM(CASE WHEN day = ? THEN used ELSE 0 END) FROM runs",
                    (str(owner), day.isoformat()),
                ).fetchone()
                left = self.settings.per_session - (session or 0)
                today = self.settings.per_day - (daily or 0)
                if reserve:
                    if left <= 0:
                        raise HTTPException(429, "本浏览器会话的体验次数已用完。")
                    if today <= 0:
                        raise HTTPException(
                            429, "全站今日体验次数已用完，请在 UTC 零点后再试。"
                        )
                    db.execute(
                        "INSERT INTO runs VALUES (?, ?, 1) ON CONFLICT(owner, day) "
                        "DO UPDATE SET used = used + 1",
                        (str(owner), day.isoformat()),
                    )
                return {
                    "remaining_runs": max(0, left - int(reserve)),
                    "max_runs_per_session": self.settings.per_session,
                    "daily_remaining": max(0, today - int(reserve)),
                }
        except sqlite3.Error:
            raise HTTPException(503, "暂时无法核验额度，请稍后再试。") from None
