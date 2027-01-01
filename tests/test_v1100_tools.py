"""Tests for 1.10.0, the new tools for Marvin 1.73."""

import asyncio
from datetime import date, datetime, timedelta

import pytest

from marvin_mcp import features, retry, server, shared_lists, tools_batch, tools_goals, tools_habits, tools_helper_note
from marvin_mcp import tools_notebooks as nbt
from marvin_mcp.config import Settings

from .habit_forms import APP_FORMS
from .test_v1100_base import start


def item(key, val, rev=1):
    return {"_id": key, "_rev": f"{rev}-a", "db": "ProfileItems", "val": val}


def strat(name, val):
    return item(f"strategies.{name}", val)


# ---------------------------------------------------------------- Features


async def test_get_features_reads_states_and_settings(settings, real_profile_reads):
    s = start(settings, strat("habits", True), strat("priorities", False), strat("rollover", True),
              item("strategySettings.rollover.rolloverTimedTasks", True), item("rtSettings.missedMode", "carry"),
              item("strategySettings.dayPlanning.autoUnschedule", False))
    out = await features.get_features.fn()
    assert out["features"]["habits"] == {"title": "Habits", "state": "on"}
    assert out["features"]["priorities"]["state"] == "off"
    assert out["features"]["goals"]["state"] == "not_set"
    assert out["settings"]["rollover"] == {"state": "on", "tasks_with_a_time": "on", "tasks_synced_with_a_calendar": "not_set"}
    assert out["settings"]["missed_recurring_tasks"] == {"value": "carry", "app_name": "Keep just one"}
    assert out["settings"]["auto_unschedule"] == {"state": "off"}
    assert out["profile_reads"] == s.n("/doc") <= 20
    again = await features.get_features.fn()
    assert again["profile_reads"] == 0 and again["features"] == out["features"]
    assert {m for m, *_ in s.log} == {"GET"}  # never writes


async def test_get_features_unknown_name_and_unset(settings, real_profile_reads):
    s = start(settings)
    assert "Unknown" in (await features.get_features.fn(["taskSizes"]))["error"] and not s.log
    out = await features.get_features.fn(["taskSize"])
    assert out["features"]["taskSize"] == {"title": "Size (T-Shirt Sizes)", "state": "not_set"}
    assert "settings" not in out


async def test_get_features_stops_in_time(settings, real_profile_reads, monkeypatch):
    start(settings)
    monkeypatch.setattr(retry, "RETRY_START_LIMIT_S", 1.0)
    out = await features.get_features.fn(["habits", "goals"])
    assert out["not_read"] == ["strategies.habits", "strategies.goals"] and "Run the tool again" in out["warning"]


async def test_write_warns_when_the_feature_is_off(settings, real_profile_reads, real_refs):
    s = start(settings, strat("priorities", False), strat("notes", True), {"_id": "new", "db": "Tasks"})
    out = await server.create_task.fn("One", priority=3, note="text", size="M")
    assert out["created"]["_id"] and len(out["warnings"]) == 2
    assert "Importance Levels is off" in out["warnings"][0] and "Size (T-Shirt Sizes) has no saved setting" in out["warnings"][1]
    reads = s.n("/doc")
    await server.create_task.fn("Two", priority=3, note="text")
    assert s.n("/doc") == reads  # cached


async def test_clearing_a_field_does_not_warn(settings, real_profile_reads):
    s = start(settings, strat("priorities", False), {"_id": "t", "db": "Tasks", "title": "x"})
    out = await server.set_priority.fn("t", priority=0)
    assert "warnings" not in out and s.n("/doc") == 0


async def test_at_most_four_new_reads_per_write(settings, real_profile_reads, real_refs):
    s = start(settings)
    out = await server.create_task.fn("x", priority=1, frog=1, note="n", time_estimate_minutes=5, review_date="2027-02-01",
                                   planned_month="2027-02", reward_points=1, is_reward=True)
    assert s.n("/doc") == features.MAX_READS_PER_WRITE
    assert any("Not checked" in w for w in out["warnings"])


