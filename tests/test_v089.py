"""Internal 0.8.9 (public 1.8.1): delete_task on an occurrence whose recurring task is already deleted.
/doc answers 200 with the tombstone, and /doc/update on it gives 500 — so no
deletedDates is written, only the occurrence is deleted."""

from marvin_mcp import server

from .test_v080 import del_routes, init, occ

TOMB = {"_id": "g", "error": "not_found", "reason": "deleted"}


async def test_this_on_orphan_writes_nothing_and_deletes_occurrence(settings):
    doc = occ("2026-10-13")
    s = init(settings, del_routes(TOMB, [], doc))
    out = await server.delete_task.fn(item_id="2026-10-13_g")
    assert not s.calls("/doc/update")
    assert [x[2]["itemId"] for x in s.calls("/doc/delete")] == ["2026-10-13_g"]
    assert out["recurring_task_missing"] == "g" and "deleted_dates" not in out
    assert "no longer exists" in out["note"]
    assert [x[1] for x in s.log] == ["/doc", "/doc", "/doc/delete"]


async def test_all_on_orphan_deletes_only_occurrence(settings):
    doc = occ("2026-10-13")
    s = init(settings, del_routes(TOMB, [occ("2026-10-14")], doc))
    out = await server.delete_task.fn(item_id="2026-10-13_g", scope="all")
    assert not s.calls("/children") and not s.calls("/doc/update")
    assert [x[2]["itemId"] for x in s.calls("/doc/delete")] == ["2026-10-13_g"]
    assert out["recurring_task_missing"] == "g" and "deleted_recurring_task" not in out


async def test_live_generator_unchanged_one_read(settings):
    gen = {"_id": "g", "db": "RecurringTasks", "parentId": "P"}
    s = init(settings, del_routes(gen, [], occ("2026-10-13")))
    out = await server.delete_task.fn(item_id="2026-10-13_g")
    assert [x[1] for x in s.log] == ["/doc", "/doc", "/doc/update", "/doc/delete"]
    assert "recurring_task_missing" not in out
