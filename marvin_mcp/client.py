"""Async HTTP client for Amazing Marvin's public API.

- Least-privilege token routing: `X-Full-Access-Token` is only sent to the
  endpoints that require it (/doc*, /habits?raw=1, GET /reminders,
  /resetRewardPoints, /notebooks, /notebook); everything else uses the limited `X-API-Token`.
- Every call goes through the global rate limiter.
- Never logs headers, tokens, or request bodies.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Any

import httpx

from . import retry as rt
from .config import MARVIN_API_BASE, TIMEZONE, Settings
from .ratelimit import RateLimiter

logger = logging.getLogger(__name__)

# Endpoints that require the Full Access Token per the official docs.
# /reminder/deleteAll is deliberately not covered: no tool exposes it
# (too blunt — it wipes every reminder in one call).
FULL_ACCESS_ENDPOINTS = {
    "/doc",
    "/doc/update",
    "/doc/create",
    "/doc/delete",
    "/reminders",
    "/resetRewardPoints",
    "/notebooks",
    "/notebook",
}


# Creating calls use the limiter's shorter spacing (1.1 s); everything else
# waits 3.1 s. /doc/create moved to 3.1 s in 1.10.0: with 1.1 s one chain got
# six 500s and a 429 within 8 s (2026-12-31).
CREATE_ENDPOINTS = frozenset({"/addTask", "/addProject", "/addEvent"})


class MarvinError(Exception):
    """Error from Marvin's API, with no sensitive details."""

    status: int | None = None
    # True when a write may have gone through in spite of the error.
    outcome_unknown: bool = False


class MarvinRateLimited(MarvinError):
    """Marvin responded 429 — the limiter has entered its cool-down."""

    pause_s: float = 0.0
    # True for HTTP 429: the call was refused and nothing was done. False for
    # a 200 response with too_many_requests, which comes from the database
    # behind the API.
    refused: bool = True


def with_text(exc: MarvinError, text: str, *, unknown: bool) -> MarvinError:
    """The same error with an explanation added last."""
    new = MarvinError(f"{str(exc).rstrip()} - {text}")
    new.status = exc.status
    new.outcome_unknown = unknown
    return new


UNKNOWN_TEXT = (
    "unknown whether anything was written. Read first whether the change is there; repeat the call only if it is not."
)


# Response headers that may be logged on a 429 (never cookies or anything
# auth-related).
SAFE_429_HEADERS = ("retry-after", "date", "content-type", "x-ratelimit-limit",
                    "x-ratelimit-remaining", "x-ratelimit-reset", "ratelimit-limit",
                    "ratelimit-remaining", "ratelimit-reset", "cf-ray")


