"""``import-open``: add open tasks from a file to this list, as new tasks, with their dates.

The way back from a move to another list: this list never reopens a task it closed, so
its open tasks come back as new ones. The file is JSON, either one array of objects or
one object per line, each an open task:

    {"text": "Renew the lease", "due_date": "2027-01-31"}
    {"text": "Call the plumber", "list": "next", "is_today": true}

- ``text``      the task's words; required, not blank.
- ``due_date``  ``YYYY-MM-DD``, or null / absent for none.
- ``list``      one of ``store.VALID_LISTS``; absent: ``scheduled`` when dated, else
                ``inbox``.
- ``is_today``  on today's focus; absent: false.

Lines end at ``\n`` alone, so a task's words may hold U+2028 and the like. Any other key,
a value out of these, or words that cannot be written as UTF-8 (a lone surrogate) refuse
the whole file, naming the entry, and nothing is added.

Each entry's identity is made from the file's bytes and its number in the file
(``origin`` ``import``): new beside every task the list has had, and the same on every run
of the same file. An entry whose identity the ledger already holds is skipped, so a file
imported twice, or again after a run that stopped part way, adds each task once; and the
read-model is rebuilt from the ledger afterwards, so an entry the ledger took but the
read-model never did is there too. The rebuild holds the read-model's write lock from
before it reads the ledger, so a task the page adds meanwhile waits for it and is not lost.
Task numbers can change in a rebuild: an open page is to be reloaded.

An entry not imported yet whose words and date are those of an open task under another
identity (the same list exported again, or the file edited and run again) refuses the
file, naming each, unless ``--even-if-open`` says to import them all the same. After the
rebuild every entry's identity must be in the read-model, or the run fails naming those
that are not. While the list is closed (``tasks.closed``) it refuses before it reads the
file.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from life_agent.tasks import commands, store
from life_agent.tasks import events as ev

KEYS = frozenset({"text", "due_date", "list", "is_today"})
ORIGIN = "import"


class ImportRefusedError(ValueError):
    """The file is not a list of open tasks as the module docstring describes."""


@dataclass(frozen=True)
class OpenTask:
    identity: str
    text: str
    list_name: str
    due_date: str | None
    is_today: bool


def _entries(raw: str) -> list[Any]:
    """The file's entries: one JSON array, or one JSON value per non-blank line."""
    try:
        if raw.lstrip().startswith("["):
            entries = json.loads(raw)
            return entries if isinstance(entries, list) else [entries]
        return [json.loads(line) for line in raw.split("\n") if line.strip()]
    except json.JSONDecodeError as e:
        raise ImportRefusedError(f"not JSON: {e}") from e


def _task(file_sha: str, n: int, entry: Any) -> OpenTask:
    """Entry ``n`` (from 1) as an open task, or refused with what is wrong with it."""
    if not isinstance(entry, dict):
        raise ImportRefusedError(f"entry {n}: not an object")
    if unknown := sorted(set(entry) - KEYS):
        raise ImportRefusedError(f"entry {n}: unknown key(s) {', '.join(unknown)}")
    text = entry.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ImportRefusedError(f"entry {n}: no text")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as e:
        raise ImportRefusedError(f"entry {n}: text cannot be written as UTF-8 ({e.reason})") from e
    due = entry.get("due_date")
    if due is not None and (not isinstance(due, str) or store.parse_due_date(due) != due):
        raise ImportRefusedError(f"entry {n}: due_date {due!r} is not YYYY-MM-DD")
    list_name = entry.get("list", "scheduled" if due else "inbox")
    if list_name not in store.VALID_LISTS:
        raise ImportRefusedError(
            f"entry {n}: list {list_name!r} is not one of {', '.join(store.VALID_LISTS)}")
    is_today = entry.get("is_today", False)
    if not isinstance(is_today, bool):
        raise ImportRefusedError(f"entry {n}: is_today {is_today!r} is not true or false")
    identity = hashlib.sha256(f"{ORIGIN}\x1f{file_sha}\x1f{n}".encode()).hexdigest()
    return OpenTask(identity=identity, text=text.strip(), list_name=list_name, due_date=due,
                    is_today=is_today)


def read_open(path: Path) -> list[OpenTask]:
    """Every task in the file, all checked before any is added."""
    data = path.read_bytes()
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ImportRefusedError(f"not UTF-8: {e}") from e
    sha = hashlib.sha256(data).hexdigest()
    return [_task(sha, n, entry) for n, entry in enumerate(_entries(raw), 1)]


def _entry(t: OpenTask, tasks: list[OpenTask]) -> str:
    due = f" (due {t.due_date})" if t.due_date else ""
    return f"entry {tasks.index(t) + 1} {t.text!r}{due}"


def open_already(tasks: list[OpenTask]) -> list[str]:
    """Each entry not imported yet whose words and date are an open task's under another
    identity, named with that task's number: the file would add it a second time."""
    known = ev.known_identities(ev.load(commands.LEDGER_PATH))
    with store.get_db() as conn:
        return [
            f"{_entry(t, tasks)} is open already as [{row['id']}]"
            for t in tasks if t.identity not in known
            for row in conn.execute(
                "SELECT id FROM tasks WHERE completed_at IS NULL AND text = ? "
                "AND due_date IS ? AND identity != ? ORDER BY id",
                (t.text, t.due_date, t.identity))
        ]


def import_open(tasks: list[OpenTask], user_id: int) -> list[str]:
    """Add each task the ledger does not hold yet, then rebuild the read-model from the
    ledger; the list's answer for each task, in order ("Already imported" when skipped)."""
    known = ev.known_identities(ev.load(commands.LEDGER_PATH))
    replies = [
        f"Already imported: {t.text}" if t.identity in known else
        commands.add(user_id, t.text, list_name=t.list_name, due_date=t.due_date,
                     is_today=t.is_today, identity=t.identity, origin=ORIGIN)
        for t in tasks
    ]
    with store.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")  # the lock first: a write after the read must wait
        store.rebuild(conn, ev.load(commands.LEDGER_PATH))
    return replies


def missing(tasks: list[OpenTask]) -> list[str]:
    """Each entry whose identity the read-model lacks: imported in name only."""
    with store.get_db() as conn:
        there = {str(r[0]) for r in conn.execute("SELECT identity FROM tasks")}
    return [_entry(t, tasks) for t in tasks if t.identity not in there]
