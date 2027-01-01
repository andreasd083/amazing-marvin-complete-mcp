"""1.9.0: 200 with {error}, Day Starts At, rollover, snooze, trackers,
reward-point wording, reminders on occurrences and the cleanup grace
period."""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest

from marvin_mcp import chain as chainmod
from marvin_mcp import profile, ratelimit, server
from marvin_mcp import tools_recurring as rct
from marvin_mcp.client import MarvinClient, MarvinError, MarvinRateLimited
from marvin_mcp.config import TIMEZONE
from marvin_mcp.ratelimit import RateLimiter

from .conftest import RecordingTransport
from .test_v080 import GEN, GEN_AT, init, occ, rec_routes, setters_of


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(chainmod, "DELETE_SYNC_PAUSE_S", 0.0)
    monkeypatch.setattr(ratelimit, "COOLDOWN_S", 0.0)


def at(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=TIMEZONE)


def clock(monkeypatch, when):
    monkeypatch.setattr(profile, "now_local", lambda: when)
    monkeypatch.setattr(server, "local_today", lambda now=None: (now or when).strftime("%Y-%m-%d"))


def profile_values(monkeypatch, values: dict):
    async def fake(key):
        if key in values:
            return values[key], True, True
        return None, False, True

    monkeypatch.setattr(profile, "read_profile_item", fake)


# ------------------------------------------------------------ 200 with {error}


def client_with(handler, settings):
    limiter = RateLimiter()
    return MarvinClient(settings, limiter, transport=httpx.MockTransport(handler)), limiter


async def test_200_too_many_requests_on_delete_is_429(settings, monkeypatch):
    monkeypatch.setattr(ratelimit, "COOLDOWN_S", 5.0)
    body = {"error": "too_many_requests", "reason": "You`ve exceeded your rate limit allowance."}
    c, limiter = client_with(lambda r: httpx.Response(200, json=body), settings)
    with pytest.raises(MarvinRateLimited):
        await c.delete_doc("x")
    assert limiter.cooldown_remaining > 0


@pytest.mark.parametrize("call", [
    lambda c: c.update_doc("x", []),
    lambda c: c.create_doc({"_id": "x"}),
    lambda c: c.mark_done("x"),
])
async def test_200_error_body_on_writes_is_error(settings, call):
    c, _ = client_with(lambda r: httpx.Response(200, json={"error": "conflict", "reason": "Document update conflict."}), settings)
    with pytest.raises(MarvinError) as e:
        await call(c)
    assert "conflict" in str(e.value)


async def test_get_doc_not_found_passes_through(settings):
    body = {"error": "not_found", "reason": "deleted"}
    c, _ = client_with(lambda r: httpx.Response(200, json=body), settings)
    assert await c.get_doc("gone") == body


async def test_get_doc_too_many_requests_is_429(settings):
    c, _ = client_with(lambda r: httpx.Response(200, json={"error": "too_many_requests"}), settings)
    with pytest.raises(MarvinRateLimited):
        await c.get_doc("x")


async def test_normal_doc_with_error_like_text_passes(settings):
    doc = {"_id": "t", "title": "error", "note": "error"}
    c, _ = client_with(lambda r: httpx.Response(200, json=doc), settings)
    assert await c.update_doc("t", []) == doc


async def test_delete_task_reports_failure_on_200_error(settings):
    doc = {"_id": "t1", "db": "Tasks", "title": "x"}

    def routes(method, path, params, body):
        if path == "/doc" and method == "GET":
            return doc
        if path == "/doc/delete":
            return {"error": "too_many_requests", "reason": "slow down"}
        return {"ok": True}

    init(settings, routes)
    out = await server.delete_task.fn(item_id="t1")
    assert "error" in out and "deleted" not in out
    assert out["failed_step"] == "delete"


# ------------------------------------------------------------ profile: dayStartTime and rollover


