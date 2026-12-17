"""The GTD read-model: a materialised SQLite projection of ``fold(events)``.

This is the *view*, not the truth — every row is derived from the event ledger
(``events.py``). ``apply`` folds one event into the table incrementally; ``rebuild``
replays the whole ledger from empty (recovery / migration / verification). The read
queries are the GTD surface (lists, today, tags, counts, due, completed) — ported
verbatim from the former ``jarvis/db.py`` and now reading the projection.

Schema is jarvis's ``tasks`` table plus two columns: ``identity`` (the event key linking a
row to its assertion) and ``origin`` (``human`` | ``email`` | ``import``). The autoincrement ``id`` stays
as the human-facing handle: the digest shows it ("[3]"), and the board addresses a task by it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from life_agent.core.config import GTD_DB_PATH
from life_agent.tasks import events as ev

VALID_LISTS = ("inbox", "next", "scheduled", "someday")
_AMENDABLE = frozenset({"list", "due_date", "is_today"})

# Module-level so tests can monkeypatch it; defaults to the out-of-repo read-model path.
DB_PATH: Path = GTD_DB_PATH


def get_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def owner_user_id(db_path: Path | None = None, *, infer: bool = True) -> int:
    """The GTD user id: JARVIS_USER_ID (env/keyring), else (``infer``) the store's sole user.

    THE owner-resolution convention (mail_to_tasks, the digest, the webapps
    all resolve through here — one convention, not per-surface scans). Loud when it
    cannot resolve: a digest sent to a guessed user is worse than none."""
    import os

    env = os.environ.get("JARVIS_USER_ID")
    if env:
        return int(env)
    from life_agent.core import secret

    try:
        return int(secret("JARVIS_USER_ID"))
    except SystemExit:
        pass
    path = db_path if db_path is not None else DB_PATH
    if infer and path.exists():
        rows = sqlite3.connect(path).execute(
            "SELECT DISTINCT user_id FROM tasks"
        ).fetchall()
        if len(rows) == 1:
            return int(rows[0][0])
    raise SystemExit(
        "set JARVIS_USER_ID (env or keyring) — could not infer a single user from "
        f"{path}"
    )


def create_schema(conn: sqlite3.Connection) -> None:
    """Create the ``tasks`` projection schema on any connection.

    Single source of the read-model DDL — used by ``init_db`` (the on-disk
    read-model) and by pure in-memory folds (``tasks.knowledge``)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            identity TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            list TEXT NOT NULL DEFAULT 'inbox',
            due_date TEXT,
            is_today INTEGER DEFAULT 0,
            origin TEXT NOT NULL DEFAULT 'human',
            created_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_user_id ON tasks (user_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_user_list "
        "ON tasks (user_id, list) WHERE completed_at IS NULL"
    )


def init_db() -> None:
    with get_db() as conn:
        create_schema(conn)


# --- projection: fold one event / rebuild the whole ledger ---------------------


def apply(conn: sqlite3.Connection, event: ev.Event) -> None:
    """Fold a single event into the materialised table."""
    if event.type == "asserted":
        p = event.payload
        conn.execute(
            "INSERT OR IGNORE INTO tasks "
            "(identity, user_id, text, list, due_date, is_today, origin, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event.identity,
                int(p["user_id"]),
                str(p["text"]),
                str(p.get("list", "inbox")),
                p.get("due_date"),
                int(p.get("is_today", 0)),
                str(p.get("origin", "human")),
                event.tx_time,
            ),
        )
    elif event.type == "amended":
        fields = {k: v for k, v in event.payload.get("fields", {}).items() if k in _AMENDABLE}
        if fields:
            assignments = ", ".join(f"{col} = ?" for col in fields)
            # Columns are whitelisted against _AMENDABLE above, so the f-string is safe.
            conn.execute(
                f"UPDATE tasks SET {assignments} WHERE identity = ?",
                (*fields.values(), event.identity),
            )
    elif event.type == "disposed":
        if event.reason == "done":
            conn.execute(
                "UPDATE tasks SET completed_at = ?, is_today = 0 WHERE identity = ?",
                (event.tx_time, event.identity),
            )
        else:  # "dropped" (or any other reason) removes the task
            conn.execute("DELETE FROM tasks WHERE identity = ?", (event.identity,))
    elif event.type == "superseded":
        conn.execute("DELETE FROM tasks WHERE identity = ?", (event.identity,))


def rebuild(conn: sqlite3.Connection, events: list[ev.Event]) -> None:
    """Replay the whole ledger from empty — the projection is a pure function of it."""
    conn.execute("DELETE FROM tasks")
    conn.execute("DELETE FROM sqlite_sequence WHERE name = 'tasks'")
    for event in events:
        apply(conn, event)


# --- resolution: map the human-facing id / text back to an assertion -----------


def resolve_by_id(
    conn: sqlite3.Connection, user_id: int, task_id: int, *, active_only: bool = True
) -> sqlite3.Row | None:
    q = "SELECT * FROM tasks WHERE id = ? AND user_id = ?"
    if active_only:
        q += " AND completed_at IS NULL"
    row: sqlite3.Row | None = conn.execute(q, (task_id, user_id)).fetchone()
    return row


def resolve_by_text(conn: sqlite3.Connection, user_id: int, text_match: str) -> list[sqlite3.Row]:
    """Every active task whose text contains the match, in id order. The caller
    surfaces a multi-match as a question — ambiguity is never resolved by an
    arbitrary pick."""
    rows: list[sqlite3.Row] = conn.execute(
        "SELECT * FROM tasks WHERE user_id = ? AND completed_at IS NULL "
        "AND text LIKE ? ORDER BY id",
        (user_id, f"%{text_match}%"),
    ).fetchall()
    return rows


