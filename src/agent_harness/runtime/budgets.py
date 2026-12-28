import asyncio
import random
import time
from datetime import UTC, datetime

from agent_harness.domain.models import RETRIES
from agent_harness.ports.llm import ModelError
from agent_harness.tools.workspace import FileError

LIMITS = {
    "planner": 20,
    "summary": 20,
    "memory": 5,
    "judge": 5,
    "read": 10,
    "write": 10,
    "inspect": 10,
}


class Clock:
    monotonic = staticmethod(time.monotonic)
    sleep = staticmethod(asyncio.sleep)
    jitter = staticmethod(lambda: random.uniform(0, 0.05))

    def now(self):
        return datetime.now(UTC)


class Stop(Exception):
    def __init__(self, code, status="failed"):
        self.code, self.status = code, status


class Breaker:
    """Called only on the event loop. No await between checking and reserving a probe."""

    def __init__(self):
        self.failures = 0
        self.until = None
        self.probing = False

    def enter(self, now):
        if self.until is None:
            return
        if self.probing or now < self.until:
            raise Stop("circuit_open")
        self.probing = True

    def leave(self, now, failed):
        if not failed:
            if self.until is None or self.probing:
                self.failures = 0
                self.until = None
        else:
            self.failures += 1
            if self.failures >= 3:
                self.until = now + 30
        self.probing = False


class Execution:
    """Account for active time across calls, model retries and durable checkpoints."""

    def __init__(self, service, session, cancel):
        self.service, self.s, self.cancel = service, session, cancel
        self.clock = service.clock
        self.b = session.budget
        self.tick = self.clock.monotonic()
        self.initial = self.b.remaining_ms

    def checkpoint(self):
        elapsed = int((self.clock.monotonic() - self.tick) * 1000)
        self.b.remaining_ms = max(0, min(self.b.remaining_ms, self.initial - elapsed))
        self.b.checkpoint = self.clock.now()

    def remaining(self):
        self.checkpoint()
        if self.cancel.is_set():
            raise Stop("cancelled", "cancelled")
        seconds = min(
            self.b.remaining_ms / 1000,
            (self.b.deadline - self.clock.now()).total_seconds(),
        )
        if seconds <= 0:
            raise Stop("time_limit", "expired")
        return seconds

    async def record(self, *args, **kwargs):
        self.checkpoint()
        await self.service.journal.record(self.s, self.clock.now(), *args, **kwargs)

    async def bounded(self, work, timeout):
        """Interrupt the operation, never an in-flight journal append."""
        start = self.clock.monotonic()
        task = asyncio.create_task(work)
        cancelled = asyncio.create_task(self.cancel.wait())
        try:
            done, _ = await asyncio.wait(
                [task, cancelled], timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if cancelled in done:
                raise Stop("cancelled", "cancelled")
            if task not in done or self.clock.monotonic() - start >= timeout:
                raise TimeoutError
            return task.result()
        finally:
            for item in (task, cancelled):
                item.cancel()
            await asyncio.gather(task, cancelled, return_exceptions=True)

    async def retry(self, kind, dep):
        used = self.b.retries.get(kind, 0)
        if used >= RETRIES.get(kind, 0) or self.b.total_retries >= 4:
            raise Stop("retry_limit")
        self.b.retries = {**self.b.retries, kind: used + 1}
        await self.record("retry", kind, dep=dep)
        delay = 0.2 * 2**used + self.clock.jitter()
        timeout = self.remaining()
        try:
            await self.bounded(self.clock.sleep(delay), timeout)
        except TimeoutError:
            raise Stop("time_limit", "expired") from None

    async def invoke(self, dep, operation):
        breaker = self.service.breakers[dep]
        while True:
            self.remaining()
            await self.record("attempt", "requested", "start", dep=dep)
            timeout = min(LIMITS[dep], self.remaining())
            start = self.clock.monotonic()
            breaker.enter(start)
            kind = None
            try:
                result = await self.bounded(operation(timeout), timeout)
            except TimeoutError:
                kind = "timeout"
            except ModelError as error:
                kind = (
                    error.kind
                    if error.kind in {"format", "transient", "rate", "auth", "provider"}
                    else "provider"
                )
            except FileError as error:
                kind = (
                    str(error)
                    if str(error) in {"unsafe_file", "file_denied", "io"}
                    else "file_denied"
                )
            except Stop:
                kind = "interrupted"
                raise
            except Exception:  # noqa: BLE001 - untrusted adapter, discard exception text
                kind = "unavailable"
            finally:
                breaker.leave(
                    self.clock.monotonic(),
                    kind
                    in {
                        "timeout",
                        "rate",
                        "transient",
                        "io",
                        "unavailable",
                        "interrupted",
                    },
                )
            duration = max(0, int((self.clock.monotonic() - start) * 1000))
            if not kind:
                await self.record("attempt", "returned", dep=dep, duration=duration)
                self.remaining()
                return result
            await self.record("attempt", kind, "error", dep=dep, duration=duration)
            self.remaining()
            if dep == "judge":
                raise Stop("judge_unavailable")
            if dep == "read" and kind in {"timeout", "io"}:
                await self.retry("read", dep)
            elif dep == "planner" and kind in {
                "timeout",
                "transient",
                "rate",
                "format",
            }:
                await self.retry("transient" if kind == "timeout" else kind, dep)
            else:
                raise Stop(
                    kind,
                    "blocked" if kind in {"file_denied", "unsafe_file"} else "failed",
                )
