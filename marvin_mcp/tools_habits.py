"""Habits: create, pause and resume, and mode and pause in plain words (1.10.0).

A habit is its own document (db Habits). The forms were read 2027-01-01:
track as Marvin's own MCP writes it, build and quit as the app 1.73 writes
them when the questions of its guide are skipped. Only forms that were read
are built: build and quit exist here for every day only, periods longer than
a month and "cut down to at most N" do not.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from . import features, refs
from .client import MarvinError
from .server import (
    ADDITIVE,
    IDEMPOTENT_WRITE,
    check_iso_date,
    clean_title,
    get_client,
    mcp,
    now_ms,
    protected,
    tool_error,
    user_today,
)
from .shared_lists import exclusive, new_hex_id, write_field

ISO_DAYS = {"monday": 1, "tuesday": 2, "wednesday": 3, "thursday": 4, "friday": 5, "saturday": 6, "sunday": 7}
Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MODE_TEXT = {
    "track": "Tracking", "build": "Building (a new habit)",
    "quit": "Quitting (not at all)", "reduce": "Reducing (at most target)",
}
UNTIL_RESUMED = "until the user resumes it"


def habit_mode(habit: dict) -> str:
    """track, build, quit or reduce. A habit from before 1.73 lacks the field and counts as track."""
    mode = habit.get("habitMode") or "track"
    return "quit" if mode == "reduce" and habit.get("target") == 0 else mode


def active_pause(habit: dict, today: str) -> dict | None:
    """The pause in force today: from <= today, and until missing or after today."""
    for p in reversed(habit.get("habitPauses") or []):
        if isinstance(p, dict) and str(p.get("from") or "") <= today and (not p.get("until") or p["until"] > today):
            return p
    return None


async def describe(habits: list[dict], shown: list[dict]) -> None:
    """Adds mode and pause in plain words to the compact habits."""
    today = await user_today() if any(h.get("habitPauses") for h in habits if isinstance(h, dict)) else ""
    for habit, out in zip(habits, shown):
        if not isinstance(habit, dict):
            continue
        mode = habit_mode(habit)
        out["mode"] = MODE_TEXT.get(mode, mode)
        out.pop("habitMode", None)
        pause = active_pause(habit, today)
        out["paused"] = pause is not None
        if pause:
            out["paused_until"] = pause.get("until") or UNTIL_RESUMED
            if pause.get("reason"):
                out["pause_reason"] = pause["reason"]


def base_doc(title: str, today: str) -> dict[str, Any]:
    ts = now_ms()
    return {
        "_id": new_hex_id(), "db": "Habits", "createdAt": ts, "updatedAt": ts, "title": title, "note": "",
        "parentId": "unassigned", "labelIds": [], "isStarred": 0, "isFrogged": 0, "history": [],
        "period": "day", "askOn": [1, 2, 3, 4, 5, 6, 7], "startDate": today, "endDate": None,
        "startTime": None, "time": None, "timeEstimate": 0, "showInDayView": True, "showInCalendar": False,
        "showAfterRecord": False, "showAfterSuccess": False, "habitDayDisplay": ["bottom"], "sendReminders": False,
        "reminderDays": None, "reminderText": None, "reminderTimes": None,
    }


TRACK = {"habitMode": "track", "isPositive": True, "target": 1, "units": "times", "recordType": "boolean",
         "color": "#3EA6D8", "icon": "lucide-activity"}
_GUIDED = {"units": "times", "recordType": "boolean", "icon": "", "dailySection": "", "endTime": None,
           "intervalDays": None, "intervalFrom": None, "restAfterDone": None, "fieldUpdates": {}}
BUILD = {**_GUIDED, "habitMode": "build", "isPositive": True, "target": 1, "color": "#a3db69",
         "habitGoalTarget": 3, "habitWhy": [], "habitEnjoy": "", "habitAnchor": ""}
QUIT = {**_GUIDED, "habitMode": "reduce", "isPositive": False, "target": 0, "color": "#ffbc75",
        "habitGoalTarget": None, "habitKeptGoal": 1, "habitPace": "", "habitReplacement": "",
        **{k: [] for k in ("habitNeeds", "habitMoments", "habitReplacements", "habitFriction", "habitHow",
                           "habitBetter", "habitMiss", "habitCutWays", "habitRules")}}


@mcp.tool(annotations=ADDITIVE)
async def create_habit(
    title: Annotated[str, Field(description="Short, e.g. 'Drink water'")],
    mode: Annotated[Literal["track", "build", "quit"], Field(
        description="track = follow up (default), build = build a new habit, quit = stop entirely")] = "track",
    period: Annotated[Literal["day", "week", "month"], Field(description="track only")] = "day",
    target: Annotated[int, Field(description="How many per period. track only", ge=1)] = 1,
    units: Annotated[str | None, Field(
        description="track only, for something measured (glasses, minutes, pages). Omit for a habit that is ticked")] = None,
    weekdays: Annotated[list[Weekday] | None, Field(description="Only on these days. track with period day only")] = None,
    every_n_days: Annotated[int | None, Field(
        description="Every N days. track only, without period, target and weekdays", ge=2)] = None,
    note: Annotated[str | None, Field(description="Note (markdown)")] = None,
    parent_id: Annotated[str | None, Field(description="Category or project")] = None,
    label_ids: Annotated[list[str] | None, Field(description="Label IDs (from get_labels)")] = None,
    time_estimate_minutes: Annotated[int | None, Field(description="Time estimate in minutes", ge=1)] = None,
) -> dict:
    """Create a habit: track it, build a new one or quit something.
    Examples: every day (title only); weekdays ["monday","thursday"];
    period week and target 3 (three times a week); target 6 and units
    "glasses"; every_n_days 2. build and quit are beta in Marvin and apply
    to every day here; the guide's questions (why, when, what instead) are
    left empty and are filled in by the user in the app. Cutting down to a
    limit, quarterly and yearly habits, reminders and showing the habit as
    a task are set in the app. The same title twice gives two habits.
    Requires the Full Access Token."""
    try:
        title = clean_title(title)
        if mode != "track" and (period != "day" or target != 1 or units or weekdays or every_n_days):
            raise MarvinError(f"mode={mode} applies to every day: omit period, target, units, weekdays and "
                              "every_n_days, and change them in the app afterwards. Nothing was written.")
        if every_n_days and (period != "day" or target != 1 or weekdays):
            raise MarvinError("every_n_days cannot be combined with period, target or weekdays; nothing was written.")
        if weekdays and period != "day":
            raise MarvinError("weekdays requires period day; nothing was written.")
        notes: list[str] = []
        doc = base_doc(title, await user_today())
        doc |= {"track": TRACK, "build": BUILD, "quit": QUIT}[mode]
        doc = {k: (list(v) if isinstance(v, list) else v) for k, v in doc.items()}
        if mode == "track":
            doc |= {"period": period, "target": target}
            if units and units.strip():
                doc |= {"units": units.strip(), "recordType": "number"}
            if weekdays:
                doc["askOn"] = sorted({ISO_DAYS[d] for d in weekdays})
            if every_n_days:
                doc["intervalDays"] = every_n_days
        if note:
            doc["note"] = protected(note, notes)
        if parent_id:
            doc["parentId"] = parent_id
        if label_ids:
            doc["labelIds"] = label_ids
        if time_estimate_minutes:
            doc["timeEstimate"] = time_estimate_minutes * 60_000
        notes += await refs.check(parent_id, label_ids, creating=True)
        await get_client().create_doc(doc)
        out: dict[str, Any] = {"created": True, "habit_id": doc["_id"], "title": title, "mode": MODE_TEXT[mode]}
        if notes:
            out["notes"] = notes
        return await features.add_warnings(out, {"label_ids": label_ids}, "habits")
    except Exception as e:
        return tool_error(e)


@mcp.tool(annotations=IDEMPOTENT_WRITE)
async def pause_habit(
    habit_id: Annotated[str, Field(description="Habit ID (from list_habits)")],
    action: Annotated[Literal["pause", "resume"], Field(description="pause = pause from today, resume = resume today")],
    until: Annotated[str | None, Field(
        description="pause only: the day the habit comes back, YYYY-MM-DD. Omit for a pause until it is resumed")] = None,
    reason: Annotated[str | None, Field(description="pause only: optional reason")] = None,
) -> dict:
    """Pause a habit, or resume it, like Pause and Resume in the app.
    A pause always starts today (MARVIN_TIMEZONE, Day Starts At counted in).
    If the habit is already paused nothing is written; resume it first to
    change the end day. Earlier pauses stay in the habit's history. Three
    calls, and the Full Access Token."""
    try:
        today = await user_today()
        if action == "resume" and (until or reason):
            raise MarvinError("until and reason are for pause only; nothing was written.")
        if until:
            check_iso_date(until, "until")
            if until <= today:
                raise MarvinError(f"until is the day the habit comes back and must be after today ({today}); nothing was written.")
        async with exclusive(habit_id):
            habit = await get_client().get_doc(habit_id)
            if not isinstance(habit, dict) or habit.get("db") != "Habits":
                raise MarvinError(f"{habit_id!r} is not a habit; nothing was written. Get the id with list_habits.")
            pauses = list(habit.get("habitPauses") or [])
            pause = active_pause(habit, today)
            out: dict[str, Any] = {"habit_id": habit_id, "title": habit.get("title")}
            if (pause is not None) == (action == "pause"):
                state = {"paused": pause is not None}
                if pause:
                    state["paused_until"] = pause.get("until") or UNTIL_RESUMED
                return {**out, "changed": False, **state, "note": "It was already so; nothing was written."}
            if action == "pause":
                new = [*pauses, {"from": today, "until": until, **({"reason": reason.strip()} if reason and reason.strip() else {})}]
            else:
                new = [{**p, "until": today} if isinstance(p, dict) and active_pause({"habitPauses": [p]}, today) else p
                       for p in pauses]
            _, warnings = await write_field(habit, "habitPauses", new)
        out |= {"changed": True, "paused": action == "pause"}
        if action == "pause":
            out["paused_until"] = until or UNTIL_RESUMED
        if warnings:
            out["warnings"] = warnings
            out["before_write"] = pauses
        return out
    except Exception as e:
        return tool_error(e)