@pytest.mark.parametrize("val,minutes", [
    ("03:00", 180), ("00:00", 0), ("06:00", 360), ("06:30", 0), ("08:00", 0),
    ("3:00", 0), (None, 0), (3, 0), ("01:30", 90),
])
def test_parse_day_start(val, minutes):
    assert profile.parse_day_start(val) == minutes


def test_shifted_today():
    assert profile.shifted_today(at(2026, 12, 2, 1, 0), 180) == "2026-12-01"
    assert profile.shifted_today(at(2026, 12, 2, 3, 0), 180) == "2026-12-02"
    assert profile.shifted_today(at(2026, 12, 2, 1, 0), 0) == "2026-12-02"
    assert profile.shifted_today(at(2026, 1, 1, 2, 59), 180) == "2025-12-31"


async def test_read_profile_item_caches_value_and_absence(settings, real_profile_reads):
    seen = []

    def handler(request):
        seen.append(request.url.params["id"])
        if request.url.params["id"] == "dayStartTime":
            return httpx.Response(200, json={"_id": "dayStartTime", "db": "ProfileItems", "val": "03:00"})
        return httpx.Response(200, json={"error": "not_found", "reason": "missing"})

    server.init(settings, transport=RecordingTransport(handler=handler))
    assert await profile.day_start_minutes() == 180
    assert await profile.day_start_minutes() == 180
    assert await profile.rollover_state() == "not_set"
    assert await profile.rollover_state() == "not_set"
    assert seen == ["dayStartTime", "strategies.rollover"]


async def test_read_profile_item_failure_falls_back_and_is_cached_briefly(settings, real_profile_reads, monkeypatch):
    seen = []

    def handler(request):
        seen.append(1)
        return httpx.Response(500, text="boom")

    server.init(settings, transport=RecordingTransport(handler=handler))
    assert await profile.day_start_minutes() == 0
    assert await profile.rollover_state() == "unknown"
    assert await profile.day_start_minutes() == 0
    assert await profile.rollover_state() == "unknown"
    assert len(seen) == 6  # two settings, three attempts each (1.10.0)
    monkeypatch.setattr(profile, "FAILURE_TTL_S", -1)
    profile.reset()
    await profile.day_start_minutes()
    await profile.day_start_minutes()
    assert len(seen) == 12


async def test_no_full_access_token_makes_no_profile_reads(tmp_path, real_profile_reads):
    from marvin_mcp.config import Settings

    s = Settings(api_token="testapitoken", full_access_token=None, mcp_auth_token="x", state_dir=tmp_path)
    t = RecordingTransport(handler=lambda r: httpx.Response(200, json=[]))
    server.init(s, transport=t)
    out = await server.get_today_items.fn()
    assert len(t.requests) == 1 and t.requests[0].url.path.endswith("/todayItems")
    assert out["rollover"] == "unknown" and out["profile_reads"] == 0


async def test_user_today_without_setting_is_calendar_day(settings, monkeypatch):
    clock(monkeypatch, at(2026, 12, 2, 1, 0))
    init(settings, lambda *a: {"ok": True})
    assert await server.user_today() == "2026-12-02"


async def test_ratelimit_day_ignores_day_start(monkeypatch):
    profile_values(monkeypatch, {"dayStartTime": "06:00"})
    assert RateLimiter._today() == datetime.now(TIMEZONE).strftime("%Y-%m-%d")


# ------------------------------------------------------------ get_today_items


def today_routes(items):
    def routes(method, path, params, body):
        if path == "/todayItems":
            return items
        if path == "/dueItems":
            return items
        return {"ok": True}
    return routes


async def test_today_items_default_date_follows_day_start(settings, monkeypatch):
    clock(monkeypatch, at(2026, 12, 2, 1, 0))
    profile_values(monkeypatch, {"dayStartTime": "03:00", "strategies.rollover": True})
    s = init(settings, today_routes([]))
    out = await server.get_today_items.fn()
    assert s.calls("/todayItems")[0][3]["date"] == "2026-12-01"
    assert out["date"] == "2026-12-01"
    assert out["day_start"] == "03:00" and "day_start_note" in out
    assert out["rollover"] == "on" and "day <=" in out["selection"]


