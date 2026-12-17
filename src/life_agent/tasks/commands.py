"""GTD commands — the event-sourced write layer (replaces ``jarvis/db.py``'s writes).

Each command validates, appends event(s) to the ledger (``events.py``, the truth), folds
them into the read-model (``store.apply``), and returns the same human-readable reply the
old ``jarvis/db.py`` returned — the strings the board shows. The ledger write
comes first; the projection is a derived view that a ``store.rebuild`` can always recover.

Identity is origin-aware: a human command mints a unique identity (typing the same task
twice means two tasks); an email-derived assertion passes its content identity in, so a
re-derivation dedups (``store.apply`` is an ``INSERT OR IGNORE`` on identity).

While the list is closed (``TASKS_CLOSED=1``, ``tasks.closed``) every command here answers
``closed.MOVED`` and appends nothing.
"""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

from life_agent.core.config import TASKS_LEDGER
from life_agent.tasks import closed as closed_list
from life_agent.tasks import events as ev
from life_agent.tasks import store
from life_agent.tasks.store import VALID_LISTS

# Module-level so tests can monkeypatch it; defaults to the out-of-repo ledger path.
LEDGER_PATH: Path = TASKS_LEDGER

def _refused_when_closed[**P](command: Callable[P, str]) -> Callable[P, str]:
    """The command, unless the list is closed: then its answer is that the list has moved,
    and nothing is read or written."""

    @functools.wraps(command)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> str:
        return closed_list.MOVED if closed_list.closed() else command(*args, **kwargs)

    return guarded


def _emit(conn: sqlite3.Connection, event: ev.Event) -> None:
    """Append the event to the ledger (truth) then fold it into the read-model (view)."""
    ev.append(LEDGER_PATH, [event])
    store.apply(conn, event)


@_refused_when_closed
def add(
    user_id: int,
    text: str,
    list_name: str = "inbox",
    due_date: str | None = None,
    is_today: bool = False,
    *,
    identity: str | None = None,
    replaces: Sequence[str] = (),
    origin: str = "human",
    valid_time: str | None = None,
) -> str:
    """Add a task. ``identity``, when the caller names one, makes the add happen once.
    ``replaces`` names the identities earlier wordings of the same task were added under:
    whichever of them is still an open task is closed as superseded by the new one, so a
    corrected wording leaves one task and not two. The new task is put
    where he had put the old one, so a corrected typo does not undo his sorting: in its
    list, unless the new words name a list; on its date, unless they name a date or a
    list (naming a list alone clears a date, as ``move`` does); on today's focus."""
    if list_name not in VALID_LISTS:
        return f"Invalid list '{list_name}'. Use one of: {', '.join(VALID_LISTS)}"
    parsed = store.parse_due_date(due_date)
    if due_date and not parsed:
        return f"Invalid date '{due_date}'. Use YYYY-MM-DD format."
    ident = identity or ev.new_identity()
    if identity is not None:
        # a caller that names the task (by an identity of its own) may add it again:
        # the task is there already, and nothing is added
        with store.get_db() as conn:
            there = conn.execute(
                "SELECT id, text FROM tasks WHERE identity = ?", (identity,)
            ).fetchone()
        if there is not None:
            _supersede(_open(replaces, identity), identity)  # an earlier answer stopped short
            return f"Already added [{there['id']}] {there['text']}"
    old = _open(replaces, ident)
    if old and list_name == "inbox":  # the words name no list: his list, and his date
        list_name, parsed = str(old[0]["list"]), parsed or old[0]["due_date"]
    is_today = is_today or any(row["is_today"] for row in old)
    event = ev.asserted(
        ident,
        payload={
            "user_id": user_id,
            "text": text,
            "list": list_name,
            "due_date": parsed,
            "is_today": int(is_today),
            "origin": origin,
        },
        valid_time=valid_time,
    )
    with store.get_db() as conn:
        _emit(conn, event)
        row = conn.execute("SELECT id FROM tasks WHERE identity = ?", (ident,)).fetchone()
    rid = row["id"] if row else "?"
    due_info = f" (due {parsed})" if parsed else ""
    was = ", ".join(f"[{number}]" for number in _supersede(old, ident))
    in_place = f", in place of {was}" if was else ""
    return f"Added [{rid}] {text} to #{list_name}{due_info}{in_place}"


def _open(identities: Sequence[str], new: str) -> list[sqlite3.Row]:
    """The open tasks among these identities, in their order: never the new task itself,
    and not one that was never made, is done already, or was deleted by him."""
    with store.get_db() as conn:
        rows = (
            conn.execute(
                "SELECT id, identity, list, due_date, is_today FROM tasks "
                "WHERE identity = ? AND completed_at IS NULL",
                (identity,),
            ).fetchone()
            for identity in dict.fromkeys(identities)
            if identity != new
        )
        return [row for row in rows if row is not None]


