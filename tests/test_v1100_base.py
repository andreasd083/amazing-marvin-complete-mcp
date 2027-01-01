"""Tests for 1.10.0, the base: retries, references, compact responses,
calendar sync, the account's mode for missed recurring tasks, the rollover
text, warnings and small fixes."""

import json

import httpx
import pytest

from marvin_mcp import chain as chainmod
from marvin_mcp import compact
from marvin_mcp import ratelimit, retry, server
from marvin_mcp import tools_notebooks as nbt
from marvin_mcp import tools_recurring as rct
from marvin_mcp.client import MarvinClient, MarvinError
from marvin_mcp.ratelimit import RateLimiter

from .conftest import RecordingTransport


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(ratelimit, "COOLDOWN_S", 0.0)
    monkeypatch.setattr(chainmod, "DELETE_SYNC_PAUSE_S", 0.0)


class Server:
    """A pretend Marvin: documents in memory, and a queue of faults per endpoint."""

    def __init__(self, docs=(), routes=None):
        self.docs = {d["_id"]: d for d in docs}
        self.routes = routes or {}
        self.faults: dict[str, list] = {}
        self.log: list[tuple[str, str, dict, dict]] = []

    def __call__(self, request):
        path = request.url.path.removeprefix("/api")
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}
        self.log.append((request.method, path, params, body))
        queue = self.faults.get(path) or []
        if queue:
            fault = queue.pop(0)
            if callable(fault):
                fault = fault(self, body)
            if fault is not None:
                return fault if isinstance(fault, httpx.Response) else httpx.Response(fault, text="boom")
        if path in self.routes:
            out = self.routes[path]
            return httpx.Response(200, json=out(params, body) if callable(out) else out)
        if path == "/doc":
            return httpx.Response(200, json=self.docs.get(params["id"]) or {"error": "not_found", "reason": "missing"})
        if path == "/doc/create":
            self.docs[body.get("_id", "srv")] = body
            return httpx.Response(200, json=body)
        if path == "/doc/update":
            doc = self.docs.get(body["itemId"])
            if doc is None:
                return httpx.Response(404, text="Item not found\n")
            doc.update({s["key"]: s["val"] for s in body["setters"] if "." not in s["key"]})
            if "_rev" in doc:
                doc["_rev"] = f"{int(doc['_rev'].split('-')[0]) + 1}-x"
            return httpx.Response(200, json=doc)
        if path == "/doc/delete":
            return httpx.Response(200 if self.docs.pop(body["itemId"], None) else 404, json={"ok": True})
        if path == "/markDone":
            doc = self.docs[body["itemId"]]
            doc.update({"done": True, "doneAt": 1})
            return httpx.Response(200, json=doc)
        if path in ("/addTask", "/addProject", "/addEvent"):
            return httpx.Response(200, json={"_id": "new", **body})
        return httpx.Response(200, json=[] if request.method == "GET" else "OK")

    def n(self, path):
        return sum(1 for x in self.log if x[1] == path)


def start(settings, *docs, routes=None, **faults):
    s = Server(docs, routes)
    s.faults = {"/" + k.replace("__", "/"): list(v) for k, v in faults.items()}
    server.init(settings, transport=RecordingTransport(handler=s))
    return s


# ------------------------------------------------------------ retries


@pytest.mark.parametrize("status", [500, 503])
async def test_read_is_retried_twice(settings, status):
    s = start(settings, children=[status, status])
    out = await server.get_children.fn(parent_id="unassigned")
    assert out["count"] == 0 and s.n("/children") == 3
    s = start(settings, children=[status] * 5)
    out = await server.get_children.fn(parent_id="unassigned")
    assert out["error"].startswith(f"Marvin responded {status} on /children") and s.n("/children") == 3
    assert "write_outcome" not in out


async def test_read_429_waits_once_per_call(settings):
    s = start(settings, children=[429])
    assert (await server.get_children.fn(parent_id="unassigned"))["count"] == 0
    s = start(settings, children=[429, 429, 429])
    with retry.call_scope():
        out = await server.get_children.fn(parent_id="unassigned")
    assert "429" in out["error"] and s.n("/children") == 2


async def test_429_pause_is_still_sixty_seconds(settings, monkeypatch):
    monkeypatch.undo()
    assert ratelimit.COOLDOWN_S == 60.0
    assert ratelimit.CALL_INTERVAL_S >= 3.0
    assert retry.RETRY_START_LIMIT_S + retry.HTTP_TIMEOUT_S < 120
    assert ratelimit.COOLDOWN_S < retry.RETRY_START_LIMIT_S