async def test_today_items_after_day_start_uses_calendar_day(settings, monkeypatch):
    clock(monkeypatch, at(2026, 12, 2, 4, 0))
    profile_values(monkeypatch, {"dayStartTime": "03:00", "strategies.rollover": False})
    s = init(settings, today_routes([]))
    out = await server.get_today_items.fn()
    assert s.calls("/todayItems")[0][3]["date"] == "2026-12-02"
    assert out["rollover"] == "off" and "day_start_note" not in out


async def test_today_items_rollover_not_set(settings, monkeypatch):
    init(settings, today_routes([]))
    out = await server.get_today_items.fn()
    assert out["rollover"] == "not_set"
    assert "day_start" not in out


async def test_today_items_hides_snoozed_by_default(settings, monkeypatch):
    now = at(2026, 12, 2, 16, 45)
    clock(monkeypatch, now)
    later = int(now.timestamp() * 1000) + 3_600_000
    earlier = int(now.timestamp() * 1000) - 60_000
    items = [
        {"_id": "a", "title": "snoozed", "day": "2026-12-02", "itemSnoozeTime": later},
        {"_id": "b", "title": "expired snooze", "day": "2026-12-02", "itemSnoozeTime": earlier},
        {"_id": "c", "title": "plain", "day": "2026-12-02"},
    ]
    init(settings, today_routes(items))
    out = await server.get_today_items.fn()
    assert [i["_id"] for i in out["items"]] == ["b", "c"]
    assert out["snoozed_count"] == 1 and out["snoozed"][0]["id"] == "a"
    assert out["snoozed"][0]["snoozed_until"] == "2026-12-02 17:45"
    out = await server.get_today_items.fn(include_snoozed=True)
    assert out["count"] == 3 and out["snoozed_included"] is True


async def test_due_items_hides_snoozed(settings, monkeypatch):
    now = at(2026, 12, 2, 16, 45)
    clock(monkeypatch, now)
    items = [{"_id": "a", "dueDate": "2026-12-02", "itemSnoozeTime": int(now.timestamp() * 1000) + 1000}]
    init(settings, today_routes(items))
    out = await server.get_due_items.fn()
    assert out["count"] == 0 and out["snoozed_count"] == 1


# ------------------------------------------------------------ mark_done: day correction


def done_routes(doc, result):
    def routes(method, path, params, body):
        if path == "/doc" and method == "GET":
            return doc
        if path == "/markDone":
            return result
        if path == "/doc/update":
            return {**result, "day": setters_of(body).get("day", result.get("day"))}
        return {"ok": True}
    return routes


async def test_mark_done_moves_server_day_before_day_start(settings, monkeypatch):
    clock(monkeypatch, at(2026, 12, 2, 1, 0))
    profile_values(monkeypatch, {"dayStartTime": "03:00"})
    doc = {"_id": "t", "db": "Tasks", "day": "unassigned", "firstScheduled": "unassigned"}
    result = {"_id": "t", "done": True, "doneAt": 1, "day": "2026-12-02"}
    s = init(settings, done_routes(doc, result))
    out = await server.mark_done.fn(item_id="t")
    ups = s.calls("/doc/update")
    assert len(ups) == 1 and setters_of(ups[0][2])["day"] == "2026-12-01"
    assert "fieldUpdates.day" in setters_of(ups[0][2])
    assert out["day_corrected"]["from"] == "2026-12-02" and out["day_corrected"]["to"] == "2026-12-01"
    assert out["completed"]["day"] == "2026-12-01"