async def test_feature_check_cannot_fail_a_finished_write(settings, real_profile_reads, monkeypatch):
    start(settings)

    async def boom(names):
        raise RuntimeError("x")
    monkeypatch.setattr(features, "warnings_for", boom)
    out = await server.create_task.fn("x", priority=1)
    assert out["created"] and "error" not in out and "Not checked" in out["warnings"][0]


# ---------------------------------------------------------------- Labels

LABELS = [{"_id": "a1", "color": "#111111", "title": "Home", "groupId": "g", "unknown": [1]}]


def labels(val=None, rev=4):
    return item(shared_lists.LABELS_KEY, LABELS if val is None else val, rev)


async def test_create_label_adds_and_keeps_the_others(settings):
    s = start(settings, labels())
    out = await shared_lists.create_label.fn(" Work ")
    val = s.docs[shared_lists.LABELS_KEY]["val"]
    assert val[0] == LABELS[0] and set(val[1]) == {"_id", "color", "title"} and val[1]["title"] == "Work"
    assert len(val[1]["_id"]) == 17 and out["created"] and out["label_count"] == 2 and "warnings" not in out
    assert [x[1] for x in s.log] == ["/doc", "/doc/update", "/doc"]


async def test_create_label_duplicate_writes_nothing(settings):
    s = start(settings, labels())
    out = await shared_lists.create_label.fn("HOME")
    assert out["created"] is False and out["label"]["_id"] == "a1" and s.n("/doc/update") == 0


async def test_the_shared_lists_are_never_created(settings):
    s = start(settings, project("p1"))
    assert "first label in the Marvin app" in (await shared_lists.create_label.fn("A"))["error"]
    assert "first project in the Marvin app" in (await shared_lists.set_mip.fn("p1", True))["error"]
    assert (await shared_lists.set_mip.fn("p1", False))["changed"] is False
    assert not [x for x in s.log if x[0] == "POST"]


async def test_create_label_rejects_color_and_empty_name(settings):
    s = start(settings, labels())
    assert "rrggbb" in (await shared_lists.create_label.fn("A", color="red"))["error"]
    assert "error" in await shared_lists.create_label.fn("  ")
    assert not s.log


async def test_concurrent_change_is_detected(settings):
    def other_write(srv, _body):
        doc = srv.docs[shared_lists.LABELS_KEY]
        doc["_rev"], doc["val"] = "5-app", [*LABELS, {"_id": "app", "title": "New in the app"}]
    start(settings, labels(), doc__update=[other_write])
    out = await shared_lists.create_label.fn("B")
    assert "at the same time" in out["warnings"][0] and out["before_write"] == LABELS


async def test_read_error_before_the_write_writes_nothing(settings):
    s = start(settings, labels(), doc=[400])
    assert "error" in await shared_lists.create_label.fn("B") and s.n("/doc/update") == 0
    s = start(settings, labels(val={"a": 1}))
    assert "unknown form" in (await shared_lists.create_label.fn("B"))["error"] and s.n("/doc/update") == 0


async def test_failed_read_back_is_told(settings):
    start(settings, labels(), doc=[None, 400])
    out = await shared_lists.create_label.fn("B")
    assert out["created"] and "could not be read back" in out["warnings"][0]


# ------------------------------------------------ Most Important Projects


def project(pid, **more):
    return {"_id": pid, "db": "Categories", "type": "project", "title": pid.upper(), **more}


async def test_set_mip_mark_and_unmark(settings):
    s = start(settings, project("p1"), item("MIP", ["old"]))
    out = await shared_lists.set_mip.fn("p1", True)
    assert s.docs["MIP"]["val"] == ["old", "p1"] and out["mip_count"] == 2 and out["title"] == "P1"
    assert (await shared_lists.set_mip.fn("p1", True))["changed"] is False
    out = await shared_lists.set_mip.fn("old", False)  # deleted project: the document is not read
    assert s.docs["MIP"]["val"] == ["p1"] and out["changed"]


