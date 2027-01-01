"""Composite tools: steps with an account of what was done.

Since 1.10.0 the client does the retries (retry.py); it knows which calls are
safe to repeat. If a step still fails the chain stops and the error says
which steps were already completed.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from . import retry as rt
from .client import MarvinError
from .ratelimit import DailyBudgetExceeded, QueueTimeout

# Extra wait between cleaning up reminders and the deletion. Verified
# 2026-10-10: with 3.5 s between cleanup and deletion no notification fired.
# The deletion itself already waits the limiter's 3.1 s (CALL_INTERVAL_S),
# so 2.0 s extra gives >= 5.1 s; lower values are untested. Defined in one
# place.
DELETE_SYNC_PAUSE_S = 2.0


class ChainError(MarvinError):
    def __init__(self, message: str, completed: list[str], failed: str, extra: dict | None = None):
        super().__init__(message)
        self.completed = list(completed)
        self.failed = failed
        self.extra = extra or {}

    def as_dict(self) -> dict:
        out: dict[str, Any] = {
            "error": str(self),
            "completed_steps": self.completed,
            "failed_step": self.failed,
        }
        if self.outcome_unknown:
            out["write_outcome"] = "unknown"
        out.update(self.extra)
        return out


class Chain:
    def __init__(self) -> None:
        self.completed: list[str] = []
        self.extra: dict[str, Any] = {}

    async def step(self, name: str, fn: Callable[[], Awaitable[Any]]) -> Any:
        token = rt.in_chain.set(True)
        try:
            result = await fn()
        except (MarvinError, DailyBudgetExceeded, QueueTimeout) as exc:
            done = ", ".join(self.completed) or "none"
            err = ChainError(
                f"Step '{name}' failed: {exc}. Completed steps: {done}.",
                self.completed, name, self.extra,
            )
            err.status = getattr(exc, "status", None)
            err.outcome_unknown = getattr(exc, "outcome_unknown", False)
            raise err from None
        finally:
            rt.in_chain.reset(token)
        self.completed.append(name)
        return result

    async def pause(self, seconds: float) -> None:
        if seconds > 0:
            await asyncio.sleep(seconds)
