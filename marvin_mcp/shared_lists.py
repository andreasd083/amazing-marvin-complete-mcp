"""Writes to documents that Marvin shares: labels, MIP, helper note (1.10.0).

The labels and Most Important Projects are one list each in ONE ProfileItems
document (`val`), so every write replaces the whole list. The API has no
conditional write. Therefore: read right before, change only our own entry
(the others go back untouched, also fields we do not know), write, check the
revision and read back.

The revision gives away a change that came in between: the response to
/doc/update should carry the number after the one read. If that change was
overwritten it cannot be read afterwards, so the list as it was read is put
in the response. A device that has not synced its own change yet does not
show here at all (inferred); the descriptions state the risk.
"""

from __future__ import annotations

import asyncio
import re
import secrets
from typing import Annotated, Any

from pydantic import Field

from . import features, refs
from .client import MarvinError, MarvinRateLimited
from .ratelimit import DailyBudgetExceeded, QueueTimeout
from .server import IDEMPOTENT_WRITE, RESET_HOOKS, clean_title, get_client, make_setters, mcp, now_ms, tool_error

LABELS_KEY = "strategySettings.labels"


_locks: dict[str, asyncio.Lock] = {}
RESET_HOOKS.append(_locks.clear)


def exclusive(doc_id: str) -> asyncio.Lock:
    """One call at a time on the same document, from the read to the read
    back. Without it two concurrent calls read the same list, and the second
    one writes away the first one's change."""
    return _locks.setdefault(doc_id, asyncio.Lock())


def new_hex_id() -> str:
    """An id in the form Marvin's own MCP gives labels and habits: a + 16 hex."""
    return "a" + secrets.token_hex(8)


def rev_number(doc: Any) -> int | None:
    m = re.match(r"(\d+)-", str(doc.get("_rev") or "")) if isinstance(doc, dict) else None
    return int(m.group(1)) if m else None


async def read_item(key: str) -> dict | None:
    """The document, read now. None when it does not exist; raises when it cannot be read."""
    doc = await get_client().get_doc(key)
    if isinstance(doc, dict) and doc.get("error") == "not_found":
        return None
    if not isinstance(doc, dict) or doc.get("db") != "ProfileItems":
        raise MarvinError(f"{key} could not be read in a form this tool understands; nothing was written.")
    return doc


async def write_field(before: dict, field: str, val: Any) -> tuple[Any, list[str]]:
    """Writes a field that is replaced as a whole, in a document just read.
    Checks the revision and reads back. Returns (the value afterwards, warnings)."""
    warnings: list[str] = []
    written = await get_client().update_doc(before["_id"], make_setters({field: val}))
    was, now = rev_number(before), rev_number(written)
    if was is not None and now is not None and now != was + 1:
        warnings.append(
            "Somebody else changed the same data in Marvin at the same time, and that change may have been "
            "overwritten. before_write shows how it looked right before; ask the user to check in the app.")
    got, more = await read_back(before["_id"], field, val)
    return got, warnings + more


async def read_back(doc_id: str, field: str, val: Any) -> tuple[Any, list[str]]:
    """An error here must not look as if the write failed."""
    try:
        after = await get_client().get_doc(doc_id)
    except (MarvinError, DailyBudgetExceeded, QueueTimeout):
        after = None
    if not isinstance(after, dict) or "error" in after:
        return val, ["The write was made but could not be read back."]
    got = after.get(field)
    if got != val:
        return got, ["What was read back is not what was written; something changed at the same time. Check in the app."]
    return got, []


async def write_item(key: str, before: dict | None, val: Any) -> tuple[Any, list[str]]:
    """Like write_field for `val` in a ProfileItems document, which is created if missing."""
    if before is not None:
        return await write_field(before, "val", val)
    ts = now_ms()
    await get_client().create_doc({"_id": key, "db": "ProfileItems", "createdAt": ts, "updatedAt": ts, "val": val})
    return await read_back(key, "val", val)


def list_of(doc: dict | None, key: str) -> list:
    val = doc.get("val") if doc else None
    if val is None:
        return []
    if not isinstance(val, list):
        raise MarvinError(f"{key} has an unknown form; nothing was written.")
    return list(val)


def must_exist(doc: dict | None, first: str) -> dict:
    """The shared list is never created here. That a fresh document works as
    the app expects is untested for these two lists, and a false "not found"
    would otherwise replace every entry with one."""
    if doc is None:
        raise MarvinError(f"The account has no such list yet; nothing was written. {first} in the Marvin app, "
                          "then this tool works.")
    return doc


# ---------------------------------------------------------------- Labels