async def test_mark_done_keeps_explicit_calendar_day(settings, monkeypatch):
    clock(monkeypatch, at(2026, 12, 2, 1, 0))
    profile_values(monkeypatch, {"dayStartTime": "03:00"})
    doc = {"_id": "t", "db": "Tasks", "day": "2026-12-02"}
    result = {"_id": "t", "done": True, "doneAt": 1, "day": "2026-12-02"}
    s = init(settings, done_routes(doc, result))
    out = await server.mark_done.fn(item_id="t")
    assert not s.calls("/doc/update") and "day_corrected" not in out


async def test_mark_done_no_correction_without_setting_or_after_start(settings, monkeypatch):
    doc = {"_id": "t", "db": "Tasks", "day": "unassigned"}
    result = {"_id": "t", "done": True, "doneAt": 1, "day": "2026-12-02"}
    clock(monkeypatch, at(2026, 12, 2, 1, 0))
    s = init(settings, done_routes(doc, result))
    await server.mark_done.fn(item_id="t")
    assert not s.calls("/doc/update")
    clock(monkeypatch, at(2026, 12, 2, 3, 30))
    profile_values(monkeypatch, {"dayStartTime": "03:00"})
    s = init(settings, done_routes(doc, result))
    await server.mark_done.fn(item_id="t")
    assert not s.calls("/doc/update")


async def test_unmark_done_after_day_correction_still_clears_day(settings, monkeypatch):
    done_at = 1796180400000
    doc = {"_id": "t", "db": "Tasks", "done": True, "doneAt": done_at, "day": "2026-12-01",
           "firstScheduled": "unassigned", "fieldUpdates": {"day": done_at + 3500}}
    s = init(settings, done_routes(doc, doc))
    out = await server.unmark_done.fn(item_id="t")
    st = setters_of(s.calls("/doc/update")[0][2])
    assert st["day"] is None and "day_note" in out


async def test_unmark_done_keeps_day_set_by_user_later(settings):
    done_at = 1796180400000
    doc = {"_id": "t", "db": "Tasks", "done": True, "doneAt": done_at, "day": "2026-12-01",
           "firstScheduled": "unassigned", "fieldUpdates": {"day": done_at + 10 * 60_000}}
    s = init(settings, done_routes(doc, doc))
    await server.unmark_done.fn(item_id="t")
    assert "day" not in setters_of(s.calls("/doc/update")[0][2])


# ------------------------------------------------------------ get_goals: trackers


async def test_get_goals_reads_trackers(settings):
    goals = [{"_id": "g1", "title": "Read", "trackerProgress_tr1": True, "trackerProgress_off": False},
             {"_id": "g2", "title": "No tracker"}]
    tracker = {"_id": "tr1", "db": "Trackers", "title": "Books", "history": [1796100000000, 0, 1796125000000, 3]}

    def routes(method, path, params, body):
        if path == "/goals":
            return goals
        if path == "/doc":
            return tracker
        return {"ok": True}

    s = init(settings, routes)
    out = await server.get_goals.fn()
    assert out["tracker_reads"] == 1 and len(s.calls("/doc")) == 1
    tp = out["goals"][0]["tracker_progress"][0]
    assert tp["latest_value"] == 3 and tp["entries"] == 2 and tp["title"] == "Books"
    out = await server.get_goals.fn(include_trackers=False)
    assert "tracker_reads" not in out


async def test_get_goals_caps_tracker_reads(settings, monkeypatch):
    monkeypatch.setattr(server, "MAX_TRACKER_READS", 2)
    goals = [{"_id": f"g{i}", f"trackerProgress_t{i}": True} for i in range(4)]

    def routes(method, path, params, body):
        if path == "/goals":
            return goals
        return {"_id": params.get("id"), "history": []}

    s = init(settings, routes)
    out = await server.get_goals.fn()
    assert out["tracker_reads"] == 2 and out["trackers_not_read"] == ["t2", "t3"]
    assert len(s.calls("/doc")) == 2


# ------------------------------------------------------------ spend 400