async def test_set_mip_only_open_projects(settings):
    s = start(settings, project("done1", done=True), {**project("cat"), "type": "category"}, item("MIP", []))
    for pid, text in (("done1", "is done"), ("cat", "Only projects"), ("missing", "does not exist")):
        assert text in (await shared_lists.set_mip.fn(pid, True))["error"]
    assert s.n("/doc/update") == 0


async def test_get_categories_shows_mip(settings):
    s = start(settings, item("MIP", ["p1", "done1", "gone"]), project("done1", done=True),
              routes={"/categories": [project("p1")]})
    out = await server.get_categories.fn(include_mip=True)
    assert [(r["_id"], r["state"]) for r in out["most_important_projects"]["projects"]] == [
        ("p1", "open"), ("done1", "done"), ("gone", "deleted")]
    n = len(s.log)
    assert "most_important_projects" not in await server.get_categories.fn() and len(s.log) == n + 1


# ---------------------------------------------------------------- Helper note

DAY = "2027-01-02"  # a Saturday


@pytest.fixture
def today(monkeypatch):
    async def fixed():
        return "2027-01-01"
    for mod in (tools_helper_note, tools_habits, tools_goals):
        monkeypatch.setattr(mod, "user_today", fixed)


def note(day=DAY, text="Old"):
    return item("aiDayNote.sat", {"date": day, "text": text, "from": "X", "steps": [], "stuck": [], "writtenAt": 1})


async def test_set_helper_note_writes_the_same_fields_as_marvins_mcp(settings, today):
    s = start(settings, {"_id": "t", "db": "Tasks", "title": "Call"})
    out = await tools_helper_note.set_helper_note.fn(
        date=DAY, text="A calm day.", steps=[tools_helper_note.Step(task_id="t", hint="Pick up the phone")],
        stuck=[tools_helper_note.Stuck(reason="Tired", tip="Drink water")])
    val = s.docs["aiDayNote.sat"]["val"]
    assert set(val) == {"date", "text", "from", "steps", "stuck", "writtenAt"}
    assert val["steps"] == [{"title": "Call", "taskId": "t", "hint": "Pick up the phone"}]
    assert val["stuck"] == [{"reason": "Tired", "tip": "Drink water"}]
    assert out["written"] and "previous_note" not in out
    assert (await tools_helper_note.get_helper_note.fn(DAY))["note"] == val


async def test_existing_helper_note_does_not_vanish_silently(settings, today):
    s = start(settings, note())
    out = await tools_helper_note.set_helper_note.fn(date=DAY, text="New")
    assert out["needs_replace"] and out["current_note"]["text"] == "Old" and s.n("/doc/update") == 0
    out = await tools_helper_note.set_helper_note.fn(date=DAY, text="New", replace=True)
    assert out["previous_note"]["text"] == "Old" and out["helper_note"]["text"] == "New"
    out = await tools_helper_note.set_helper_note.fn(date=DAY, clear=True)
    assert out["previous_note"]["text"] == "New" and s.docs["aiDayNote.sat"]["val"] is None


async def test_last_weeks_note_counts_as_none(settings, today):
    start(settings, note(day="2026-12-26"))
    assert (await tools_helper_note.get_helper_note.fn(DAY))["note"] is None
    assert (await tools_helper_note.set_helper_note.fn(date=DAY, text="New"))["written"]


async def test_set_helper_note_rejects_before_the_write(settings, today):
    s = start(settings)
    f = tools_helper_note.set_helper_note.fn
    for args in ({"text": "x", "date": "2027-01-08"}, {"text": "x", "date": "2026-12-31"}, {"text": "x" * 701}, {},
                 {"text": "x", "clear": True}, {"text": "x", "steps": [tools_helper_note.Step()]},
                 {"text": "x", "steps": [tools_helper_note.Step(task_id="missing")]}):
        assert "error" in await f(**args), args
    assert not [x for x in s.log if x[0] == "POST"]