@mcp.tool(annotations=IDEMPOTENT_WRITE)
async def create_label(
    title: Annotated[str, Field(description="The label's name, without @")],
    color: Annotated[str, Field(description="Color as #rrggbb")] = "#5aa469",
) -> dict:
    """Create a label, unless one with the same name already exists.
    If the name exists (case does not matter) the existing one is returned
    with created=false. Only create labels the user asked for.
    Risk: Marvin keeps all labels in one list and every write replaces the
    whole list. The tool reads the list right before and checks afterwards,
    but a label changed in the app at that very moment, or on a device that
    has not synced yet, can be lost; warnings says so when it is detected,
    and before_write then has the list as it was read, to compare with in
    the app. Three calls, and the Full Access Token. An account without any label
    list gets an error: create the first label in the app. Renaming,
    recoloring, grouping and deleting: in the app."""
    try:
        title = clean_title(title)
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise MarvinError(f"color must be #rrggbb, got {color!r}.")
        async with exclusive(LABELS_KEY):
            doc = must_exist(await read_item(LABELS_KEY), "Create the first label")
            labels = list_of(doc, LABELS_KEY)
            for lab in labels:
                if isinstance(lab, dict) and str(lab.get("title") or "").strip().casefold() == title.casefold():
                    return {"created": False, "label": lab, "note": "A label with that name already exists; nothing was written."}
            label = {"_id": new_hex_id(), "color": color, "title": title}
            after, warnings = await write_item(LABELS_KEY, doc, [*labels, label])
        refs.add_label(label["_id"])
        out: dict[str, Any] = {"created": True, "label": label, "label_count": len(after or [])}
        if warnings:
            out["warnings"] = warnings
            out["before_write"] = labels
        return await features.add_warnings(out, None, "labels")
    except Exception as e:
        return tool_error(e)


# ------------------------------------------------ Most Important Projects

MIP_KEY = "MIP"
# Projects in the list that are not among the open ones are read one by one, at most this many.
MIP_MAX_CHECKS = 5


async def mip_state(open_projects: dict[str, dict]) -> dict:
    """The MIP list with what each id is. Open projects are taken from
    `open_projects`; the others (done or deleted) cost one /doc per id."""
    doc = await read_item(MIP_KEY)
    rows, checks = [], 0
    for pid in list_of(doc, MIP_KEY):
        if pid in open_projects:
            rows.append({"_id": pid, "title": open_projects[pid].get("title"), "state": "open"})
            continue
        row = {"_id": pid, "state": "not_checked"}
        if isinstance(pid, str) and checks < MIP_MAX_CHECKS:
            checks += 1
            try:
                found = await get_client().get_doc(pid, retry_429=False)
            except MarvinRateLimited:
                found, checks = None, MIP_MAX_CHECKS  # do not wait out the pause for the rest
            except (MarvinError, DailyBudgetExceeded, QueueTimeout):
                found = None
            if isinstance(found, dict) and found.get("error") == "not_found":
                row["state"] = "deleted"
            elif isinstance(found, dict) and found.get("db"):
                row["title"] = found.get("title")
                row["state"] = "done" if found.get("done") else "open"
        rows.append(row)
    return {"count": len(rows), "projects": rows}


@mcp.tool(annotations=IDEMPOTENT_WRITE)
async def set_mip(
    project_id: Annotated[str, Field(description="The project's id. With important=false the id of a deleted project works too")],
    important: Annotated[bool, Field(description="true = mark as important, false = remove the mark")],
) -> dict:
    """Mark or unmark a project as a Most Important Project (MIP).
    Show which ones are marked: get_categories(include_mip=true). A deleted
    project can stay in the list (state deleted there); remove it with
    important=false. Only open projects can be marked, not categories. The
    app has a limit on how many (usually 3) that the API does not show and
    this tool does not enforce; what the app does above it is untested. The
    response says how many there are: ask the user before going over 3.
    Risk: Marvin keeps the marks in one list and every write replaces the
    whole list. The tool reads right before and checks afterwards, but a
    change in the app at that very moment, or on a device that has not
    synced yet, can be lost; warnings says so when it is detected, and
    before_write then has the ids as they were read. Three to four calls, and the Full Access Token. An account without such a list
    gets an error: mark the first project in the app."""
    try:
        title = None
        if important:
            proj = await get_client().get_doc(project_id)
            if not isinstance(proj, dict) or proj.get("error") == "not_found":
                raise MarvinError(f"The project {project_id!r} does not exist; nothing was written.")
            if proj.get("db") != "Categories" or proj.get("type") != "project":
                raise MarvinError("Only projects can be Most Important Projects; nothing was written.")
            if proj.get("done"):
                raise MarvinError("The project is done; nothing was written.")
            title = proj.get("title")
        async with exclusive(MIP_KEY):
            doc = await read_item(MIP_KEY)
            ids = list_of(doc, MIP_KEY)
            out: dict[str, Any] = {"project_id": project_id, **({"title": title} if title else {})}
            if (project_id in ids) == important:
                return {**out, "changed": False, "mip_count": len(ids), "note": "It was already so; nothing was written."}
            doc = must_exist(doc, "Mark the first project")
            new = [*ids, project_id] if important else [x for x in ids if x != project_id]
            after, warnings = await write_item(MIP_KEY, doc, new)
        out |= {"changed": True, "important": important, "mip_count": len(after or [])}
        if warnings:
            out["warnings"] = warnings
            out["before_write"] = ids
        return await features.add_warnings(out, None, "MIP") if important else out
    except Exception as e:
        return tool_error(e)
