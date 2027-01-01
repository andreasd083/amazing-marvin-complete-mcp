"""The helper note at the top of a day (1.10.0).

The same document that Marvin's own MCP writes (read 2027-01-01):
ProfileItems `aiDayNote.<mon...sun>`, one per weekday. The weekday follows
from the date alone, so neither timezone nor language affects the key. A note
with another date than the day asked for is last week's and counts as none.
"""

from __future__ import annotations

from datetime import date as date_cls
from datetime import timedelta
from typing import Annotated, Any

from pydantic import BaseModel, Field

from .chain import Chain
from .client import MarvinError
from .server import IDEMPOTENT_WRITE, READONLY, check_iso_date, get_client, mcp, now_ms, tool_error, user_today
from .shared_lists import exclusive, read_item, write_item

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TEXT_MAX = 700
DAYS_AHEAD = 6


class Step(BaseModel):
    title: str | None = Field(None, description="Only needed without task_id, or to say it shorter")
    task_id: str | None = Field(None, description="The task or project the step is about")
    hint: str | None = Field(None, description="A small first action")


class Stuck(BaseModel):
    reason: str = Field(description="A short reason for getting stuck, e.g. 'It feels too big'")
    tip: str = Field(description="A small first action for that reason")


async def note_day(value: str) -> str:
    today = await user_today()
    day = today if value == "today" else value
    check_iso_date(day, "date")
    first = date_cls.fromisoformat(today)
    last = first + timedelta(days=DAYS_AHEAD)
    if not first <= date_cls.fromisoformat(day) <= last:
        raise MarvinError(f"date must be today or at most {DAYS_AHEAD} days ahead ({today} to {last}), got {day}.")
    return day


def key_for(day: str) -> str:
    return f"aiDayNote.{WEEKDAYS[date_cls.fromisoformat(day).weekday()]}"


def current(doc: dict | None, day: str) -> dict | None:
    val = doc.get("val") if doc else None
    return val if isinstance(val, dict) and val.get("date") == day else None


DateArg = Annotated[str, Field(description="YYYY-MM-DD or 'today': today or at most 6 days ahead")]


@mcp.tool(annotations=READONLY)
async def get_helper_note(date: DateArg = "today") -> dict:
    """Read the helper note shown at the top of a day in Marvin.
    It is the short guidance written by an AI (text, focus steps, tips for
    getting unstuck), not the user's own Day Notes. note is null when the
    day has none. One call, and the Full Access Token."""
    try:
        day = await note_day(date)
        return {"date": day, "note": current(await read_item(key_for(day)), day)}
    except Exception as e:
        return tool_error(e)


@mcp.tool(annotations=IDEMPOTENT_WRITE)
async def set_helper_note(
    date: DateArg = "today",
    text: Annotated[str | None, Field(description="Two or three calm sentences about the day, at most 700 characters, no markdown")] = None,
    steps: Annotated[list[Step] | None, Field(description="1-3 focus steps in order", max_length=3)] = None,
    stuck: Annotated[list[Stuck] | None, Field(description="At most 4 reasons for getting stuck, with tips", max_length=4)] = None,
    one_line: Annotated[str | None, Field(description="The line shown when the note is collapsed")] = None,
    done_message: Annotated[str | None, Field(description="Shown when all steps are done")] = None,
    written_by: Annotated[str, Field(description="Your name; the note says who wrote it")] = "AI assistant",
    clear: Annotated[bool, Field(description="true = remove the day's note")] = False,
    replace: Annotated[bool, Field(description="true = replace a note that already exists for the day")] = False,
) -> dict:
    """Write, replace or remove the helper note at the top of a day.
    If the day already has a note nothing is written: the response shows it,
    and replace=true replaces all of it (text, steps and tips). What is
    replaced or removed always comes along as previous_note. A step with
    task_id gets the task's title if title is omitted. If the user has
    turned helper notes off in the app the note does not show; that state
    cannot be read here. Three calls plus one per step with task_id, and the
    Full Access Token."""
    try:
        if clear == bool(text and text.strip()):
            raise MarvinError("Give text to write a note, or clear=true to remove it.")
        if text and len(text) > TEXT_MAX:
            raise MarvinError(f"text is {len(text)} characters; at most {TEXT_MAX}.")
        for i, st in enumerate(steps or [], 1):
            if not (st.title and st.title.strip()) and not st.task_id:
                raise MarvinError(f"Step {i} has neither title nor task_id.")
        day = await note_day(date)
        key = key_for(day)
        async with exclusive(key):
            doc = await read_item(key)
            old = current(doc, day)
            if clear:
                if old is None:
                    return {"date": day, "changed": False, "note": "The day had no helper note; nothing was written."}
                _, warnings = await write_item(key, doc, None)
                return {"date": day, "cleared": True, "previous_note": old, **({"warnings": warnings} if warnings else {})}
            if old is not None and not replace:
                return {"date": day, "written": False, "needs_replace": True, "current_note": old,
                        "note": "The day already has a helper note; nothing was written. Replace it with replace=true."}
            c = Chain()
            rows = []
            for i, st in enumerate(steps or [], 1):
                row: dict[str, Any] = {"title": (st.title or "").strip()}
                if st.task_id:
                    task = await c.step(f"read step {i}", lambda tid=st.task_id: get_client().get_doc(tid))
                    if not isinstance(task, dict) or task.get("db") not in ("Tasks", "Categories"):
                        raise MarvinError(f"Step {i}: {st.task_id!r} is neither a task nor a project; nothing was written.")
                    row = {"title": row["title"] or task.get("title") or "", "taskId": st.task_id}
                if st.hint:
                    row["hint"] = st.hint
                rows.append(row)
            val: dict[str, Any] = {"date": day, "text": text.strip(), "from": written_by, "steps": rows,
                                   "stuck": [x.model_dump() for x in stuck or []], "writtenAt": now_ms()}
            if one_line:
                val["oneLine"] = one_line
            if done_message:
                val["doneMessage"] = done_message
            after, warnings = await write_item(key, doc, val)
        out: dict[str, Any] = {"date": day, "written": True, "helper_note": after}
        if old is not None:
            out["previous_note"] = old
        if warnings:
            out["warnings"] = warnings
        return out
    except Exception as e:
        return tool_error(e)