# ---------------------------------------------------------------- Habits


@pytest.mark.parametrize("mode", ["track", "build", "quit"])
async def test_create_habit_has_the_same_form_as_marvins(settings, today, mode):
    s = start(settings)
    out = await tools_habits.create_habit.fn("New habit", mode=mode)
    doc = s.docs[out["habit_id"]]
    want = APP_FORMS[mode]
    assert set(doc) == set(want)
    own = {"_id", "createdAt", "updatedAt", "title", "startDate"}
    assert {k: v for k, v in doc.items() if k not in own} == {k: v for k, v in want.items() if k not in own}
    assert doc["startDate"] == "2027-01-01" and s.n("/doc/create") == 1


async def test_create_habit_variants(settings, today):
    s = start(settings)
    f = tools_habits.create_habit.fn
    doc = s.docs[(await f("a", weekdays=["sunday", "monday"]))["habit_id"]]
    assert doc["askOn"] == [1, 7]
    doc = s.docs[(await f("b", period="week", target=3, time_estimate_minutes=10))["habit_id"]]
    assert (doc["period"], doc["target"], doc["timeEstimate"], doc["recordType"]) == ("week", 3, 600_000, "boolean")
    doc = s.docs[(await f("c", units="glasses", target=6))["habit_id"]]
    assert (doc["units"], doc["recordType"]) == ("glasses", "number")
    assert s.docs[(await f("d", every_n_days=2))["habit_id"]]["intervalDays"] == 2
    n = len(s.log)
    for args in ({"mode": "build", "period": "week"}, {"mode": "quit", "target": 2}, {"every_n_days": 2, "target": 2},
                 {"weekdays": ["monday"], "period": "week"}):
        assert "error" in await f("x", **args), args
    assert len(s.log) == n


def habit(**more):
    return {"_id": "h", "_rev": "1-a", "db": "Habits", "title": "V", "target": 1, **more}


async def test_pause_and_resume_as_the_app(settings, today):
    old = {"from": "2026-12-01", "until": "2026-12-05"}
    s = start(settings, habit(habitPauses=[old]))
    f = tools_habits.pause_habit.fn
    assert (await f("h", "pause", until="2027-01-07", reason="Trip"))["paused"]
    assert s.docs["h"]["habitPauses"] == [old, {"from": "2027-01-01", "until": "2027-01-07", "reason": "Trip"}]
    assert (await f("h", "pause"))["changed"] is False
    out = await f("h", "resume")
    assert s.docs["h"]["habitPauses"] == [old, {"from": "2027-01-01", "until": "2027-01-01", "reason": "Trip"}]
    assert out["paused"] is False and "warnings" not in out
    assert (await f("h", "resume"))["changed"] is False
    await f("h", "pause")
    assert s.docs["h"]["habitPauses"][-1] == {"from": "2027-01-01", "until": None}


async def test_pause_rejects(settings, today):
    s = start(settings, habit(), {"_id": "t", "db": "Tasks"})
    f = tools_habits.pause_habit.fn
    for args in (("h", "pause", "2027-01-01"), ("h", "pause", "2027-02-31"), ("h", "resume", "2027-01-05"), ("t", "pause")):
        assert "error" in await f(*args), args
    assert s.n("/doc/update") == 0


async def test_list_habits_and_get_habit_show_mode_and_pause(settings, today):
    hs = [habit(habitMode="build", habitPauses=[{"from": "2026-12-31", "until": None, "reason": "Ill"}]),
          habit(habitMode="reduce", isPositive=False, target=0, habitPauses=[{"from": "2026-12-01", "until": "2027-01-01"}]),
          habit()]
    start(settings, hs[0], routes={"/habits": hs, "/habit": {"habitId": "h", "history": []}})
    out = (await server.list_habits.fn())["habits"]
    assert [(h["mode"].split()[0], h["paused"]) for h in out] == [("Building", True), ("Quitting", False), ("Tracking", False)]
    assert out[0]["pause_reason"] == "Ill" and out[0]["paused_until"].startswith("until")
    one = await server.get_habit.fn("h")
    assert one["title"] == "V" and one["mode"].startswith("Building") and one["paused"]
    assert set(await server.get_habit.fn("h", raw=True)) == {"habit"}