async def test_spend_over_balance_is_clear_error(settings):
    def handler(request):
        return httpx.Response(400, text="Not enough reward points")

    server.init(settings, transport=RecordingTransport(handler=handler))
    out = await server.spend_reward_points.fn(points=1000)
    assert out.get("insufficient_points") is True and "balance is too low" in out["error"]


# ------------------------------------------------------------ reminders on occurrences


RT = "rt_2026-12-03_g_2026-12-03_2100"


async def test_delete_occurrence_removes_rt_reminders_from_list(settings):
    gen = {"_id": "g", "db": "RecurringTasks", "parentId": "P", "deletedDates": [], "reminderTimes": ["21:00"]}
    doc = occ("2026-12-03", reminders=[{"reminderId": RT, "time": 1796328000}])
    doc["_id"] = "2026-12-03_g"

    def routes(method, path, params, body):
        if path == "/doc" and method == "GET":
            return gen if params["id"] == "g" else doc
        return {"ok": True}

    s = init(settings, routes)
    out = await server.delete_task.fn(item_id="2026-12-03_g")
    ids = s.calls("/reminder/delete")[0][2]["reminderIds"]
    assert RT in ids and out["deleted"] == {"ok": True}
    ups = [setters_of(x[2]) for x in s.calls("/doc/update") if x[2]["itemId"] == "2026-12-03_g"]
    assert ups and ups[0]["reminders"] == []


async def test_delete_occurrence_derives_rt_ids_when_list_empty(settings):
    gen = {"_id": "g", "db": "RecurringTasks", "parentId": "P", "deletedDates": [], "reminderTimes": ["21:00", "07:30"]}
    doc = occ("2026-12-03")
    doc["_id"] = "2026-12-03_g"

    def routes(method, path, params, body):
        if path == "/doc" and method == "GET":
            return gen if params["id"] == "g" else doc
        return {"ok": True}

    s = init(settings, routes)
    await server.delete_task.fn(item_id="2026-12-03_g")
    ids = s.calls("/reminder/delete")[0][2]["reminderIds"]
    assert ids == [RT, "rt_2026-12-03_g_2026-12-03_0730"]
    # nothing to clear: the occurrence has no reminder fields
    assert not [x for x in s.calls("/doc/update") if x[2]["itemId"] == "2026-12-03_g"]


async def test_cleanup_removes_rt_reminders(settings, monkeypatch):
    monkeypatch.setattr(server, "local_today", lambda now=None: "2026-10-11")
    gen = {**GEN, "reminderTimes": ["21:00"]}
    o14 = occ("2026-10-14", reminders=[{"reminderId": "rt_2026-10-14_g_2026-10-14_2100", "time": 1}])
    s = init(settings, rec_routes(gen, [occ("2026-10-11"), occ("2026-10-12"), o14]))
    out = await rct.update_recurring_task.fn(recurring_task_id="g", repeat="every_x_days", interval=3, confirm=True)
    removed = out["cleanup"]["removed"]
    assert removed == ["2026-10-11_g", "2026-10-14_g"]  # every 3rd day from 10-09: the 12th fits
    ids = s.calls("/reminder/delete")[0][2]["reminderIds"]
    assert "rt_2026-10-11_g_2026-10-11_2100" in ids  # derived, the list is empty
    assert "rt_2026-10-14_g_2026-10-14_2100" in ids  # from the list
    assert "rt_2026-10-12_g_2026-10-12_2100" not in ids
    assert out["cleanup"]["reminders_removed"] == ids


def test_recurring_reminder_ids_shape():
    from marvin_mcp.taskreminders import recurring_reminder_ids as f
    assert f({"_id": "2026-12-03_x", "day": "2026-12-03"}, ["21:00"]) == ["rt_2026-12-03_x_2026-12-03_2100"]
    assert f({"_id": "x", "day": "unassigned"}, ["21:00"]) == []
    assert f({"_id": "x", "day": "2026-12-03"}, ["9:00", None]) == []


# ------------------------------------------------------------ 404 on deletion, reminders-only stamps


