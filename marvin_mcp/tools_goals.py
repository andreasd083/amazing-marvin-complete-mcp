"""Goals and dreams: create, change and link (1.10.0).

A goal is its own document (db Goals). The fields and transitions were read
in goals that Marvin's own MCP created and changed (2027-01-01); a dream is a
goal with status `backburner`. A link lives on the task, project or category
(`g_in_<goalId>`, `g_sec_<goalId>`), not on the goal.
"""

from __future__ import annotations

import secrets
import string
from typing import Annotated, Any, Literal

from pydantic import Field

from . import features
from . import retry as rt
from .chain import Chain
from .client import MarvinError
from .server import (
    ADDITIVE,
    IDEMPOTENT_WRITE,
    check_iso_date,
    clean_title,
    get_client,
    make_setters,
    mcp,
    now_ms,
    tool_error,
    user_today,
)

STATUS_TEXT = {"pending": "not started", "active": "active", "paused": "paused", "backburner": "dream", "done": "reached"}
START_STATUS = {"not_started": "pending", "active": "active", "dream": "backburner"}
# Transition -> the states it may start from.
FROM = {
    "start": {"pending"}, "pause": {"pending", "active"}, "resume": {"paused"},
    "reached": {"pending", "active"}, "not_reached": {"done"},
    "dream": {"pending", "active"}, "not_dream": {"backburner"},
}
MAX_LINKS = 10


def describe(goal: dict, out: dict) -> None:
    """The state in plain words in get_goals."""
    status = goal.get("status")
    out["status_text"] = STATUS_TEXT.get(status, status)
    out["is_dream"] = status == "backburner"


def transition(goal: dict, action: str) -> dict[str, Any]:
    """The fields that change. Raises when the goal is not in a state the transition starts from."""
    status = goal.get("status")
    if status not in FROM[action]:
        raise MarvinError(f"The goal is {STATUS_TEXT.get(status, status)}; {action} is not possible from there. Nothing was written.")
    ts = now_ms()
    if action == "start":
        return {"status": "active", "startedAt": ts}
    if action == "pause":
        return {"status": "paused", "pausedAt": ts, "pausedFrom": status}
    if action == "resume":
        since = goal.get("pausedAt")
        length = max(0, ts - int(since)) if isinstance(since, (int, float)) else 0
        return {"status": goal.get("pausedFrom") or "active", "pausedAt": None, "pausedFrom": None,
                "pausedTotal": int(goal.get("pausedTotal") or 0) + length}
    if action == "reached":
        if not goal.get("hasEnd"):
            raise MarvinError("Only goals with a finish line can be reached; this one is ongoing. Nothing was written.")
        return {"status": "done", "doneAt": ts}
    if action == "not_reached":
        return {"status": "active", "doneAt": None}
    if action == "dream":
        return {"status": "backburner", "committed": False}
    return {"status": "pending"}


@mcp.tool(annotations=ADDITIVE)
async def save_goal(
    goal_id: Annotated[str | None, Field(description="The goal's id (from get_goals). Omit to create a new one")] = None,
    title: Annotated[str | None, Field(description="The goal's title. Required for a new one")] = None,
    why: Annotated[list[str] | None, Field(description="The reasons for the goal; replaces the whole list. [] empties it")] = None,
    has_finish_line: Annotated[bool | None, Field(
        description="true = the goal can be reached (default for a new one), false = ongoing goal without an end")] = None,
    deadline: Annotated[str | None, Field(description="YYYY-MM-DD, '' removes. Only goals with a finish line")] = None,
    start_as: Annotated[Literal["not_started", "active", "dream"] | None, Field(
        description="New goal only: not started (default), active or a dream")] = None,
    action: Annotated[Literal["start", "pause", "resume", "reached", "not_reached", "dream", "not_dream"] | None, Field(
        description="Existing goal only: change state. dream turns the goal into a dream, not_dream back into a goal")] = None,
) -> dict:
    """Create a goal or a dream, or change one that exists.
    A dream is a goal the user has not committed to yet. Without goal_id a
    new one is created (the same call twice gives two goals); with goal_id
    only what is given changes, and what was replaced comes along as
    previous. Invalid dates are rejected; a date that has passed gives a
    warning. A state that cannot be reached from the current one is rejected
    before the write. Link tasks with link_to_goal. One call for a new goal,
    two for a change; requires the Full Access Token. A dream's year and
    group, milestones, sections, check-ins and deleting the goal: in the
    app."""
    try:
        if title is not None:
            title = clean_title(title)
        reasons = [w.strip() for w in why if w.strip()] if why is not None else None
        if deadline:
            check_iso_date(deadline, "deadline")
        warnings = []
        if deadline and deadline < await user_today():
            warnings.append(f"The deadline {deadline} has already passed.")
        if goal_id is None:
            out = await _create(title, reasons, has_finish_line, deadline, start_as, action)
        else:
            out = await _update(goal_id, title, reasons, has_finish_line, deadline, start_as, action)
        if warnings:
            out["warnings"] = warnings
        return await features.add_warnings(out, None, "goals")
    except Exception as e:
        return tool_error(e)