# ---------------------------------------------------------------- Goals

GOAL_KEYS = {"_id", "db", "createdAt", "updatedAt", "fieldUpdates", "title", "parentId", "labelIds", "isStarred",
             "hideInDayView", "sections", "status", "hasEnd", "kind", "dueDate"}


async def test_create_goal_and_dream(settings, today):
    s = start(settings)
    f = tools_goals.save_goal.fn
    a = s.docs[(await f(title="Goal", deadline="2027-06-01", why=["Reason", " "], start_as="active"))["goal_id"]]
    assert set(a) == GOAL_KEYS | {"taskProgress", "motivations", "startedAt"}
    assert (a["status"], a["kind"], a["dueDate"], a["motivations"]) == ("active", "finish", "2027-06-01", ["Reason"])
    out = await f(title="Dream", start_as="dream", has_finish_line=False)
    b = s.docs[out["goal_id"]]
    assert set(b) == GOAL_KEYS and (b["status"], b["kind"], b["dueDate"]) == ("backburner", "ongoing", None)
    assert out["is_dream"] and out["status_text"] == "dream" and len(b["_id"]) == 20
    assert s.docs[(await f(title="Plain"))["goal_id"]]["dueDate"] == ""


async def test_save_goal_rejects_before_the_write(settings, today):
    s = start(settings, {"_id": "g", "db": "Goals", "title": "G", "status": "paused", "hasEnd": False})
    f = tools_goals.save_goal.fn
    for args in ({"title": "x", "deadline": "2027-02-31"}, {"title": "x", "deadline": "2027-03-01", "has_finish_line": False},
                 {}, {"title": "x", "action": "pause"}, {"goal_id": "g"}, {"goal_id": "g", "start_as": "dream"},
                 {"goal_id": "g", "action": "pause"}, {"goal_id": "g", "deadline": "2027-03-01"}, {"goal_id": "missing", "title": "x"}):
        assert "error" in await f(**args), args
    assert not [x for x in s.log if x[0] == "POST"]
    assert "passed" in (await f(title="x", deadline="2026-12-31"))["warnings"][0]


async def test_goal_transitions(settings, today):
    s = start(settings, {"_id": "g", "db": "Goals", "title": "G", "status": "active", "hasEnd": True, "dueDate": ""})
    f, g = tools_goals.save_goal.fn, s.docs["g"]
    out = await f("g", action="pause")
    assert (g["status"], g["pausedFrom"]) == ("paused", "active") and out["previous"]["status"] == "active"
    g["pausedAt"] -= 5000
    await f("g", action="resume")
    assert g["status"] == "active" and g["pausedAt"] is None and g["pausedFrom"] is None and g["pausedTotal"] >= 5000
    await f("g", action="reached")
    assert g["status"] == "done" and g["doneAt"]
    await f("g", action="not_reached")
    assert g["status"] == "active" and g["doneAt"] is None
    assert (await f("g", action="dream"))["is_dream"] and g["committed"] is False
    await f("g", action="not_dream")
    await f("g", action="start")
    assert g["status"] == "active" and g["startedAt"]
    await f("g", has_finish_line=False)
    assert (g["hasEnd"], g["kind"], g["dueDate"]) == (False, "ongoing", None)
    n = s.n("/doc/update")
    assert (await f("g", title="G"))["changed"] == [] and s.n("/doc/update") == n


