"""Which features are on in the account (1.10.0).

Every feature on the app's Features page has the ProfileItems document
`strategies.<name>` with `val` true/false (read in a test account
2027-01-01). The document exists only once the feature has been set; until
then Marvin's own default applies, which the API does not show. The tools
therefore say `not_set` and do not guess the default.

The phone app can have its own state for a feature. It is not read here.

The API has no list of ProfileItems, so every key costs one /doc, cached for
an hour by profile.py. This server never turns features on or off.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from pydantic import Field

from . import profile as prof
from . import retry as rt
from .client import MarvinError
from .server import READONLY, get_client, mcp, tool_error

logger = logging.getLogger(__name__)

# Name in strategies.<name> -> the name on the Features page (read 2027-01-01).
TITLES = {
    "MIP": "Most Important Projects", "backburner": "Backburner", "calendarSync": "Calendar Sync",
    "dayPlanning": "Day Planning", "eatFrog": "Dread Levels (Eat the Frog)", "endDates": "End Dates",
    "goals": "Goals & Objectives", "habits": "Habits", "labels": "Labels (Tags)", "notebook": "Notebooks",
    "notes": "Item Notes", "orbit": "Orbit", "planAhead": "Planning Ahead", "priorities": "Importance Levels",
    "reminders": "Reminders", "review": "Review Date", "rewardPoints": "Reward Points",
    "rewardTasks": "Reward Tasks", "snooze": "Snooze", "startDates": "Start Dates",
    "subtasks": "Subtasks (Checklist)", "taskSize": "Size (T-Shirt Sizes)", "timeBlocking": "Time Blocking",
    "timeEstimates": "Duration Estimates", "trackTime": "Time Tracking",
}
# Without a saved setting these were off in the test account. Whether that
# holds in other accounts is not known, so the warning only says "may be off".
MAYBE_OFF = frozenset({"endDates", "review", "rewardTasks", "taskSize"})
# What is read when nothing is asked for: the features the write tools touch most.
STANDARD = ("habits", "goals", "labels", "MIP", "priorities", "orbit", "backburner", "planAhead",
            "startDates", "timeBlocking", "notebook", "snooze")
# Tool parameter -> feature. Only pairs where the feature's name on the
# Features page is the field. Clock time is missing: which feature controls
# its display has not been read.
FIELD_FEATURES = {
    "priority": "priorities", "frog": "eatFrog", "size": "taskSize", "planned_week": "planAhead",
    "planned_month": "planAhead", "review_date": "review", "start_date": "startDates", "end_date": "endDates",
    "backburner": "backburner", "orbit": "orbit", "time_estimate_minutes": "timeEstimates",
    "label_ids": "labels", "subtasks": "subtasks", "subtasks_add": "subtasks", "note": "notes",
    "reminders": "reminders", "time_block_section": "timeBlocking",
    "is_reward": "rewardTasks", "reward_points": "rewardPoints", "snooze_until_unix_ms": "snooze",
    "perma_snooze_time": "snooze",
}
# New reads per write tool, so that the response is not held up: 4 x 3.1 s.
MAX_READS_PER_WRITE = 4


def title_of(name: str) -> str:
    return TITLES.get(name, name)


async def state_of(name: str) -> str:
    """'on', 'off', 'not_set' (no document) or 'unknown' (could not be read)."""
    val, exists, ok = await prof.read_profile_item(f"strategies.{name}")
    if not ok:
        return "unknown"
    if not exists or not isinstance(val, bool):
        return "not_set"
    return "on" if val else "off"


def _paused() -> bool:
    return get_client().limiter.cooldown_remaining > 0


async def warnings_for(names: list[str] | tuple[str, ...]) -> list[str]:
    """One warning per feature that is off, after a write that depends on it.
    If the state cannot be read nothing is said; if there is no time to read
    it the response says so."""
    off, unset, unread = [], [], []
    before = prof.fetches
    for name in dict.fromkeys(names):
        if not prof.is_cached(f"strategies.{name}") and get_client().has_full_access and (
                prof.fetches - before >= MAX_READS_PER_WRITE or _paused()
                or not rt.current_scope().may_start_in(5)):
            unread.append(title_of(name))
            continue
        state = await state_of(name)
        if state == "off":
            off.append(title_of(name))
        elif state == "not_set" and name in MAYBE_OFF:
            unset.append(title_of(name))
    out = [f"The feature {t} is off in Marvin: what was saved probably does not show until the user turns it on "
           "under Features." for t in off]
    out += [f"The feature {t} has no saved setting in this account and may be off: then what was saved does not show "
            "in the app." for t in unset]
    if unread:
        out.append(f"Not checked whether these features are on: {', '.join(unread)}.")
    return out


async def add_warnings(out: dict, given: dict[str, Any] | None = None, *names: str) -> dict:
    """Puts the warnings in `out`. `given`: parameter -> value; clearing a
    field does not warn. Runs after a finished write and therefore never
    raises: an error here must not look as if the write failed."""
    try:
        found = await warnings_for([*names, *(FIELD_FEATURES[k] for k, v in (given or {}).items()
                                              if k in FIELD_FEATURES and v not in (None, False, "", 0, [], {}))])
    except Exception:  # noqa: BLE001
        logger.exception("The feature check after a write failed")
        found = ["Not checked whether the features behind the fields are on."]
    if found:
        out["warnings"] = [*out.get("warnings", []), *found]
    return out


MISSED = {"carry": "Keep just one", "stack": "Keep them all", "skip": "Only the current one"}


@mcp.tool(annotations=READONLY)
async def get_features(
    names: Annotated[list[str] | None, Field(
        description="Only these features, by Marvin's internal name: " + ", ".join(sorted(TITLES)) +
                    ". Omit for the most common ones plus the settings")] = None,
) -> dict:
    """Show which Marvin features are on, and how rollover is set up.
    A field can be saved although its feature is off; it then does not show
    in the app. The response also has the settings for rollover, missed
    recurring tasks and automatic unscheduling. state: on, off, not_set
    (never changed; Marvin's default applies, which the API does not show)
    or unknown (could not be read). The state is for web and desktop; the
    phone app can have its own. Features are turned on and off by the user
    in the app (Features), never here. One call per feature and setting,
    cached for an hour: at most 20 the first time (about a minute), then 0.
    If there is no time to read them all the rest is listed in not_read.
    Requires the Full Access Token."""
    try:
        before = prof.fetches
        out: dict[str, Any] = {"features": {}}
        not_read: list[str] = []
        stop = False

        async def read(key: str):
            nonlocal stop
            if not prof.is_cached(key) and (stop or _paused() or not rt.current_scope().may_start_in(5)):
                stop = True
                not_read.append(key)
                return None, False, False
            return await prof.read_profile_item(key)

        if not get_client().has_full_access:
            raise MarvinError("get_features requires the Full Access Token, which is not configured.")
        for name in names if names is not None else STANDARD:
            if name not in TITLES:
                raise MarvinError(f"Unknown feature name {name!r}. Known: {', '.join(sorted(TITLES))}.")
            val, exists, ok = await read(f"strategies.{name}")
            state = "unknown" if not ok else ("on" if val else "off") if exists and isinstance(val, bool) else "not_set"
            out["features"][name] = {"title": title_of(name), "state": state}
        if names is None:
            out["settings"] = await _settings(read)
        if not_read:
            out["not_read"] = not_read
            out["warning"] = "There was no time to read every state. Run the tool again; what was read is cached."
        out["profile_reads"] = prof.fetches - before
        return out
    except Exception as e:
        return tool_error(e)


async def _settings(read) -> dict:
    async def setting(key: str) -> Any:
        val, exists, ok = await read(key)
        return val if ok and exists else "not_set" if ok else "unknown"

    def onoff(v: Any) -> Any:
        return ("on" if v else "off") if isinstance(v, bool) else v

    roll = onoff(await setting("strategies.rollover"))
    rollover: dict[str, Any] = {"state": roll}
    if roll == "on":
        rollover["tasks_with_a_time"] = onoff(await setting("strategySettings.rollover.rolloverTimedTasks"))
        rollover["tasks_synced_with_a_calendar"] = onoff(await setting("strategySettings.rollover.rolloverSyncedTasks"))
    missed = await setting("rtSettings.missedMode")
    unsched = onoff(await setting("strategySettings.dayPlanning.autoUnschedule"))
    auto: dict[str, Any] = {"state": unsched}
    if unsched == "on":
        auto["moves_to"] = await setting("strategySettings.dayPlanning.autoUnscheduleTo")
    return {
        "rollover": rollover,
        "missed_recurring_tasks": ({"value": missed, "app_name": MISSED[missed]}
                                   if isinstance(missed, str) and missed in MISSED else {"value": missed}),
        "auto_unschedule": auto,
        "day_starts_at": await setting("dayStartTime"),
    }