def local_tz_offset_minutes(now: datetime | None = None) -> int:
    """Marvin's timeZoneOffset: UTC offset in minutes (Pacific = -480)."""
    now = now or datetime.now(TIMEZONE)
    offset = now.astimezone(TIMEZONE).utcoffset()
    return int(offset.total_seconds() // 60)


def local_today(now: datetime | None = None) -> str:
    now = now or datetime.now(TIMEZONE)
    return now.astimezone(TIMEZONE).strftime("%Y-%m-%d")


class MarvinClient:
    def __init__(
        self,
        settings: Settings,
        limiter: RateLimiter,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._limiter = limiter
        self._http = httpx.AsyncClient(
            base_url=MARVIN_API_BASE,
            timeout=rt.HTTP_TIMEOUT_S,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def limiter(self) -> RateLimiter:
        return self._limiter

    @property
    def has_full_access(self) -> bool:
        return bool(self._settings.full_access_token)

    def _headers_for(self, endpoint: str, *, force_full_access: bool = False) -> dict:
        needs_full = force_full_access or endpoint in FULL_ACCESS_ENDPOINTS
        if needs_full:
            if not self._settings.full_access_token:
                raise MarvinError(
                    f"{endpoint} requires the Full Access Token, "
                    "which is not configured."
                )
            return {"X-Full-Access-Token": self._settings.full_access_token}
        if not self._settings.api_token:
            raise MarvinError(
                "MARVIN_API_TOKEN is not configured. Set MARVIN_API_TOKEN (or "
                "MARVIN_API_TOKEN_FILE) in the server's environment and restart "
                "— the token lives in Amazing Marvin under Settings -> API."
            )
        return {"X-API-Token": self._settings.api_token}

    async def request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict | None = None,
        json: Any | None = None,
        is_create: bool | None = None,
        force_full_access: bool = False,
        expect_json: bool = True,
        extra_headers: dict | None = None,
        policy: str | None = None,
        retry_429: bool = True,
    ) -> Any:
        """One call with retries per retry.py. `policy` overrides the
        endpoint's: 'caller' = the caller handles 500/503 itself. `retry_429`
        False = a 429 goes straight to the caller."""
        policy = policy or rt.policy_for(method, endpoint)
        scope = rt.current_scope()
        failures = 0
        while True:
            try:
                return await self._request_once(
                    method, endpoint, params=params, json=json, is_create=is_create,
                    force_full_access=force_full_access, expect_json=expect_json,
                    extra_headers=extra_headers,
                )
            except MarvinRateLimited as exc:
                may_repeat = policy in ("read", "safe") or (
                    exc.refused and (policy == "caller" or rt.in_chain.get()))
                if not (retry_429 and may_repeat and not scope.waited_429 and scope.may_start_in(exc.pause_s)):
                    raise
                scope.waited_429 = True  # the limiter holds the pause before the next attempt
            except MarvinError as exc:
                if policy == "caller":
                    raise
                if policy == "unsafe":
                    if exc.outcome_unknown or exc.status in rt.RETRY_STATUSES:
                        raise with_text(exc, UNKNOWN_TEXT, unknown=True) from None
                    raise
                if exc.status not in rt.RETRY_STATUSES or not await self._retry_pause(scope, failures):
                    raise
                failures += 1
                logger.warning("Marvin %s on %s - attempt %d", exc.status, endpoint, failures + 1)

    @staticmethod
    async def _retry_pause(scope: rt.CallScope, failures: int) -> bool:
        """Waits before the next attempt; False when the attempts or the time are spent."""
        if failures >= len(rt.RETRY_PAUSES_S) or not scope.may_start_in(rt.RETRY_PAUSES_S[failures]):
            return False
        await asyncio.sleep(rt.RETRY_PAUSES_S[failures])
        return True

    async def _request_once(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict | None = None,
        json: Any | None = None,
        is_create: bool | None = None,
        force_full_access: bool = False,
        expect_json: bool = True,
        extra_headers: dict | None = None,
    ) -> Any:
        if is_create is None:
            is_create = endpoint in CREATE_ENDPOINTS
        await self._limiter.acquire(is_create=is_create)
        headers = self._headers_for(endpoint, force_full_access=force_full_access)
        if extra_headers:
            headers = {**headers, **extra_headers}
        logger.info("Marvin API: %s %s", method.upper(), endpoint)
        try:
            resp = await self._http.request(
                method, endpoint, params=params, json=json, headers=headers
            )
        except httpx.RequestError as exc:
            err = MarvinError(f"Network error talking to Marvin: {type(exc).__name__}")
            # Without a connection nothing was sent; otherwise the server may
            # have carried out the call.
            err.outcome_unknown = rt.policy_for(method, endpoint) != "read" and not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout))
            raise err from None
        if resp.status_code == 429:
            retry_after = None
            try:
                retry_after = float(resp.headers.get("retry-after", ""))
            except ValueError:
                pass
            secs = self._limiter.note_429(retry_after)
            # Log the headers once per 429 so we learn Marvin's window; only
            # allow-listed headers, never cookies/auth.
            shown = {k: v for k, v in resp.headers.items() if k.lower() in SAFE_429_HEADERS}
            logger.warning(
                "Marvin 429 on %s — all calls paused for %.0fs. Headers: %s (others: %s)",
                endpoint, secs, shown,
                sorted(k for k in resp.headers if k.lower() not in SAFE_429_HEADERS),
            )
            limited = MarvinRateLimited(
                f"Marvin responded 429 (Too many requests) on {endpoint}; "
                f"all Marvin calls are paused for {secs:.0f}s."
            )
            limited.pause_s = secs
            raise limited
        if resp.status_code >= 400:
            # The response body can contain useful error info but never tokens.
            body = resp.text[:300]
            err = MarvinError(
                f"Marvin responded {resp.status_code} on {endpoint}: {body}"
            )
            err.status = resp.status_code
            raise err
        if not expect_json or not resp.content:
            return resp.text.strip()
        try:
            body = resp.json()
        except ValueError:
            return resp.text.strip()
        self._raise_for_error_body(method, endpoint, body)
        return body

    def _raise_for_error_body(self, method: str, endpoint: str, body: Any) -> None:
        """A 2xx response whose body is an object with "error" is an error
        (1.9.0): /doc/delete answered 200 with CouchDB's
        {"error": "too_many_requests", "reason": ...} and the document was
        still there (verified 2026-12-01). too_many_requests is treated as a
        429 (cool-down via the limiter), any other {error} as MarvinError.
        Exception: GET /doc with "not_found" (deleted or missing document),
        which the callers handle themselves."""
        if not isinstance(body, dict) or "error" not in body:
            return
        err = body.get("error")
        if not isinstance(err, str) or not err:
            return
        reason = str(body.get("reason") or "")[:200]
        if err == "too_many_requests":
            secs = self._limiter.note_429(None)
            logger.warning(
                "Marvin 200 with too_many_requests on %s - all calls paused %.0fs", endpoint, secs
            )
            limited = MarvinRateLimited(
                f"Marvin responded 200 with too_many_requests on {endpoint} (treated as 429); "
                f"all Marvin calls paused {secs:.0f}s."
            )
            limited.pause_s = secs
            limited.refused = False
            if rt.policy_for(method, endpoint) == "unsafe":
                # Not a refusal by the API itself, so the write may be there.
                limited.args = (f"{limited} - {UNKNOWN_TEXT}",)
                limited.outcome_unknown = True
            raise limited
        if method.upper() == "GET" and endpoint == "/doc" and err == "not_found":
            return
        raise MarvinError(f"Marvin responded 200 with an error on {endpoint}: {err} {reason}".rstrip())

    # ---- Thin endpoint wrappers ----

    async def test_credentials(self) -> str:
        return await self.request("POST", "/test", expect_json=False)

    async def add_task(self, data: dict) -> dict:
        # X-Auto-Complete: false (MarvinAPI issue #50) disables server-side
        # shortcut parsing in the title. Without it, every '#word' in the
        # title corrupts the task: the string is stored unresolved as
        # parentId (overriding even an explicitly set parentId) and the task
        # becomes invisible in the app.
        return await self.request(
            "POST", "/addTask", json=data, extra_headers={"X-Auto-Complete": "false"}
        )

    async def mark_done(self, item_id: str) -> dict:
        """/markDone awards points and creates the next After completion
        occurrence, so a 500/503 is repeated only when reading the task back
        shows that it is still open."""
        return await self._write_with_check(
            "/markDone",
            {"itemId": item_id, "timeZoneOffset": local_tz_offset_minutes()},
            item_id,
            lambda doc: doc.get("done") is True,
        )

    async def _write_with_check(self, endpoint: str, body: dict, doc_id: str, is_written) -> Any:
        """A write repeated after 500/503 only if the document, read with
        /doc, shows that it did not go through. If it did, the document is
        returned. If it cannot be read the outcome is unknown."""
        scope = rt.current_scope()
        failures = 0
        while True:
            try:
                return await self.request("POST", endpoint, json=body, policy="caller")
            except MarvinRateLimited:
                raise
            except MarvinError as exc:
                transient = exc.status in rt.RETRY_STATUSES
                # A retry can meet a conflict if the first attempt was written after all.
                if not (transient or exc.outcome_unknown or failures):
                    raise
                if not self.has_full_access:
                    raise with_text(exc, UNKNOWN_TEXT, unknown=True) from None
                may_retry = await self._retry_pause(scope, failures)
                try:
                    doc = await self.get_doc(doc_id)
                except MarvinError:
                    raise with_text(exc, UNKNOWN_TEXT, unknown=True) from None
                if isinstance(doc, dict) and "error" not in doc and is_written(doc):
                    logger.warning("%s answered with an error but the write is there (read back)", endpoint)
                    return doc
                if not (transient and may_retry):
                    text = "read back: the change is not there." if transient else UNKNOWN_TEXT
                    raise with_text(exc, text, unknown=not transient) from None
                failures += 1

    async def add_task_once(self, data: dict) -> dict:
        """/addTask with an own _id. If the id already exists nothing is
        changed: the server answers with the existing task and
        `alreadyExisted: true` (verified 2027-01-01). A new attempt is
        therefore safe after a 500 too."""
        return await self.request(
            "POST", "/addTask", json=data, extra_headers={"X-Auto-Complete": "false"}, policy="safe"
        )

    async def add_project(self, data: dict) -> dict:
        # /addProject has the same '#word' corruption bug as /addTask
        # (the string is stored unresolved as parentId, the project becomes
        # invisible) but ignores the X-Auto-Complete header (live-tested
        # 2026-08-20). The guard lives here so every caller is covered;
        # raising before the limiter runs means no API call is spent.
        if re.search(r"#\S", data.get("title", "")):
            raise MarvinError(
                "Project titles containing '#word' are blocked: /addProject "
                "stores the string unresolved as parentId (making the "
                "project invisible) and ignores the X-Auto-Complete header. "
                "Rephrase the title without '#'."
            )
        return await self.request("POST", "/addProject", json=data)

    async def add_event(self, data: dict) -> dict:
        return await self.request("POST", "/addEvent", json=data)

    async def get_doc(self, doc_id: str, *, retry_429: bool = True) -> Any:
        return await self.request("GET", "/doc", params={"id": doc_id}, retry_429=retry_429)

    async def update_doc(self, item_id: str, setters: list[dict]) -> dict:
        return await self.request(
            "POST", "/doc/update", json={"itemId": item_id, "setters": setters}
        )

    async def create_doc(self, doc: dict) -> dict:
        """With an own _id the document is read back after a 500/503 before it
        is created again; without an _id a new attempt is unsafe and not made."""
        doc_id = doc.get("_id")
        if not doc_id:
            return await self.request("POST", "/doc/create", json=doc)
        return await self._write_with_check(
            "/doc/create", doc, doc_id, lambda found: found.get("createdAt") == doc.get("createdAt"))

    async def delete_doc(self, item_id: str) -> Any:
        """A 404 "Item not found" counts as already deleted: /doc/delete
        answers 404 for an id that does not exist (verified 2026-12-02; it
        answered 200 on 2026-08-29), and chains with several deletions must
        not stop on it."""
        try:
            return await self.request("POST", "/doc/delete", json={"itemId": item_id})
        except MarvinError as exc:
            if exc.status == 404:
                return {"_id": item_id, "already_absent": True}
            raise

    async def notebooks(self) -> list:
        # Notebooks require the Full Access token.
        return await self.request("GET", "/notebooks")

    async def notebook(self, notebook_id: str | None = None, parent_id: str | None = None) -> Any:
        params = {"id": notebook_id} if notebook_id else {"parentId": parent_id}
        return await self.request("GET", "/notebook", params=params)

    async def today_items(self, date: str | None = None) -> list:
        return await self.request(
            "GET", "/todayItems", params={"date": date or local_today()}
        )

    async def done_items(self, date: str | None = None, *, retry_429: bool = True) -> list:
        # Documented in the help center since 2026-10-04 (API changelog;
        # live-tested 2026-08-30): lists completed tasks whose `day` is the
        # date. Filters on day, not doneAt — see get_done_items. The limited
        # API token is sufficient.
        return await self.request(
            "GET", "/doneItems", params={"date": date or local_today()}, retry_429=retry_429
        )

    async def due_items(self, by: str | None = None) -> list:
        return await self.request(
            "GET", "/dueItems", params={"by": by or local_today()}
        )

    async def children(self, parent_id: str) -> list:
        return await self.request("GET", "/children", params={"parentId": parent_id})

    async def today_time_blocks(self, date: str | None = None) -> list:
        return await self.request(
            "GET", "/todayTimeBlocks", params={"date": date or local_today()}
        )

    async def categories(self, *, retry_429: bool = True) -> list:
        return await self.request("GET", "/categories", retry_429=retry_429)

    async def labels(self, *, retry_429: bool = True) -> list:
        return await self.request("GET", "/labels", retry_429=retry_429)

    async def goals(self) -> list:
        return await self.request("GET", "/goals")

    async def me(self) -> dict:
        return await self.request("GET", "/me")

    async def tracked_item(self) -> Any:
        return await self.request("GET", "/trackedItem")

    async def track(self, task_id: str, action: str) -> dict:
        return await self.request(
            "POST", "/track", json={"taskId": task_id, "action": action}
        )

    async def tracks(self, task_ids: list[str]) -> list:
        return await self.request("POST", "/tracks", json={"taskIds": task_ids})

    async def habits(self, raw: bool = False) -> list:
        params = {"raw": "1"} if raw else None
        return await self.request(
            "GET", "/habits", params=params, force_full_access=raw
        )

    async def habit(self, habit_id: str) -> dict:
        return await self.request("GET", "/habit", params={"id": habit_id})

    async def update_habit(self, data: dict) -> Any:
        return await self.request("POST", "/updateHabit", json=data)

    async def reminders(self) -> list:
        return await self.request("GET", "/reminders")

    async def set_reminders(self, reminders: list[dict]) -> Any:
        return await self.request(
            "POST", "/reminder/set", json={"reminders": reminders}
        )

    async def delete_reminders(self, reminder_ids: list[str]) -> Any:
        return await self.request(
            "POST", "/reminder/delete", json={"reminderIds": reminder_ids}
        )

    async def kudos(self) -> dict:
        return await self.request("GET", "/kudos")

    async def claim_reward_points(self, points: float, item_id: str, date: str) -> dict:
        return await self.request(
            "POST",
            "/claimRewardPoints",
            json={"points": points, "itemId": item_id, "date": date, "op": "CLAIM"},
        )

    async def unclaim_reward_points(self, item_id: str, date: str) -> dict:
        return await self.request(
            "POST",
            "/unclaimRewardPoints",
            json={"itemId": item_id, "date": date, "op": "UNCLAIM"},
        )

    async def spend_reward_points(self, points: float, date: str) -> dict:
        return await self.request(
            "POST",
            "/spendRewardPoints",
            json={"points": points, "date": date, "op": "SPEND"},
        )

    async def reset_reward_points(self) -> dict:
        return await self.request("POST", "/resetRewardPoints")
