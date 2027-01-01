"""Shorter read responses (1.10.0).

The read tools leave out empty values and fields that only Marvin's own
clients use. The rule is a block list: a field Marvin adds tomorrow comes
along until somebody decides otherwise. `raw=true` gives Marvin's response
untouched. The reason per field is in docs/field-reconciliation.md, section
1.10.0.

A field missing from a compact response is empty, 0 or false, or is listed in
DROP (left out whatever its value). Kept when empty: ALWAYS and KEEP_FALSE.
"""

from __future__ import annotations

from typing import Any

# Kept as they are when the document has them, also when empty or false.
ALWAYS = frozenset({"_id", "title", "db", "type", "parentId", "done"})
# Left out when empty, but false and 0 carry their own meaning.
KEEP_FALSE = {
    "habit": frozenset({"isPositive", "target", "history"}),  # false = at most target; 0 = not at all; [] = nothing recorded
    "goal": frozenset({"hasEnd"}),  # false = ongoing goal
}

# Bookkeeping for sync and display, shared by all documents.
_SYNC = {"_rev", "fieldUpdates", "updatedAt", "masterRank", "onboard", "imported", "restoredAt"}
DROP = {
    "item": frozenset(_SYNC | {
        "generatedAt", "echoedAt", "echoId", "recurring", "timeZoneOffset", "doneTz",
        "calURL", "calData", "etag",
        "email", "firstOrbitDate", "pinId",
        "snooze", "autoSnooze", "bugMeInterval", "autoSnoozeChosen", "remind",
        "marvinPoints", "mpNotes",
    }),
    "habit": frozenset(_SYNC | {
        "color", "icon", "habitDayDisplay", "bugMeInterval", "webNotifications",
        "userId", "timeZoneOffset", "nextShareAt", "nextReminderAt", "shareEmails",
    }),
    "goal": frozenset(_SYNC | {"color"}),
    "reminder": frozenset({"UserId", "Count", "token", "snooze", "autoSnooze", "bugMe", "canTrack", "sound"}),
}
_SUBTASK_DROP = frozenset({"_id", "snooze", "autoSnooze"})


def _empty(value: Any) -> bool:
    return value is None or value is False or value == "" or value == 0 or value == [] or value == {}


def _subtasks(subs: dict) -> dict:
    """Id -> {title, done, rank, ...}; the id is the key and is not repeated."""
    return {
        sid: {k: v for k, v in sub.items() if k not in _SUBTASK_DROP and (k in ("title", "done") or not _empty(v))}
        if isinstance(sub, dict) else sub
        for sid, sub in subs.items()
    }


def doc(value: Any, kind: str = "item") -> Any:
    if not isinstance(value, dict):
        return value
    drop, keep_false = DROP[kind], KEEP_FALSE.get(kind, frozenset())
    out: dict[str, Any] = {}
    for key, v in value.items():
        if key in ALWAYS:
            out[key] = v
        elif key in drop or key.startswith("g_rank_"):
            continue
        elif key.startswith("g_sec_") and not value.get("g_in_" + key.removeprefix("g_sec_")):
            continue  # the section stays after unlinking and would read as a link
        elif key in keep_false and v is not None and v != "":
            out[key] = v
        elif _empty(v):
            continue
        elif key == "firstScheduled" and v in ("unassigned", value.get("day")):
            continue
        elif key == "subtasks" and isinstance(v, dict):
            out[key] = _subtasks(v)
        elif key == "sections" and kind == "goal" and isinstance(v, list) and not any(
                isinstance(s, dict) and (s.get("title") or s.get("note")) for s in v):
            continue  # the goal's only, nameless default section
        else:
            out[key] = v
    return out


def docs(values: Any, kind: str = "item", *, raw: bool = False) -> Any:
    if raw or not isinstance(values, list):
        return values
    return [doc(v, kind) for v in values]