# --- validation + rendering (ported from jarvis/db.py) -------------------------


def parse_due_date(s: str | None) -> str | None:
    from datetime import date

    if not s:
        return None
    try:
        # YYYY-MM-DD and nothing else: fromisoformat also takes "2026-W51-4" and "20261217",
        # and a date stored in those forms would compare wrongly as text (overdue, due today)
        return s if date.fromisoformat(s).isoformat() == s else None
    except (ValueError, TypeError):
        return None


def _format_task(row: sqlite3.Row) -> str:
    parts = [f"[{row['id']}]"]
    if row["is_today"]:
        parts.append("★")
    parts.append(row["text"])
    parts.append(f"#{row['list']}")
    if row["due_date"]:
        parts.append(f"(due {row['due_date']})")
    return " ".join(parts)


def _format_task_list(rows: list[sqlite3.Row], header: str = "") -> str:
    if not rows:
        return f"{header}\nNo tasks." if header else "No tasks."
    lines = [header] if header else []
    for row in rows:
        lines.append(f"  {_format_task(row)}")
    return "\n".join(lines)


# --- read queries (the GTD projection surface) ---------------------------------


def get_tasks(user_id: int, list_name: str | None = None) -> str:
    with get_db() as conn:
        if list_name:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE user_id = ? AND list = ? AND completed_at IS NULL ORDER BY id",
                (user_id, list_name),
            ).fetchall()
            header = f"#{list_name}:"
        else:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE user_id = ? AND completed_at IS NULL ORDER BY list, id",
                (user_id,),
            ).fetchall()
            header = "All tasks:"
    return _format_task_list(rows, header)


def get_today_tasks(user_id: int) -> str:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND is_today = 1 AND completed_at IS NULL ORDER BY list, id",
            (user_id,),
        ).fetchall()
    return _format_task_list(rows, "Today's focus:")


def get_tasks_by_tag(user_id: int, tag: str) -> str:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND completed_at IS NULL AND text LIKE ? ORDER BY list, id",
            (user_id, f"%@{tag}%"),
        ).fetchall()
    return _format_task_list(rows, f"@{tag} tasks:")


def get_tasks_due_today(user_id: int) -> str:
    from datetime import date

    today = date.today().isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND list = 'scheduled' AND due_date = ? "
            "AND completed_at IS NULL ORDER BY id",
            (user_id, today),
        ).fetchall()
    return _format_task_list(rows, "Due today:")


def get_overdue_tasks(user_id: int) -> str:
    from datetime import date

    today = date.today().isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND list = 'scheduled' AND due_date < ? "
            "AND completed_at IS NULL ORDER BY due_date, id",
            (user_id, today),
        ).fetchall()
    return _format_task_list(rows, "Overdue:")


def get_task_counts(user_id: int) -> str:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT list, COUNT(*) as count FROM tasks WHERE user_id = ? AND completed_at IS NULL GROUP BY list",
            (user_id,),
        ).fetchall()
        counts = {row["list"]: row["count"] for row in rows}
        for lst in VALID_LISTS:
            counts.setdefault(lst, 0)
        today_count = conn.execute(
            "SELECT COUNT(*) as count FROM tasks WHERE user_id = ? AND is_today = 1 AND completed_at IS NULL",
            (user_id,),
        ).fetchone()["count"]
        counts["today"] = today_count
    lines = ["Task counts:"]
    for lst in VALID_LISTS:
        lines.append(f"  #{lst}: {counts[lst]}")
    lines.append(f"  ★ today: {counts['today']}")
    return "\n".join(lines)


def get_board(user_id: int) -> dict[str, Any]:
    """The whole active board as raw JSON-able data — the direct-manipulation surface for the
    webapp (``reach.web``). Unlike the ``get_*`` helpers above (which render Telegram strings),
    this returns structured rows so a UI can render buttons and re-fetch after each mutation.

    One query, bucketed in Python: ``{lists: {inbox,next,scheduled,someday: [task,...]}, today:
    [task,...], counts: {list->n, today: n}}`` where ``task`` is
    ``{id, text, list, due_date, is_today: bool, created_at}``. All four ``VALID_LISTS`` keys are
    always present (empty lists render as empty columns); ``is_today`` (stored INT) is coerced to
    a JSON bool."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, text, list, due_date, is_today, created_at FROM tasks "
            "WHERE user_id = ? AND completed_at IS NULL ORDER BY list, id",
            (user_id,),
        ).fetchall()
    lists: dict[str, list[dict[str, Any]]] = {lst: [] for lst in VALID_LISTS}
    today: list[dict[str, Any]] = []
    for row in rows:
        task: dict[str, Any] = {
            "id": row["id"],
            "text": row["text"],
            "list": row["list"],
            "due_date": row["due_date"],
            "is_today": bool(row["is_today"]),
            "created_at": row["created_at"],
        }
        lists.setdefault(task["list"], []).append(task)
        if task["is_today"]:
            today.append(task)
    counts: dict[str, int] = {lst: len(items) for lst, items in lists.items()}
    counts["today"] = len(today)
    return {"lists": lists, "today": today, "counts": counts}


def get_completed_this_week(user_id: int) -> str:
    from datetime import datetime, timedelta

    week_ago = (datetime.now() - timedelta(days=7)).isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND completed_at >= ? ORDER BY completed_at DESC",
            (user_id, week_ago),
        ).fetchall()
    return _format_task_list(rows, "Completed this week:")
