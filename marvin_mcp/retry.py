"""Retries against Marvin's API (1.10.0): one rule in one place.

Marvin sometimes answers 500 or 503, and 429 when calls come too fast.
`MarvinClient.request` is the only place that tries again; the tools' chains
(chain.py) do no retries of their own.

- Read: new attempts on 500/503 after RETRY_PAUSES_S, and one on 429 after
  the limiter's pause (COOLDOWN_S).
- Safe write (the same call twice gives the same result): like a read.
  /doc/update writes absolute values, and the documentation says about a 500
  that "the write is all or nothing, so it's safe to retry" (API endpoints
  page, read 2027-01-01). /doc/create with an own _id reads the document
  back before a new attempt.
- Unsafe write (/addTask without an own _id, /addProject, /addEvent, /updateHabit, points, time
  tracking): no new attempt on 500/503; the error says that the outcome is
  unknown. /markDone reads the task back first (client.mark_done).

RETRY_START_LIMIT_S counts from the start of the tool call: no retry starts
later than that, and only one 429 pause is waited out per tool call. A retry
that starts at the last moment is done within another HTTP_TIMEOUT_S, that
is within 115 s. An MCP client with a shorter timeout gives up before that;
a write then still finishes on the server.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar

RETRY_STATUSES = frozenset({500, 503})
RETRY_PAUSES_S: tuple[float, ...] = (2.0, 5.0)
RETRY_START_LIMIT_S = 85.0
HTTP_TIMEOUT_S = 30.0

# POST endpoints that only read.
READ_POSTS = frozenset({"/test", "/tracks"})
# Writes that give the same result when repeated. The reminders carry ids
# that we choose.
SAFE_WRITES = frozenset({"/doc/update", "/doc/delete", "/reminder/set", "/reminder/delete"})


def policy_for(method: str, endpoint: str) -> str:
    """'read', 'safe' or 'unsafe'."""
    if method.upper() == "GET" or endpoint in READ_POSTS:
        return "read"
    return "safe" if endpoint in SAFE_WRITES else "unsafe"


class CallScope:
    """One tool call: when it started and whether its 429 pause is spent."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.waited_429 = False

    def may_start_in(self, seconds: float) -> bool:
        return time.monotonic() - self.started + seconds <= RETRY_START_LIMIT_S


_scope: ContextVar[CallScope | None] = ContextVar("marvin_call_scope", default=None)
# Set inside a chain step: a 429 on an unsafe write in the middle of a chain
# is waited out (Marvin refused the call), so the chain is not left half done.
in_chain: ContextVar[bool] = ContextVar("marvin_in_chain", default=False)


def current_scope() -> CallScope:
    return _scope.get() or CallScope()


@contextmanager
def call_scope():
    token = _scope.set(CallScope())
    try:
        yield
    finally:
        _scope.reset(token)
