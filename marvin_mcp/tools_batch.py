"""Several tasks in one call (1.10.0).

Every row gets an id computed from its content and today's date, and is
created with /addTask. If the id already exists the server touches nothing
and answers `alreadyExisted` (verified 2027-01-01), so an interrupted call
can be repeated as a whole.

Today's date is the calendar day in the configured timezone
(MARVIN_TIMEZONE): a repeat after midnight there gives new tasks.

The cap of 20: /addTask goes at 1.1 s, so about 25 s for 20 rows. The checks
before cost at most one read of the categories, one of the labels and one
per parent not among them (3.1 s each). With a long queue no new row starts
after 85 s (retry.RETRY_START_LIMIT_S).
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from . import features, refs
from . import retry as rt
from .client import MarvinError, MarvinRateLimited, local_today
from .ratelimit import DailyBudgetExceeded, QueueTimeout
from .server import (
    IDEMPOTENT_WRITE,
    check_day,
    check_iso_date,
    clean_title,
    get_client,
    mcp,
    protected,
    tool_error,
    user_today,
)

MAX_ROWS = 20


class TaskRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    parent_id: str | None = Field(None, description="Category or project; omit for the Inbox")
    day: str | None = Field(None, description="YYYY-MM-DD or 'today'")
    due_date: str | None = Field(None, description="Deadline YYYY-MM-DD")
    note: str | None = None
    label_ids: list[str] | None = None
    time_estimate_minutes: int | None = None
    priority: Literal[3, 2, 1, -1] | None = Field(None, description="3 red, 2 orange, 1 yellow, -1 low")


async def row_data(row: TaskRow) -> dict[str, Any]:
    """The row as /addTask takes it. Raises MarvinError for an invalid value."""
    data: dict[str, Any] = {"title": clean_title(row.title), "done": False}
    if row.parent_id is not None:
        data["parentId"] = row.parent_id
    if row.day:
        check_day(row.day)
        data["day"] = (await user_today()) if row.day == "today" else row.day
    if row.due_date:
        check_iso_date(row.due_date, "due_date")
        data["dueDate"] = row.due_date
    if row.note:
        data["note"] = protected(row.note, [])
    if row.label_ids:
        data["labelIds"] = row.label_ids
    if row.time_estimate_minutes is not None:
        if row.time_estimate_minutes < 1:
            raise MarvinError("time_estimate_minutes must be at least 1.")
        data["timeEstimate"] = row.time_estimate_minutes * 60_000
    if row.priority is not None:
        data["isStarred"] = row.priority
    return data


def row_id(data: dict, batch: str, date: str, nth: int) -> str:
    """The same row on the same day gives the same id, so a new attempt gives no duplicates."""
    text = json.dumps([batch, date, nth, data], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


@mcp.tool(annotations=IDEMPOTENT_WRITE)
async def create_tasks(
    tasks: Annotated[list[TaskRow], Field(description="1-20 tasks, created in order", min_length=1, max_length=MAX_ROWS)],
    batch: Annotated[str | None, Field(
        description="Only to create the same tasks once more on the same day on purpose: a text of your own, e.g. 'second round'")] = None,
) -> dict:
    """Create up to 20 tasks in one call, without duplicates on a retry.
    All rows are checked first (title, dates, parent, labels); if any is
    wrong nothing is written and errors says which row and why. The response
    says per row: created, existed (already there from an earlier attempt
    today), failed or not_tried. If the call is interrupted or rows are
    left: run exactly the same call again, and only what is missing is
    created. The same row on the same day counts as the same task, also if it
    has been completed since (see now); a task that was deleted is created
    again. The day changes at midnight in MARVIN_TIMEZONE, Day Starts At not
    counted in: after that the same call gives duplicates, so read the list
    first and send only what is missing. Two equal rows in one call give
    two tasks. Clock time, reminders, subtasks, size and
    other fields: create_task or update_task. Show the user the list first
    when there are more than 10."""
    try:
        rows, errors, notes = [], [], {}
        for i, row in enumerate(tasks, 1):
            try:
                data = await row_data(row)
                notes[i] = await refs.check(data.get("parentId"), row.label_ids, creating=True)
                rows.append(data)
            except (MarvinRateLimited, DailyBudgetExceeded, QueueTimeout):
                raise
            except MarvinError as exc:
                errors.append({"row": i, "title": row.title, "error": str(exc)})
        if errors:
            return {"error": f"{len(errors)} of {len(tasks)} rows are wrong; nothing was written.", "errors": errors}
        date, seen = local_today(), {}
        results: list[dict[str, Any]] = []
        stopped = None
        for i, data in enumerate(rows, 1):
            key = json.dumps(data, sort_keys=True)
            seen[key] = seen.get(key, 0) + 1
            out_row: dict[str, Any] = {"row": i, "title": data["title"]}
            results.append(out_row)
            if stopped or not rt.current_scope().may_start_in(0):
                out_row["status"] = "not_tried"
                stopped = stopped or "The time for one call ran out."
                continue
            task_id = row_id(data, batch or "", date, seen[key])
            out_row["task_id"] = task_id
            if notes[i]:
                out_row["notes"] = notes[i]
            try:
                doc = await get_client().add_task_once({"_id": task_id, **data})
                if not isinstance(doc, dict) or doc.get("_id") != task_id:
                    raise MarvinError("Marvin's response lacks the task's id; check in the app.")
                out_row["status"] = "existed" if doc.get("alreadyExisted") else "created"
                if doc.get("alreadyExisted"):
                    out_row["now"] = {"title": doc.get("title"), "done": bool(doc.get("done")), "day": doc.get("day")}
            except (MarvinError, DailyBudgetExceeded, QueueTimeout) as exc:
                out_row["status"] = "failed"
                out_row["error"] = str(exc)
                if getattr(exc, "outcome_unknown", False):
                    out_row["write_outcome"] = "unknown"
                stopped = f"Row {i} failed."
        count = {s: sum(1 for r in results if r["status"] == s) for s in ("created", "existed", "failed", "not_tried")}
        out: dict[str, Any] = {"count": {k: v for k, v in count.items() if v}, "tasks": results}
        if stopped:
            out["warnings"] = [f"{stopped} Run exactly the same call again: only what is missing is created."]
        given = {"note": any(r.note for r in tasks), "label_ids": any(r.label_ids for r in tasks),
                 "time_estimate_minutes": any(r.time_estimate_minutes for r in tasks),
                 "priority": any(r.priority for r in tasks)}
        return await features.add_warnings(out, given)
    except Exception as e:
        return tool_error(e)