async def test_link_to_goal(settings):
    s = start(settings, {"_id": "g", "db": "Goals", "title": "G", "sections": [{"_id": "s9"}]},
              {"_id": "t", "db": "Tasks", "title": "T"}, project("p", g_in_g=True))
    out = await tools_goals.link_to_goal.fn("g", ["t", "p", "x"])
    assert s.docs["t"]["g_in_g"] is True and s.docs["t"]["g_sec_g"] == "s9"
    assert [(r["ok"], r.get("changed")) for r in out["results"]] == [(True, True), (True, False), (False, None)]
    assert "1 of 3" in out["warnings"][0]
    await tools_goals.link_to_goal.fn("g", ["t"], linked=False)
    assert s.docs["t"]["g_in_g"] is False and s.docs["t"]["g_sec_g"] == "s9"


async def test_get_goals_shows_dreams_in_plain_words(settings):
    start(settings, routes={"/goals": [{"_id": "a", "db": "Goals", "status": "backburner"}, {"_id": "b", "status": "pending"}]})
    a, b = (await server.get_goals.fn())["goals"]
    assert a["is_dream"] and a["status_text"] == "dream" and b["is_dream"] is False and b["status_text"] == "not started"


# ---------------------------------------------------------------- Fixes


async def test_long_page_text_requires_confirm(settings):
    long = "x" * (nbt.PREVIOUS_TEXT_MAX + 1)
    s = start(settings, {"_id": "pg", "db": "Pages", "notebookId": "nb", "title": "S", "note": long},
              routes={"/notebook": {"notebook": {"_id": "nb"}, "pages": []}})
    out = await nbt.update_notebook_page.fn("pg", text="new")
    assert out["needs_confirm"] and out["page"]["chars"] == len(long) and s.n("/doc/update") == 0
    assert "updated" in await nbt.update_notebook_page.fn("pg", append="more")
    s.docs["pg"]["note"] = long
    assert "updated" in await nbt.update_notebook_page.fn("pg", text="new", confirm=True)


async def test_new_title_keeps_the_clock_time(settings):
    s = start(settings, {"_id": "t", "db": "Tasks", "title": "14:00 Call", "taskTime": "14:00", "day": "2027-01-05"},
              {"_id": "u", "db": "Tasks", "title": "No time"})
    out = await server.update_task.fn("t", title="Call Ann")
    assert s.docs["t"]["title"] == "14:00 Call Ann" == out["updated"]["title"] and s.n("/doc/update") == 2
    await server.update_task.fn("t", title="14:00 Call Ben")
    assert s.docs["t"]["title"] == "14:00 Call Ben" and s.n("/doc/update") == 3
    await server.update_task.fn("t", title="Call Eve", day="2027-01-06")
    assert s.docs["t"]["title"] == "14:00 Call Eve"
    await server.update_task.fn("t", title="Call Eve", time="")
    assert s.docs["t"]["title"] == "Call Eve"
    n = s.n("/doc/update")
    await server.update_task.fn("u", title="New")
    assert s.docs["u"]["title"] == "New" and s.n("/doc/update") == n + 1


# ---------------------------------------------------------------- Several tasks

Row = tools_batch.TaskRow


def task_server(settings, *docs, **faults):
    """/addTask with an own _id: an id that exists is not touched (read 2027-01-01)."""
    def add(_params, body):
        if body["_id"] in s.docs:
            return {**s.docs[body["_id"]], "alreadyExisted": True}
        s.docs[body["_id"]] = {"db": "Tasks", **body}
        return dict(s.docs[body["_id"]])
    s = start(settings, *docs, routes={"/addTask": add, "/categories": [project("p")], "/labels": [{"_id": "l"}]}, **faults)
    return s


async def test_create_tasks_creates_and_can_be_repeated(settings, real_refs):
    s = task_server(settings)
    rows = [Row(title="One", parent_id="p", label_ids=["l"]), Row(title="Two", due_date="2027-02-01"), Row(title="Two", due_date="2027-02-01")]
    out = await tools_batch.create_tasks.fn(rows)
    assert out["count"] == {"created": 3} and len({r["task_id"] for r in out["tasks"]}) == 3
    s.docs[out["tasks"][0]["task_id"]]["done"] = True
    again = await tools_batch.create_tasks.fn(rows)
    assert again["count"] == {"existed": 3} and again["tasks"][0]["now"]["done"] is True
    assert len([d for d in s.docs.values() if d.get("db") == "Tasks"]) == 3
    assert (await tools_batch.create_tasks.fn(rows, batch="again"))["count"] == {"created": 3}