async def test_delete_doc_404_is_already_absent(settings):
    c, _ = client_with(lambda r: httpx.Response(404, text="Item not found"), settings)
    assert await c.delete_doc("gone") == {"_id": "gone", "already_absent": True}


async def test_delete_doc_500_still_raises(settings):
    c, _ = client_with(lambda r: httpx.Response(500, text="boom"), settings)
    with pytest.raises(MarvinError):
        await c.delete_doc("x")


def absent_handler(doc_routes, missing):
    calls = []

    def handler(request):
        path = request.url.path.removeprefix("/api")
        body = json.loads(request.content) if request.content else {}
        calls.append((request.method, path, body))
        if path == "/doc/delete" and body.get("itemId") in missing:
            return httpx.Response(404, text="Item not found")
        return httpx.Response(200, json=doc_routes(request.method, path, dict(request.url.params), body))
    return handler, calls


async def test_delete_task_404_counts_as_deleted(settings):
    doc = {"_id": "t1", "db": "Tasks", "title": "x"}
    handler, calls = absent_handler(lambda m, p, q, b: doc if p == "/doc" else {"ok": True}, {"t1"})
    server.init(settings, transport=RecordingTransport(handler=handler))
    out = await server.delete_task.fn(item_id="t1")
    assert "error" not in out and out["already_absent"] is True


async def test_delete_task_all_continues_past_404(settings):
    gen = {"_id": "g", "db": "RecurringTasks", "recurringType": "task", "parentId": "P"}
    occs = [occ("2026-12-03"), occ("2026-12-04")]

    def routes(m, p, q, b):
        if p == "/doc":
            return gen
        if p == "/children":
            return occs
        return {"ok": True}

    handler, calls = absent_handler(routes, {"2026-12-03_g"})
    server.init(settings, transport=RecordingTransport(handler=handler))
    out = await server.delete_task.fn(item_id="g", scope="all")
    assert "error" not in out
    assert out["already_absent"] == ["2026-12-03_g"]
    deleted = [b["itemId"] for m, p, b in calls if p == "/doc/delete"]
    assert deleted == ["2026-12-03_g", "2026-12-04_g", "g"]


def test_reminders_only_stamp_matching_rule_is_untouched():
    from marvin_mcp.recurrence import occurrence_untouched as u
    o = occ("2026-10-12", reminders=[{"reminderId": "rt_2026-10-12_g_2026-10-12_2100", "time": 1}])
    o["fieldUpdates"]["reminders"] = GEN_AT + 99_000_000
    assert u(o, ["21:00"])
    assert not u(o, [])  # the reminders do not match the rule
    assert not u(o, ["07:00"])
    o["fieldUpdates"]["title"] = GEN_AT + 99_000_000
    assert not u(o, ["21:00"])  # another late stamp still counts
    o2 = occ("2026-10-12", reminders=[])
    o2["fieldUpdates"]["reminders"] = GEN_AT + 99_000_000
    assert u(o2, [])  # reminder removed on the whole recurring task: [] matches []


async def test_cleanup_removes_reminder_stamped_occurrence(settings, monkeypatch):
    monkeypatch.setattr(server, "local_today", lambda now=None: "2026-10-11")
    gen = {**GEN, "reminderTimes": ["21:00"]}
    o14 = occ("2026-10-14", reminders=[{"reminderId": "rt_2026-10-14_g_2026-10-14_2100", "time": 1}])
    o14["fieldUpdates"]["reminders"] = GEN_AT + 99_000_000
    s = init(settings, rec_routes(gen, [occ("2026-10-12"), o14]))
    out = await rct.update_recurring_task.fn(recurring_task_id="g", repeat="every_x_days", interval=3, confirm=True)
    assert out["cleanup"]["removed"] == ["2026-10-14_g"]
    ids = s.calls("/reminder/delete")[0][2]["reminderIds"]
    assert "rt_2026-10-14_g_2026-10-14_2100" in ids