async def test_no_retry_starts_after_the_limit(settings):
    s = start(settings, children=[500] * 3)
    with retry.call_scope():
        retry.current_scope().started -= retry.RETRY_START_LIMIT_S + 1
        out = await server.get_children.fn(parent_id="unassigned")
    assert "500" in out["error"] and s.n("/children") == 1


async def test_middleware_gives_each_tool_call_a_scope(settings, monkeypatch):
    from fastmcp import Client

    seen = []
    real = MarvinClient._request_once

    async def spy(self, *a, **kw):
        seen.append(retry._scope.get())
        return await real(self, *a, **kw)

    monkeypatch.setattr(MarvinClient, "_request_once", spy)
    start(settings)
    async with Client(server.mcp) as c:
        await c.call_tool("get_labels", {})
        await c.call_tool("get_labels", {})
    assert all(seen) and seen[0] is not seen[-1]


@pytest.mark.parametrize("status", [500, 503])
async def test_unsafe_write_is_not_repeated_and_says_unknown(settings, status):
    s = start(settings, addTask=[status])
    out = await server.create_task.fn(title="x")
    assert s.n("/addTask") == 1
    assert out["write_outcome"] == "unknown"
    assert out["error"].startswith(f"Marvin responded {status} on /addTask") and "unknown whether anything was written" in out["error"]


async def test_unsafe_write_network_error(settings):
    def drop(_s, _b):
        raise httpx.ReadTimeout("x")

    start(settings, addTask=[drop])
    assert (await server.create_task.fn(title="x"))["write_outcome"] == "unknown"

    def refuse(_s, _b):
        raise httpx.ConnectError("x")

    start(settings, addTask=[refuse])
    assert "write_outcome" not in await server.create_task.fn(title="x")  # nothing was sent


async def test_create_task_429_is_returned_at_once(settings):
    s = start(settings, addTask=[429])
    out = await server.create_task.fn(title="x")
    assert "429" in out["error"] and s.n("/addTask") == 1 and "write_outcome" not in out


async def test_doc_update_is_retried(settings):
    s = start(settings, {"_id": "t", "db": "Tasks", "title": "a"}, doc__update=[503, 500])
    out = await server.set_priority.fn(item_id="t", priority=3)
    assert out["updated"]["isStarred"] == 3 and s.n("/doc/update") == 3


async def test_doc_update_404_is_not_retried(settings):
    s = start(settings)
    out = await server.set_priority.fn(item_id="missing", priority=3)
    assert "404" in out["error"] and s.n("/doc/update") == 1


async def test_create_doc_checks_before_repeating(settings):
    # Written in spite of the 500: no new /doc/create.
    def wrote(s, body):
        s.docs[body["_id"]] = body
        return 500

    s = start(settings, doc__create=[wrote])
    c = server.get_client()
    assert (await c.create_doc({"_id": "a", "db": "Tasks", "createdAt": 5}))["_id"] == "a"
    assert s.n("/doc/create") == 1 and s.n("/doc") == 1
    # Not written: a new attempt.
    s = start(settings, doc__create=[500])
    await server.get_client().create_doc({"_id": "a", "db": "Tasks", "createdAt": 5})
    assert s.n("/doc/create") == 2 and "a" in s.docs
    # Without an own id: never a new attempt.
    s = start(settings, doc__create=[500])
    with pytest.raises(MarvinError) as e:
        await server.get_client().create_doc({"db": "Tasks"})
    assert e.value.outcome_unknown and s.n("/doc/create") == 1


async def test_create_doc_unreadable_check_is_unknown(settings):
    start(settings, doc__create=[500], doc=[500] * 9)
    with pytest.raises(MarvinError) as e:
        await server.get_client().create_doc({"_id": "a", "createdAt": 5})
    assert e.value.outcome_unknown and str(e.value).startswith("Marvin responded 500 on /doc/create")


async def test_mark_done_checks_before_repeating(settings):
    def done_anyway(s, body):
        s.docs[body["itemId"]].update({"done": True, "doneAt": 1})
        return 500

    s = start(settings, {"_id": "t", "db": "Tasks", "title": "a"}, markDone=[done_anyway])
    out = await server.mark_done.fn(item_id="t")
    assert out["completed"]["done"] is True and s.n("/markDone") == 1
    s = start(settings, {"_id": "t", "db": "Tasks", "title": "a"}, markDone=[500])
    out = await server.mark_done.fn(item_id="t")
    assert out["completed"]["done"] is True and s.n("/markDone") == 2


