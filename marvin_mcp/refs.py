"""Parent and labels are checked before a write (1.10.0).

Marvin's server checks neither parentId nor labelIds: a wrong id is stored
as it is, and the item does not show where it should ("Items whose parent
doesn't exist are moved to the Inbox when Marvin opens", API endpoints page,
read 2027-01-01).

Known ids are kept in memory for an hour. If an id is missing there,
/categories or /labels is read again at most once an hour, and then the
parent is read directly with /doc. Only an answer that says the document is
missing rejects; a read error lets the write through with a note. That
something is missing is never cached: it can be created in the app the next
second.
"""

from __future__ import annotations

import time
from typing import Any

from .client import MarvinError, MarvinRateLimited
from .ratelimit import DailyBudgetExceeded, QueueTimeout

TTL_S = 60 * 60
# The Inbox and the top level do not exist as documents.
ROOT_PARENTS = frozenset({"unassigned", "root"})

_known: dict[str, set[str]] = {"parents": set(), "labels": set()}
_read_at: dict[str, float] = {}


def reset() -> None:
    _read_at.clear()
    for ids in _known.values():
        ids.clear()


def _fresh(kind: str) -> bool:
    return kind in _read_at and time.monotonic() - _read_at[kind] < TTL_S


def remember(kind: str, docs: Any) -> None:
    """The whole list from /categories or /labels."""
    _known[kind] = {str(d["_id"]) for d in docs or [] if isinstance(d, dict) and d.get("_id")}
    _read_at[kind] = time.monotonic()


def add_parent(doc: Any) -> None:
    """A project or category that we created or read ourselves."""
    if isinstance(doc, dict) and doc.get("_id"):
        _known["parents"].add(str(doc["_id"]))


def add_label(label_id: str) -> None:
    _known["labels"].add(label_id)


def forget_parent(doc_id: str) -> None:
    _known["parents"].discard(doc_id)


def _read_failed(what: str) -> str:
    return f"{what} could not be checked (read error); the write was made anyway. Check that the item ended up right."


async def _check_parent(client, parent_id: str, retry_429: bool) -> str | None:
    if parent_id in ROOT_PARENTS:
        return None
    if not parent_id.strip():
        raise MarvinError("parent_id must not be empty; nothing was written. Use 'unassigned' for the Inbox.")
    if not _fresh("parents"):
        try:
            remember("parents", await client.categories(retry_429=retry_429))
        except MarvinRateLimited:
            raise
        except (MarvinError, DailyBudgetExceeded, QueueTimeout):
            pass  # the direct read below decides
    if _fresh("parents") and parent_id in _known["parents"]:
        return None
    if not client.has_full_access:
        # /categories leaves out done projects, so the list alone does not prove that it is missing.
        return (f"The parent {parent_id!r} is not among the categories and open projects. It may be a done project; "
                "without the Full Access Token that cannot be settled, and the write was made.")
    try:
        doc = await client.get_doc(parent_id, retry_429=retry_429)
    except MarvinRateLimited:
        raise
    except (MarvinError, DailyBudgetExceeded, QueueTimeout):
        return _read_failed(f"The parent {parent_id!r}")
    if isinstance(doc, dict) and doc.get("error") == "not_found":
        raise MarvinError(
            f"The parent {parent_id!r} does not exist in Marvin; nothing was written. Get the right id with "
            "get_categories, or use 'unassigned' for the Inbox."
        )
    if not isinstance(doc, dict) or not doc.get("db"):
        return _read_failed(f"The parent {parent_id!r}")
    if doc["db"] != "Categories":
        raise MarvinError(
            f"The parent {parent_id!r} is neither a category nor a project (db {doc['db']}); nothing was written."
        )
    add_parent(doc)
    return None


async def _check_labels(client, label_ids: list[str], retry_429: bool) -> str | None:
    if _fresh("labels") and set(label_ids) <= _known["labels"]:
        return None
    try:
        remember("labels", await client.labels(retry_429=retry_429))
    except MarvinRateLimited:
        raise
    except (MarvinError, DailyBudgetExceeded, QueueTimeout):
        return _read_failed("The labels")
    missing = [x for x in label_ids if x not in _known["labels"]]
    if missing:
        raise MarvinError(f"The labels {missing} do not exist in Marvin; nothing was written. Get the right ids with get_labels.")
    return None


async def check(parent_id: str | None = None, label_ids: list[str] | None = None, *,
                creating: bool = False) -> list[str]:
    """Raises MarvinError when the parent or a label does not exist;
    otherwise any notes. `creating`: a 429 is returned at once, as for the
    creation itself, so that a client that gave up does not get a duplicate."""
    from .server import get_client

    notes = []
    if parent_id is not None:
        notes.append(await _check_parent(get_client(), parent_id, not creating))
    if label_ids:
        notes.append(await _check_labels(get_client(), label_ids, not creating))
    return [n for n in notes if n]


_real_check = check