async def test_create_tasks_wrong_row_writes_nothing(settings, real_refs):
    s = task_server(settings)
    out = await tools_batch.create_tasks.fn([
        Row(title="Good"), Row(title=" "), Row(title="x", due_date="2027-02-31"), Row(title="x", parent_id="missing"),
        Row(title="x", label_ids=["no"]), Row(title="x", time_estimate_minutes=0)])
    assert [e["row"] for e in out["errors"]] == [2, 3, 4, 5, 6] and "5 of 6" in out["error"] and s.n("/addTask") == 0


async def test_create_tasks_interrupted_midway(settings):
    s = task_server(settings, addTask=[None, 400])
    rows = [Row(title=t) for t in "abc"]
    out = await tools_batch.create_tasks.fn(rows)
    assert [r["status"] for r in out["tasks"]] == ["created", "failed", "not_tried"] and "again" in out["warnings"][0]
    again = await tools_batch.create_tasks.fn(rows)
    assert [r["status"] for r in again["tasks"]] == ["existed", "created", "created"] and len(s.docs) == 3


async def test_create_tasks_500_after_the_write_gives_no_duplicate(settings):
    def written_then_500(srv, body):
        srv.docs[body["_id"]] = {"db": "Tasks", **body}
        return 500
    s = task_server(settings, addTask=[written_then_500])
    out = await tools_batch.create_tasks.fn([Row(title="a")])
    assert out["tasks"][0]["status"] == "existed" and len(s.docs) == 1


async def test_create_tasks_stops_in_time(settings, monkeypatch):
    s = task_server(settings)
    monkeypatch.setattr(retry, "RETRY_START_LIMIT_S", -1.0)
    out = await tools_batch.create_tasks.fn([Row(title="a"), Row(title="b")])
    assert out["count"] == {"not_tried": 2} and s.n("/addTask") == 0


async def test_get_categories_mip_does_not_wait_out_a_429(settings):
    s = start(settings, item("MIP", ["x", "y"]), routes={"/categories": []}, doc=[None, 429])
    rows = (await server.get_categories.fn(include_mip=True))["most_important_projects"]["projects"]
    assert [r["state"] for r in rows] == ["not_checked", "not_checked"] and s.n("/doc") == 2


async def test_link_to_goal_stops_in_time(settings, monkeypatch):
    s = start(settings, {"_id": "g", "db": "Goals", "title": "G", "sections": [{"_id": "d"}]}, {"_id": "t", "db": "Tasks"})
    monkeypatch.setattr(retry, "RETRY_START_LIMIT_S", -1.0)
    out = await tools_goals.link_to_goal.fn("g", ["t"])
    assert "Not tried" in out["results"][0]["error"] and s.n("/doc/update") == 0


# ---------------------------------------------------------------- Concurrent calls in this server


async def test_parallel_writes_to_one_list_lose_nothing(settings, today):
    s = start(settings, labels(), item("MIP", []), project("p1"), project("p2"), habit())
    await asyncio.gather(*(shared_lists.create_label.fn(t) for t in ("A", "B", "a")))
    assert sorted(x["title"] for x in s.docs[shared_lists.LABELS_KEY]["val"]) == ["A", "B", "Home"]
    await asyncio.gather(shared_lists.set_mip.fn("p1", True), shared_lists.set_mip.fn("p2", True))
    assert sorted(s.docs["MIP"]["val"]) == ["p1", "p2"]
    await asyncio.gather(*(tools_habits.pause_habit.fn("h", "pause") for _ in range(2)))
    assert len(s.docs["h"]["habitPauses"]) == 1
    out = await asyncio.gather(*(tools_helper_note.set_helper_note.fn(date=DAY, text=t) for t in "xy"))
    assert sorted(bool(o.get("written")) for o in out) == [False, True]


