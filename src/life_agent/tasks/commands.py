"""GTD commands — the event-sourced write layer (replaces ``jarvis/db.py``'s writes).

Each command validates, appends event(s) to the ledger (``events.py``, the truth), folds
them into the read-model (``store.apply``), and returns the same human-readable reply the
old ``jarvis/db.py`` returned — the strings the Telegram bot sends back. The ledger write
comes first; the projection is a derived view that a ``store.rebuild`` can always recover.

Identity is origin-aware: a human command mints a unique identity (typing the same task
twice means two tasks); an email-derived assertion passes its content identity in, so a
re-derivation dedups (``store.apply`` is an ``INSERT OR IGNORE`` on identity).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from life_agent.core.config import TASKS_LEDGER
from life_agent.tasks import events as ev
from life_agent.tasks import store
from life_agent.tasks.store import VALID_LISTS

# Module-level so tests can monkeypatch it; defaults to the out-of-repo ledger path.
LEDGER_PATH: Path = TASKS_LEDGER


def _emit(conn: sqlite3.Connection, event: ev.Event) -> None:
    """Append the event to the ledger (truth) then fold it into the read-model (view)."""
    ev.append(LEDGER_PATH, [event])
    store.apply(conn, event)


def add(
    user_id: int,
    text: str,
    list_name: str = "inbox",
    due_date: str | None = None,
    is_today: bool = False,
    *,
    identity: str | None = None,
    replaces: str | None = None,
    origin: str = "human",
    valid_time: str | None = None,
) -> str:
    """Add a task. ``identity``, when the transport names one, makes the add happen once.
    ``replaces`` is the identity of the task an earlier wording of the same message made
    (reach/words.py): once the new task is there, that one, if it is still open, is
    closed as superseded by it, so a corrected message leaves one task and not two."""
    if list_name not in VALID_LISTS:
        return f"Invalid list '{list_name}'. Use one of: {', '.join(VALID_LISTS)}"
    parsed = store.parse_due_date(due_date)
    if due_date and not parsed:
        return f"Invalid date '{due_date}'. Use YYYY-MM-DD format."
    ident = identity or ev.new_identity()
    if identity is not None:
        # a transport that names the task (a message's id) may answer that message again:
        # the task is there already, and nothing is added (reach/matrix.py)
        with store.get_db() as conn:
            there = conn.execute(
                "SELECT id, text FROM tasks WHERE identity = ?", (identity,)
            ).fetchone()
        if there is not None:
            _supersede(replaces, identity)  # in case an earlier answer stopped before it
            return f"Already added [{there['id']}] {there['text']}"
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
    was = _supersede(replaces, ident)
    in_place = f", in place of [{was}]" if was is not None else ""
    return f"Added [{rid}] {text} to #{list_name}{due_info}{in_place}"


def _supersede(old: str | None, new: str) -> int | None:
    """Close the open task ``old`` as superseded by ``new``: its number, or None when
    there is no such open task (never made, done already, or deleted by him)."""
    if old is None or old == new:
        return None
    with store.get_db() as conn:
        row = conn.execute(
            "SELECT id FROM tasks WHERE identity = ? AND completed_at IS NULL", (old,)
        ).fetchone()
        if row is None:
            return None
        _emit(conn, ev.superseded(old, new))
        return int(row["id"])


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


def delete(user_id: int, task_id: int) -> str:
    with store.get_db() as conn:
        row = store.resolve_by_id(conn, user_id, task_id, active_only=False)
        if not row:
            return "Task not found."
        _emit(conn, ev.disposed(row["identity"], reason="dropped"))
        text = row["text"]
    return f"Deleted: {text}"


def move(user_id: int, task_id: int, new_list: str, due_date: str | None = None) -> str:
    if new_list not in VALID_LISTS:
        return f"Invalid list '{new_list}'. Use one of: {', '.join(VALID_LISTS)}"
    parsed = store.parse_due_date(due_date)
    if due_date and not parsed:
        return f"Invalid date '{due_date}'. Use YYYY-MM-DD format."
    with store.get_db() as conn:
        row = store.resolve_by_id(conn, user_id, task_id, active_only=True)
        if not row:
            return "Task not found."
        _emit(conn, ev.amended(row["identity"], {"list": new_list, "due_date": parsed}))
        text = row["text"]
    due_info = f" (due {parsed})" if parsed else ""
    return f"Moved [{task_id}] {text} to #{new_list}{due_info}"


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


def mark_today(user_id: int, task_id: int, is_today: bool = True) -> str:
    with store.get_db() as conn:
        row = store.resolve_by_id(conn, user_id, task_id, active_only=True)
        if not row:
            return "Task not found."
        _emit(conn, ev.amended(row["identity"], {"is_today": int(is_today)}))
        text = row["text"]
    action = "Marked for today" if is_today else "Unmarked from today"
    return f"{action}: [{task_id}] {text}"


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