async def _create(title, why, has_finish_line, deadline, start_as, action) -> dict:
    if not title:
        raise MarvinError("A new goal requires title; to change an existing one give goal_id. Nothing was written.")
    if action:
        raise MarvinError("action is for an existing goal; use start_as for a new one. Nothing was written.")
    finish = has_finish_line is not False
    if deadline and not finish:
        raise MarvinError("An ongoing goal has no deadline; nothing was written.")
    ts = now_ms()
    status = START_STATUS[start_as or "not_started"]
    doc: dict[str, Any] = {
        "_id": "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(20)),
        "db": "Goals", "createdAt": ts, "updatedAt": ts, "fieldUpdates": {}, "title": title, "parentId": "unassigned",
        "labelIds": [], "isStarred": 0, "hideInDayView": False, "sections": [{"_id": "d", "title": ""}],
        "status": status, "hasEnd": finish, "kind": "finish" if finish else "ongoing",
        "dueDate": (deadline or "") if finish else None,
    }
    if finish:
        doc["taskProgress"] = True
    if why:
        doc["motivations"] = why
    if status == "active":
        doc["startedAt"] = ts
    await get_client().create_doc(doc)
    return {"created": True, "goal_id": doc["_id"], "title": title, "status_text": STATUS_TEXT[status],
            "is_dream": status == "backburner"}


async def _read_goal(goal_id: str) -> dict:
    goal = await get_client().get_doc(goal_id)
    if not isinstance(goal, dict) or goal.get("db") != "Goals":
        raise MarvinError(f"{goal_id!r} is not a goal; nothing was written. Get the id with get_goals.")
    return goal


async def _update(goal_id, title, why, has_finish_line, deadline, start_as, action) -> dict:
    if start_as:
        raise MarvinError("start_as is for a new goal only; use action. Nothing was written.")
    if title is None and why is None and has_finish_line is None and deadline is None and not action:
        raise MarvinError("Nothing to change was given.")
    goal = await _read_goal(goal_id)
    fields: dict[str, Any] = {}
    if title is not None:
        fields["title"] = title
    if why is not None:
        fields["motivations"] = why
    finish = bool(goal.get("hasEnd")) if has_finish_line is None else has_finish_line
    if has_finish_line is not None and has_finish_line != bool(goal.get("hasEnd")):
        fields |= {"hasEnd": finish, "kind": "finish" if finish else "ongoing"}
        if not finish:
            fields["dueDate"] = None
    if deadline and not finish:
        raise MarvinError("An ongoing goal has no deadline; set has_finish_line=true as well. Nothing was written.")
    if deadline is not None and finish:
        fields["dueDate"] = deadline
    if action:
        fields |= transition({**goal, "hasEnd": finish}, action)
    changed = {k: v for k, v in fields.items() if k not in goal or goal[k] != v}
    out: dict[str, Any] = {"goal_id": goal_id}
    if changed:
        await get_client().update_doc(goal_id, make_setters(changed))
        out["changed"] = sorted(changed)
        out["previous"] = {k: goal.get(k) for k in changed if k in ("title", "motivations", "dueDate", "status", "kind")}
    else:
        out |= {"changed": [], "note": "It was already so; nothing was written."}
    now = {**goal, **changed}
    out["title"] = now.get("title")
    describe(now, out)
    return out


@mcp.tool(annotations=IDEMPOTENT_WRITE)
async def link_to_goal(
    goal_id: Annotated[str, Field(description="The goal's id (from get_goals)")],
    item_ids: Annotated[list[str], Field(description="Tasks, projects or categories, at most 10", min_length=1, max_length=MAX_LINKS)],
    linked: Annotated[bool, Field(description="true = link, false = remove the link")] = True,
) -> dict:
    """Link tasks or projects to a goal, or remove the link.
    The link is written on each task or project, not on the goal. The
    response gives the outcome per id in results. Progress is computed by
    the app. One call for the goal and two per id; requires the Full Access
    Token. Habits and trackers are linked in the app."""
    try:
        goal = await _read_goal(goal_id)
        sections = goal.get("sections") or []
        section = sections[0].get("_id") if sections and isinstance(sections[0], dict) else None
        if linked and not section:
            raise MarvinError("The goal has no sections, and then the form of the link is not known; nothing was written.")
        results, c = [], Chain()
        out: dict[str, Any] = {"goal_id": goal_id, "title": goal.get("title"), "results": results}
        c.extra = {"results": results}
        late = False
        for item_id in dict.fromkeys(item_ids):
            late = late or not rt.current_scope().may_start_in(0)
            if late:  # rather a partial answer than one after the client gave up
                results.append({"item_id": item_id, "ok": False, "error": "Not tried: the time for one call ran out. Run again for these."})
                continue
            doc = await c.step(f"read {item_id}", lambda i=item_id: get_client().get_doc(i))
            if not isinstance(doc, dict) or doc.get("db") not in ("Tasks", "Categories"):
                results.append({"item_id": item_id, "ok": False, "error": "Does not exist, or is not a task, project or category."})
                continue
            row = {"item_id": item_id, "title": doc.get("title"), "ok": True, "linked": linked}
            if bool(doc.get(f"g_in_{goal_id}")) == linked:
                results.append({**row, "changed": False})
                continue
            fields: dict[str, Any] = {f"g_in_{goal_id}": linked}
            if linked:
                fields[f"g_sec_{goal_id}"] = section
            await c.step(f"write {item_id}", lambda i=item_id, f=fields: get_client().update_doc(i, make_setters(f)))
            results.append({**row, "changed": True})
        failed = sum(1 for r in results if not r["ok"])
        if failed:
            out["warnings"] = [f"{failed} of {len(results)} could not be {'linked' if linked else 'unlinked'}; see results."]
        return await features.add_warnings(out, None, "goals")
    except Exception as e:
        return tool_error(e)