# ---------------------------------------------------------------- Without the Full Access Token

NEEDS_FULL = {
    "create_label": lambda: shared_lists.create_label.fn("A"),
    "set_mip": lambda: shared_lists.set_mip.fn("p", True),
    "unset_mip": lambda: shared_lists.set_mip.fn("p", False),
    "get_helper_note": lambda: tools_helper_note.get_helper_note.fn(),
    "set_helper_note": lambda: tools_helper_note.set_helper_note.fn(text="x"),
    "create_habit": lambda: tools_habits.create_habit.fn("x"),
    "pause_habit": lambda: tools_habits.pause_habit.fn("h", "pause"),
    "save_goal": lambda: tools_goals.save_goal.fn(title="x"),
    "update_goal": lambda: tools_goals.save_goal.fn("g", title="x"),
    "link_to_goal": lambda: tools_goals.link_to_goal.fn("g", ["t"]),
    "get_features": lambda: features.get_features.fn(),
}


@pytest.fixture
def no_full_token(tmp_path):
    return Settings(api_token="testapitoken", full_access_token=None, mcp_auth_token="x", state_dir=tmp_path)


@pytest.mark.parametrize("name", NEEDS_FULL)
async def test_missing_full_access_token_is_named(no_full_token, real_profile_reads, real_refs, name):
    s = start(no_full_token)
    out = await NEEDS_FULL[name]()
    assert "Full Access Token" in out["error"] and "not configured" in out["error"], out
    assert not s.log


async def test_create_tasks_works_without_the_full_access_token(no_full_token, real_refs, real_profile_reads):
    s = task_server(no_full_token)
    out = await tools_batch.create_tasks.fn([Row(title="a", parent_id="p"), Row(title="b", parent_id="other")])
    assert out["count"] == {"created": 2} and s.n("/doc") == 0
    assert "notes" not in out["tasks"][0] and "done project" in out["tasks"][1]["notes"][0]


async def test_feature_warnings_are_silent_without_the_full_access_token(no_full_token, real_profile_reads, real_refs):
    s = start(no_full_token)
    out = await server.create_task.fn("x", review_date="2027-02-01", priority=1)
    assert out["created"] and "warnings" not in out and s.n("/doc") == 0


# ---------------------------------------------------------------- Time zones


@pytest.mark.parametrize("zone", ["Pacific/Auckland", "America/Los_Angeles", "UTC"])
async def test_dates_follow_the_configured_timezone(settings, monkeypatch, zone):
    """30 minutes past midnight in the zone: another day somewhere else on earth."""
    from zoneinfo import ZoneInfo

    from marvin_mcp import client as clientmod
    from marvin_mcp import profile

    tz = ZoneInfo(zone)
    now = datetime(2027, 3, 10, 0, 30, tzinfo=tz)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    for mod in (clientmod, profile):
        monkeypatch.setattr(mod, "TIMEZONE", tz)
        monkeypatch.setattr(mod, "datetime", Clock)
    used = []
    real = tools_batch.row_id
    monkeypatch.setattr(tools_batch, "row_id", lambda data, batch, day, nth: used.append(day) or real(data, batch, day, nth))
    s = task_server(settings, habit())
    await tools_batch.create_tasks.fn([Row(title="a", day="today")])
    assert used == ["2027-03-10"] and [d["day"] for d in s.docs.values() if d.get("db") == "Tasks"] == ["2027-03-10"]
    await tools_habits.pause_habit.fn("h", "pause")
    assert s.docs["h"]["habitPauses"][0]["from"] == "2027-03-10"
    await tools_helper_note.set_helper_note.fn(text="x")
    assert s.docs["aiDayNote.wed"]["val"]["date"] == "2027-03-10"


def test_helper_note_key_follows_from_the_date_alone():
    monday = date(2027, 3, 8)
    assert [tools_helper_note.key_for((monday + timedelta(days=i)).isoformat()) for i in range(7)] == [
        f"aiDayNote.{d}" for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")]