async def test_habit_registration_is_never_repeated(settings):
    s = start(settings, {"_id": "t", "db": "Tasks", "title": "a", "habitId": "h", "day": "2026-12-30"},
              {"_id": "h", "db": "Habits", "recordType": "boolean"}, updateHabit=[500])
    out = await server.mark_done.fn(item_id="t")
    assert s.n("/updateHabit") == 1 and out["write_outcome"] == "unknown" and s.n("/markDone") == 0


async def test_create_doc_uses_long_interval(settings):
    seen = []

    class Spy(RateLimiter):
        async def acquire(self, *, is_create):
            seen.append(is_create)

    c = MarvinClient(settings, Spy(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    await c.create_doc({"_id": "a"})
    assert seen == [False]
    await c.aclose()


# ------------------------------------------------------------ parent and labels

CATS = [{"_id": "C", "db": "Categories", "type": "category", "title": "C"}]
LABELS = [{"_id": "L", "title": "l"}]


def ref_routes():
    return {"/categories": CATS, "/labels": LABELS}


WRITERS = {
    "create_task": ("/addTask", lambda **kw: server.create_task.fn(title="x", **kw)),
    "update_task": ("/doc/update", lambda **kw: server.update_task.fn(item_id="t", **kw)),
    "create_category": ("/doc/create", lambda **kw: server.create_category_or_project.fn(title="x", kind="category", **kw)),
    "create_project": ("/addProject", lambda **kw: server.create_category_or_project.fn(title="x", kind="project", **kw)),
    "update_category": ("/doc/update", lambda **kw: server.update_category_or_project.fn(item_id="C", **kw)),
    "create_recurring": ("/doc/create", lambda **kw: rct.create_recurring_task.fn(title="x", repeat="daily", **kw)),
    "update_recurring": ("/doc/update", lambda **kw: rct.update_recurring_task.fn(recurring_task_id="g", **kw)),
}
DOCS = [{"_id": "t", "db": "Tasks", "title": "t"}, dict(CATS[0]),
        {"_id": "g", "db": "RecurringTasks", "type": "daily", "title": "g"}]


@pytest.mark.parametrize("name", WRITERS)
async def test_unknown_parent_or_label_writes_nothing(settings, real_refs, name):
    path, call = WRITERS[name]
    for bad in ({"parent_id": "nope"}, {"label_ids": ["L", "nope"]}):
        s = start(settings, *DOCS, routes=ref_routes())
        out = await call(**bad)
        assert "nothing was written" in out["error"] and "in Marvin" in out["error"], out
        assert not [x for x in s.log if x[0] == "POST"]


@pytest.mark.parametrize("name", WRITERS)
async def test_known_references_are_cached(settings, real_refs, name):
    path, call = WRITERS[name]
    s = start(settings, *DOCS, routes=ref_routes())
    for _ in range(2):
        out = await call(parent_id="C", label_ids=["L"])
        assert "error" not in out, out
    assert s.n("/categories") == 1 and s.n("/labels") == 1 and s.n(path) == 2


@pytest.mark.parametrize("root", ["unassigned", "root"])
async def test_root_parents_cost_nothing(settings, real_refs, root):
    s = start(settings, *DOCS, routes=ref_routes())
    assert "error" not in await server.create_task.fn(title="x", parent_id=root)
    assert [x[1] for x in s.log] == ["/addTask"]


async def test_parent_created_in_the_app_is_read_directly(settings, real_refs):
    s = start(settings, *DOCS, routes=ref_routes())
    await server.create_task.fn(title="x", parent_id="C")
    s.docs["NEW"] = {"_id": "NEW", "db": "Categories", "type": "project"}
    out = await server.create_task.fn(title="x", parent_id="NEW")
    assert "error" not in out and s.n("/categories") == 1 and s.n("/doc") == 1
    await server.create_task.fn(title="x", parent_id="NEW")
    assert s.n("/doc") == 1


async def test_task_as_parent_is_rejected(settings, real_refs):
    start(settings, *DOCS, routes=ref_routes())
    assert "neither a category nor a project" in (await server.create_task.fn(title="x", parent_id="t"))["error"]


async def test_read_errors_do_not_become_missing(settings, real_refs):
    s = start(settings, *DOCS, routes=ref_routes(), categories=[500] * 3, doc=[500] * 3, labels=[500] * 3)
    out = await server.create_task.fn(title="x", parent_id="unknown", label_ids=["unknown"])
    assert out["created"] and len(out["notes"]) == 2 and "read error" in out["notes"][0]
    assert s.n("/addTask") == 1


async def test_reference_429_before_creating_writes_nothing(settings, real_refs):
    s = start(settings, *DOCS, routes=ref_routes(), categories=[429])
    out = await server.create_task.fn(title="x", parent_id="C")
    assert "429" in out["error"] and s.n("/addTask") == 0


async def test_without_full_access_unknown_parent_is_only_a_note(tmp_path, real_refs):
    from marvin_mcp.config import Settings

    s = start(Settings(api_token="testapitoken", full_access_token=None, mcp_auth_token="x", state_dir=tmp_path),
              routes=ref_routes())
    out = await server.create_task.fn(title="x", parent_id="unknown")
    assert out["created"] and "done project" in out["notes"][0] and s.n("/doc") == 0


async def test_own_project_is_known_and_deleted_one_forgotten(settings, real_refs):
    s = start(settings, *DOCS, routes=ref_routes())
    await server.create_task.fn(title="x", parent_id="C")
    await server.create_category_or_project.fn(title="p", kind="project", parent_id="C")
    assert "error" not in await server.create_task.fn(title="x", parent_id="new") and s.n("/doc") == 0
    s.docs["new"] = {"_id": "new", "db": "Categories", "type": "project"}
    await server.delete_task.fn(item_id="new")
    assert "does not exist" in (await server.create_task.fn(title="x", parent_id="new"))["error"]


# ------------------------------------------------------------ compact responses

FULL_TASK = {
    "_id": "t", "_rev": "3-a", "db": "Tasks", "title": "Call", "parentId": "unassigned", "day": "2026-12-30",
    "dueDate": "2027-01-05", "done": False, "doneAt": 0, "labelIds": ["L"], "calId": "K", "calURL": "u",
    "calData": "{...}", "etag": "e", "fieldUpdates": {"title": 1, "subtasks": 7}, "createdAt": 1, "updatedAt": 2,
    "rank": 2, "masterRank": 9, "generatedAt": 3, "isStarred": 3, "isFrogged": False, "backburner": False,
    "orbit": False, "timeEstimate": 1800000, "note": "n", "email": "", "times": [], "firstScheduled": "2026-12-30",
    "recurring": True, "recurringTaskId": "g", "taskTime": "10:00", "reminderTime": 5, "reminderOffset": 0,
    "snooze": 5, "autoSnooze": False, "plannedWeek": "", "attach_1": {"uid": "1"}, "g_in_M": True, "g_rank_M": 1,
    "new_field": "x",
    "subtasks": {"s": {"_id": "s", "title": "One", "done": False, "rank": 1, "reminderTime": None},
                 "r": {"_id": "r", "title": "Two", "done": True, "doneAt": 9, "rank": 2}},
}
COMPACT_TASK = {
    "_id": "t", "db": "Tasks", "title": "Call", "parentId": "unassigned", "day": "2026-12-30",
    "dueDate": "2027-01-05", "done": False, "labelIds": ["L"], "calId": "K", "createdAt": 1, "rank": 2,
    "isStarred": 3, "timeEstimate": 1800000, "note": "n", "recurringTaskId": "g", "taskTime": "10:00",
    "reminderTime": 5, "attach_1": {"uid": "1"}, "g_in_M": True, "new_field": "x",
    "subtasks": {"s": {"title": "One", "done": False, "rank": 1}, "r": {"title": "Two", "done": True, "doneAt": 9, "rank": 2}},
}


def test_compact_task():
    before = json.dumps(FULL_TASK)
    assert compact.doc(FULL_TASK) == COMPACT_TASK
    assert json.dumps(FULL_TASK) == before  # the input is not changed
    assert compact.doc({"_id": "x", "title": "", "done": False, "parentId": None}) == {
        "_id": "x", "title": "", "done": False, "parentId": None}
    assert "firstScheduled" not in compact.doc({"_id": "x", "day": None, "firstScheduled": "unassigned"})
    assert compact.doc({"_id": "x", "day": "2027-01-02", "firstScheduled": "2026-12-01"})["firstScheduled"] == "2026-12-01"


def test_compact_habit_and_goal():
    h = compact.doc({"_id": "h", "title": "v", "isPositive": False, "target": 0, "history": [1, 0], "note": "",
                     "habitPauses": [{"from": "a"}], "habitMode": "reduce", "color": "#1"}, "habit")
    assert h == {"_id": "h", "title": "v", "isPositive": False, "target": 0, "history": [1, 0],
                 "habitPauses": [{"from": "a"}], "habitMode": "reduce"}
    assert compact.doc({"habitId": "h", "history": []}, "habit") == {"habitId": "h", "history": []}
    g = compact.doc({"_id": "g", "title": "m", "status": "backburner", "hasEnd": False, "dueDate": "",
                     "sections": [{"_id": "d", "title": ""}], "trackerProgress_T": True}, "goal")
    assert g == {"_id": "g", "title": "m", "status": "backburner", "hasEnd": False, "trackerProgress_T": True}


READERS = [
    ("/todayItems", "items", lambda **kw: server.get_today_items.fn(date="2026-12-30", **kw)),
    ("/dueItems", "items", lambda **kw: server.get_due_items.fn(by="2027-01-05", **kw)),
    ("/children", "items", lambda **kw: server.get_children.fn(parent_id="unassigned", **kw)),
    ("/categories", "categories", lambda **kw: server.get_categories.fn(**kw)),
    ("/habits", "habits", lambda **kw: server.list_habits.fn(**kw)),
    ("/goals", "goals", lambda **kw: server.get_goals.fn(include_trackers=False, **kw)),
    ("/reminders", "reminders", lambda **kw: server.get_reminders.fn(**kw)),
]


@pytest.mark.parametrize("path,key,call", READERS, ids=lambda x: x if isinstance(x, str) else "")
async def test_raw_gives_the_full_answer(settings, path, key, call):
    start(settings, routes={path: [dict(FULL_TASK)], "/doc": {"_id": "g", "db": "RecurringTasks", "missedMode": "stack"}})
    short = await call()
    assert "_rev" not in short[key][0] or path == "/reminders"
    assert len(json.dumps(short)) < len(json.dumps(await call(raw=True)))
    assert (await call(raw=True))[key] == [FULL_TASK]


async def test_done_items_cache_keeps_whole_posts(settings):
    from datetime import datetime

    from marvin_mcp.config import TIMEZONE

    at = int(datetime(2026, 12, 30, 12, tzinfo=TIMEZONE).timestamp() * 1000)
    post = {**FULL_TASK, "done": True, "doneAt": at}
    s = start(settings, routes={"/doneItems": [post]})
    first = await server.get_done_items.fn(date="2026-12-30", lookback_days=0)
    assert first["items"][0]["doneAt"] == at and "_rev" not in first["items"][0]
    raw = await server.get_done_items.fn(date="2026-12-30", lookback_days=0, raw=True)
    assert raw["cached"] and raw["items"] == [post] and s.n("/doneItems") == 1


async def test_goal_trackers_are_shown_in_compact_goals(settings):
    start(settings, {"_id": "T", "title": "Books", "history": [1000, 4]},
          routes={"/goals": [{"_id": "g", "title": "m", "trackerProgress_T": True, "_rev": "1"}]})
    out = await server.get_goals.fn()
    assert out["goals"][0]["tracker_progress"][0]["latest_value"] == 4 and "_rev" not in out["goals"][0]


# ------------------------------------------------------------ calendar sync


@pytest.mark.parametrize("change,reads", [
    ({"title": "new"}, 0), ({"time_estimate_minutes": 30}, 0), ({"day": "2099-01-02"}, 1), ({"time": "10:00"}, 1),
])
async def test_update_of_synced_task_warns_without_extra_calls(settings, change, reads):
    doc = {"_id": "t", "db": "Tasks", "title": "a", "day": "2099-01-01", "calId": "K"}
    s = start(settings, dict(doc))
    out = await server.update_task.fn(item_id="t", **change)
    assert "calId" in out["warnings"][0] and out["updated"]
    assert s.n("/doc") == reads  # the same reads as without a calendar
    written = {x["key"] for m, p, _, b in s.log if p == "/doc/update" for x in b["setters"]}
    assert not {k for k in written if k.split(".")[-1] in ("calId", "calURL", "calData", "etag")}
    start(settings, {**doc, "calId": None})
    assert "warnings" not in await server.update_task.fn(item_id="t", **change)


async def test_other_changes_on_synced_task_do_not_warn(settings):
    start(settings, {"_id": "t", "db": "Tasks", "title": "a", "calId": "K"})
    assert "warnings" not in await server.update_task.fn(item_id="t", note="n")


async def test_delete_of_synced_task_warns(settings):
    s = start(settings, {"_id": "t", "db": "Tasks", "title": "a", "calId": "K"})
    out = await server.delete_task.fn(item_id="t")
    assert "remains in the external calendar" in out["warnings"][0] and "t" not in s.docs
    gen = {"_id": "g", "db": "RecurringTasks", "parentId": "unassigned", "title": "g"}
    occ = [{"_id": f"o{i}", "db": "Tasks", "recurringTaskId": "g", "day": "2026-12-30", "calId": "K" if i else None} for i in (0, 1)]
    start(settings, gen, *occ, routes={"/children": occ})
    out = await server.delete_task.fn(item_id="g", scope="all")
    assert "o1" in out["warnings"][0] and "o0" not in out["warnings"][0]


# ------------------------------------------------------------ the account's mode for missed recurring tasks


def occurrences(*days):
    return [{"_id": f"{d}_g", "db": "Tasks", "title": "x", "recurringTaskId": "g", "day": d, "done": False} for d in days]


OCC_DAYS = ("2026-12-28", "2026-12-29", "2026-12-30")


@pytest.mark.parametrize("own,account,visible", [
    (None, "carry", ["2026-12-28_g"]),
    (None, "skip", ["2026-12-30_g"]),
    (None, "stack", [f"{d}_g" for d in OCC_DAYS]),
    ("stack", "carry", [f"{d}_g" for d in OCC_DAYS]),  # the recurring task's own mode wins
    ("carry", "skip", ["2026-12-28_g"]),
])
async def test_account_missed_mode(settings, real_profile_reads, own, account, visible):
    s = start(settings, {"_id": "g", "db": "RecurringTasks", "missedMode": own},
              {"_id": "rtSettings.missedMode", "db": "ProfileItems", "val": account},
              routes={"/todayItems": occurrences(*OCC_DAYS)})
    for _ in range(2):
        out = await server.get_today_items.fn(date="2026-12-30")
    assert [i["_id"] for i in out["items"]] == visible
    assert "assumption" not in out and ("account_missed_mode" in out) == (own is None)
    reads = [x for x in s.log if x[2].get("id") == "rtSettings.missedMode"]
    assert len(reads) == (1 if own is None else 0)  # cached, and only when needed


@pytest.mark.parametrize("doc", [None, {"_id": "rtSettings.missedMode", "val": "new-mode"}])
async def test_missing_account_mode_keeps_the_assumption(settings, real_profile_reads, doc):
    docs = [{"_id": "g", "db": "RecurringTasks"}] + ([doc] if doc else [])
    start(settings, *docs, routes={"/todayItems": occurrences(*OCC_DAYS)})
    out = await server.get_today_items.fn(date="2026-12-30")
    assert out["count"] == 3 and "Keep them all" in out["assumption"] and "account_missed_mode" not in out


async def test_account_mode_without_full_access_token(tmp_path, real_profile_reads):
    from marvin_mcp.config import Settings

    # Without the token nothing is read, and the earlier behavior and text apply.
    s = start(Settings(api_token="testapitoken", full_access_token=None, mcp_auth_token="x", state_dir=tmp_path),
              {"_id": "rtSettings.missedMode", "db": "ProfileItems", "val": "carry"},
              routes={"/todayItems": occurrences(*OCC_DAYS)})
    out = await server.get_today_items.fn(date="2026-12-30")
    assert out["count"] == 3 and "account_missed_mode" not in out and s.n("/doc") == 0
    assert "filter_warning" in out or "assumption" in out


async def test_unreadable_account_mode_keeps_the_assumption(settings, real_profile_reads):
    def only_profile(s, body):
        last = s.log[-1][2].get("id")
        return 500 if last == "rtSettings.missedMode" else None

    start(settings, {"_id": "g", "db": "RecurringTasks"}, routes={"/todayItems": occurrences(*OCC_DAYS)},
          doc=[only_profile] * 12)
    out = await server.get_today_items.fn(date="2026-12-30")
    assert out["count"] == 3 and "assumption" in out


async def test_due_items_follow_the_account_mode(settings, real_profile_reads):
    occ = [{**o, "dueDate": o["day"]} for o in occurrences(*OCC_DAYS)]
    start(settings, {"_id": "g", "db": "RecurringTasks"},
          {"_id": "rtSettings.missedMode", "db": "ProfileItems", "val": "carry"}, routes={"/dueItems": occ})
    out = await server.get_due_items.fn(by="2026-12-30")
    assert out["count"] == 1 and out["hidden_count"] == 2


# ------------------------------------------------------------ the rollover text


@pytest.mark.parametrize("setting,items,state,words", [
    (False, [{"_id": "a", "day": "2026-12-28"}], "off", "Why is not known"),
    (None, [{"_id": "a", "day": "2026-12-28"}], "not_set", "Why is not known"),
    (False, [{"_id": "a", "day": "2026-12-30"}], "off", "only items with day = the date"),
    (False, [], "off", "only items with day = the date"),
    (False, [{"_id": "a", "day": "unassigned", "dueDate": "2026-12-30"}], "off", "deadline"),
    (False, [{"_id": "a", "day": "2026-12-28", "dueDate": "2026-12-29"}], "unknown", "deadline"),
    (True, [{"_id": "a", "day": "2026-12-28"}], "on", "day <= the date"),
    (True, [{"_id": "a", "day": "2026-12-30"}], "on", "day <= the date"),
    (True, [{"_id": "a", "day": "unassigned", "dueDate": "2026-12-30"}], "on", "Also items with a deadline"),
])
async def test_selection_never_contradicts_the_list(settings, real_profile_reads, setting, items, state, words):
    docs = [] if setting is None else [{"_id": "strategies.rollover", "db": "ProfileItems", "val": setting}]
    s = start(settings, *docs, routes={"/todayItems": [{"title": "x", "done": False, **i} for i in items]})
    out = await server.get_today_items.fn(date="2026-12-30")
    assert out["rollover"] == state and words in out["selection"], out["selection"]
    assert s.n("/doc") == 2  # day start and rollover, as before


# ------------------------------------------------------------ warnings


async def test_past_time_and_reminder_warn(settings):
    start(settings, {"_id": "new", "db": "Tasks"})
    out = await server.create_task.fn(title="x", day="2026-01-02", time="10:00", reminders=["before:10"])
    assert out["created"] and "2026-01-02 10:00" in out["warnings"][0] and "2026-01-02 09:50" in out["warnings"][1]
    out = await server.create_task.fn(title="x", day="2099-01-02", time="10:00", reminders=["before:10"])
    assert "warnings" not in out


async def test_moving_a_timed_task_into_the_past_warns(settings):
    start(settings, {"_id": "t", "db": "Tasks", "title": "10:00 x", "taskTime": "10:00", "day": "2099-01-01"})
    assert "has already passed" in (await server.update_task.fn(item_id="t", day="2026-01-02"))["warnings"][0]
    assert "warnings" not in await server.update_task.fn(item_id="t", day="2099-01-02")


async def test_set_reminder_in_the_past_warns(settings):
    start(settings, {"_id": "t", "db": "Tasks", "title": "x"})
    for kw in ({"task_id": "t"}, {"title": "x"}):
        out = await server.set_reminder.fn(time_unix_seconds=1_700_000_000, **kw)
        assert out["reminder_id"] and "has already passed" in out["warnings"][0]
        assert "warnings" not in await server.set_reminder.fn(time_unix_seconds=4_000_000_000, **kw)


async def test_orbit_and_backburner_warn(settings):
    for call, id_ in ((server.update_task.fn, "t"), (server.update_category_or_project.fn, "p")):
        def fresh(**kw):
            start(settings, {"_id": id_, "db": "Tasks" if id_ == "t" else "Categories", "title": "x", **kw})

        fresh()
        assert "orbit" in (await call(item_id=id_, orbit=True, backburner=True))["warnings"][0]
        fresh(backburner=True)
        assert "orbit" in (await call(item_id=id_, orbit=True))["warnings"][0]
        fresh(backburner=True)
        assert "warnings" not in await call(item_id=id_, orbit=True, backburner=False)
        fresh(backburner=True, orbit=True)
        assert "warnings" not in await call(item_id=id_, title="new")


def page_server(settings, note):
    page = {"_id": "pg_1", "db": "Pages", "notebookId": "nb", "rank": 1, "title": "s", "note": note}
    return start(settings, page, routes={"/notebook": {"notebook": {"_id": "nb", "parentId": None}, "pages": [dict(page)]}})


async def test_overwritten_page_text_is_returned_but_not_logged(settings, caplog):
    caplog.set_level("DEBUG")
    page_server(settings, "private old text")
    out = await nbt.update_notebook_page.fn(page_id="pg_1", text="new")
    assert out["previous_text"] == "private old text" and "was replaced" in out["warnings"][0]
    assert "private" not in caplog.text
    page_server(settings, "x" * (nbt.PREVIOUS_TEXT_MAX + 1))
    out = await nbt.update_notebook_page.fn(page_id="pg_1", text="new", confirm=True)
    assert "previous_text" not in out and "too long" in out["warnings"][0] and len(out["warnings"][0]) < 400


@pytest.mark.parametrize("note,change", [
    ("old", {"text": "old with more"}), ("", {"text": "new"}), ("old", {"append": "more"}), ("old", {"title": "t"}),
])
async def test_page_changes_that_keep_the_text_do_not_warn(settings, note, change):
    page_server(settings, note)
    assert "warnings" not in await nbt.update_notebook_page.fn(page_id="pg_1", **change)


# ------------------------------------------------------------ small fixes


async def test_deleted_mip_project_warns_and_list_is_untouched(settings):
    proj = {"_id": "p", "db": "Categories", "type": "project", "title": "p"}
    s = start(settings, proj, {"_id": "MIP", "db": "ProfileItems", "val": ["p", "q"]})
    out = await server.delete_task.fn(item_id="p")
    assert "Most Important Projects" in out["warnings"][0] and s.docs["MIP"]["val"] == ["p", "q"]
    assert s.n("/doc/update") == 0
    start(settings, proj, {"_id": "MIP", "db": "ProfileItems", "val": ["q"]})
    assert "warnings" not in await server.delete_task.fn(item_id="p")
    start(settings, proj)  # the list does not exist
    assert "warnings" not in await server.delete_task.fn(item_id="p")


async def test_deleting_a_task_or_category_does_not_read_mip(settings):
    for doc in ({"_id": "t", "db": "Tasks", "title": "t"}, {"_id": "t", "db": "Categories", "type": "category"}):
        s = start(settings, doc)
        await server.delete_task.fn(item_id="t")
        assert not [x for x in s.log if x[2].get("id") == "MIP"]


async def test_delete_notebook_with_deleted_parent_succeeds(settings):
    nb = {"_id": "nb", "db": "Notebooks", "parentId": "gone"}
    page = {"_id": "pg", "db": "Pages", "notebookId": "nb", "rank": 1, "note": "text"}
    s = start(settings, nb, page, routes={"/notebook": {"notebook": dict(nb), "pages": [dict(page)]}})
    out = await nbt.delete_notebook.fn(notebook_id="nb", confirm=True)
    assert out["deleted"] == "nb" and out["saved_text"] == "text" and "error" not in out
    assert "note_written_back_to" not in out and "gone" in out["warnings"][0] and not s.docs


async def test_delete_missing_notebook_is_already_absent(settings):
    start(settings, notebook=[httpx.Response(404, text="Notebook not found\n")])
    out = await nbt.delete_notebook.fn(notebook_id="nb")
    assert out["already_absent"] is True and "error" not in out
    s = start(settings, {"_id": "nb", "db": "Notebooks"}, notebook=[httpx.Response(404, text="Notebook not found\n")])
    out = await nbt.delete_notebook.fn(notebook_id="nb", confirm=True)  # false 404
    assert "run the tool again" in out["error"] and "nb" in s.docs
    start(settings, notebook=[500] * 3)
    assert "error" in await nbt.delete_notebook.fn(notebook_id="nb")


@pytest.mark.parametrize("call,unknown", [
    (lambda c: c.add_task({"title": "x"}), True),
    (lambda c: c.add_project({"title": "x"}), True),
    (lambda c: c.get_doc("x", retry_429=False), False),
    (lambda c: c.request("POST", "/doc/update", json={}, retry_429=False), False),
])
async def test_200_too_many_requests_on_an_unsafe_write_is_unknown(settings, call, unknown):
    """Not a refusal by the API itself: a blind repeat could give a duplicate."""
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"error": "too_many_requests"})

    c = MarvinClient(settings, RateLimiter(), transport=httpx.MockTransport(handler))
    with pytest.raises(MarvinError) as e:
        await call(c)
    assert e.value.outcome_unknown is unknown
    assert ("unknown whether anything was written" in str(e.value)) is unknown
    assert server.tool_error(e.value).get("write_outcome") == ("unknown" if unknown else None)
    assert len(sent) == 1


def test_compact_shows_a_goal_section_only_while_linked():
    """The section stays on the item after unlinking and would read as a link."""
    linked = {"_id": "a", "title": "x", "g_in_g1": True, "g_sec_g1": "d", "g_in_g2": False, "g_sec_g2": "d", "g_sec_g3": "d"}
    assert compact.doc(linked) == {"_id": "a", "title": "x", "g_in_g1": True, "g_sec_g1": "d"}


def test_compact_leaves_out_internal_fields_whatever_their_value():
    doc = {"_id": "a", "title": "x", "recurring": True, "recurringTaskId": "r", "snooze": 5, "calURL": "u", "calId": "c"}
    assert compact.doc(doc) == {"_id": "a", "title": "x", "recurringTaskId": "r", "calId": "c"}