def _supersede(old: list[sqlite3.Row], new: str) -> list[int]:
    """Close each of these open tasks as superseded by ``new``: their numbers."""
    with store.get_db() as conn:
        for row in old:
            _emit(conn, ev.superseded(str(row["identity"]), new))
    return [int(row["id"]) for row in old]


@_refused_when_closed
def complete(user_id: int, task_id: int | None = None, text_match: str | None = None) -> str:
    with store.get_db() as conn:
        if task_id is not None:
            row = store.resolve_by_id(conn, user_id, task_id, active_only=True)
        elif text_match:
            matches = store.resolve_by_text(conn, user_id, text_match)
            if len(matches) > 1:
                # Ambiguity is surfaced, never resolved by an arbitrary pick:
                # list and complete nothing.
                header = f"{len(matches)} tasks match '{text_match}' — which one? Say 'done <id>':"
                return store._format_task_list(matches, header)
            row = matches[0] if matches else None
        else:
            return "Specify a task_id or text_match to complete."
        if not row:
            return "Task not found."
        _emit(conn, ev.disposed(row["identity"], reason="done"))
        text = row["text"]
    return f"Completed: {text}"


@_refused_when_closed
def delete(user_id: int, task_id: int) -> str:
    with store.get_db() as conn:
        row = store.resolve_by_id(conn, user_id, task_id, active_only=False)
        if not row:
            return "Task not found."
        _emit(conn, ev.disposed(row["identity"], reason="dropped"))
        text = row["text"]
    return f"Deleted: {text}"


@_refused_when_closed
def move(user_id: int, task_id: int, new_list: str, due_date: str | None = None) -> str:
    """Move a task to a list, on a date (None clears it). A date the task has already is
    kept as it is, even one in a form a new date may not take (the page sends the task's
    date back with every move), so an old task can still change list."""
    if new_list not in VALID_LISTS:
        return f"Invalid list '{new_list}'. Use one of: {', '.join(VALID_LISTS)}"
    with store.get_db() as conn:
        row = store.resolve_by_id(conn, user_id, task_id, active_only=True)
        if not row:
            return "Task not found."
        kept = due_date is not None and due_date == row["due_date"]
        parsed = due_date if kept else store.parse_due_date(due_date)
        if due_date and not parsed:
            return f"Invalid date '{due_date}'. Use YYYY-MM-DD format."
        _emit(conn, ev.amended(row["identity"], {"list": new_list, "due_date": parsed}))
        text = row["text"]
    due_info = f" (due {parsed})" if parsed else ""
    return f"Moved [{task_id}] {text} to #{new_list}{due_info}"


@_refused_when_closed
def later(user_id: int, task_id: int) -> str:
    """Not now: the task leaves today's focus and keeps its list and its due date.

    Only the focus changes. Bringing it back by itself tomorrow would need a date the task
    store does not keep; moving it to a list or a deadline to fake one loses the real ones
    (the review of #223: a task due on 12-20 became due tomorrow, and a #next task sat in
    "overdue" for good)."""
    with store.get_db() as conn:
        row = store.resolve_by_id(conn, user_id, task_id, active_only=True)
        if not row:
            return "Task not found."
        text = row["text"]
        if not row["is_today"]:
            return f"[{task_id}] {text} is not on today's focus: nothing to put off."
        _emit(conn, ev.amended(row["identity"], {"is_today": 0}))
    return f"Later: [{task_id}] {text}, off today's focus and still #{row['list']}"


@_refused_when_closed
def mark_today(user_id: int, task_id: int, is_today: bool = True) -> str:
    with store.get_db() as conn:
        row = store.resolve_by_id(conn, user_id, task_id, active_only=True)
        if not row:
            return "Task not found."
        _emit(conn, ev.amended(row["identity"], {"is_today": int(is_today)}))
        text = row["text"]
    action = "Marked for today" if is_today else "Unmarked from today"
    return f"{action}: [{task_id}] {text}"


@_refused_when_closed
def clear_today(user_id: int) -> str:
    with store.get_db() as conn:
        rows = conn.execute(
            "SELECT identity FROM tasks "
            "WHERE user_id = ? AND is_today = 1 AND completed_at IS NULL",
            (user_id,),
        ).fetchall()
        for r in rows:
            _emit(conn, ev.amended(r["identity"], {"is_today": 0}))
    return f"Cleared today flag from {len(rows)} tasks."
