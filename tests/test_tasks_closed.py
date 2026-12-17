"""A closed task list (``TASKS_CLOSED=1``, ``life_agent.tasks.closed``), and ``import-open``.

One test (or one parametrised family) per line of the contract:

- every command that writes a task refuses, says the list has moved, and appends nothing;
- ``mail-to-tasks`` refuses before it does anything;
- the digest never opens the task database: with scans it is the scans line alone, with
  none nothing;
- ``ask`` says the list has moved (its knowledge of the list says so, and re-projects
  when the list closes);
- unset, all is as before;
- ``import-open <file>`` adds open tasks, with their dates, as new ones.

Hermetic: a temp ledger and read-model, a stub inbox, no network.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ask
import mail_to_tasks

from life_agent.reach import digest as reach_digest
from life_agent.reach.web.server import dispatch
from life_agent.tasks import __main__ as tasks_cli
from life_agent.tasks import closed as closed_list
from life_agent.tasks import commands, import_open, knowledge, store
from life_agent.tasks import events as ev

USER = 12345
MOVED = closed_list.MOVED


@pytest.fixture(autouse=True)
def temp_gtd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(commands, "LEDGER_PATH", tmp_path / "events.jsonl")
    store.init_db()
    monkeypatch.setenv("JARVIS_USER_ID", str(USER))


def _close(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TASKS_CLOSED", "1")


def _ledger() -> str:
    return commands.LEDGER_PATH.read_text() if commands.LEDGER_PATH.exists() else ""


def _rows() -> list[tuple[Any, ...]]:
    with store.get_db() as conn:
        return [tuple(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id")]


# --- the switch ---------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "closed"), [
    (None, False), ("", False), ("0", False), (" 0 ", False), ("1", True), (" 1 ", True),
])
def test_the_list_is_closed_by_1_and_open_by_0_or_nothing(
    value: str | None, closed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if value is not None:
        monkeypatch.setenv("TASKS_CLOSED", value)
    assert closed_list.closed() is closed


@pytest.mark.parametrize("value", ["true", "yes", "on", "off", "2", "closed"])
def test_any_other_value_is_refused_loudly_never_read_as_open(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TASKS_CLOSED", value)
    with pytest.raises(closed_list.TasksClosedValueError, match="TASKS_CLOSED"):
        closed_list.closed()
    with pytest.raises(closed_list.TasksClosedValueError):
        commands.add(USER, "A task")
    assert _ledger() == ""


# --- every command that writes a task refuses, says so, and appends nothing ----------------

WRITES: dict[str, Callable[[], str]] = {
    "add": lambda: commands.add(USER, "A new task"),
    "add, named": lambda: commands.add(USER, "A new task", identity="named-1"),
    "complete by id": lambda: commands.complete(USER, 1),
    "complete by text": lambda: commands.complete(USER, text_match="Standing"),
    "delete": lambda: commands.delete(USER, 1),
    "move": lambda: commands.move(USER, 1, "next"),
    "later": lambda: commands.later(USER, 1),
    "mark today": lambda: commands.mark_today(USER, 1),
    "unmark today": lambda: commands.mark_today(USER, 1, is_today=False),
    "clear today": lambda: commands.clear_today(USER),
}


def test_every_write_command_is_in_the_table() -> None:
    """A write command added to tasks.commands without a row here is untested when closed."""
    public = {n for n in vars(commands) if not n.startswith("_")
              and callable(getattr(commands, n))
              and getattr(getattr(commands, n), "__module__", "") == commands.__name__}
    assert public == {"add", "complete", "delete", "move", "later", "mark_today", "clear_today"}


@pytest.mark.parametrize("name", list(WRITES))
def test_a_write_to_a_closed_list_is_refused_and_appends_nothing(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands.add(USER, "Standing task", is_today=True)
    ledger, rows = _ledger(), _rows()
    _close(monkeypatch)
    assert WRITES[name]() == MOVED
    assert _ledger() == ledger
    assert _rows() == rows


@pytest.mark.parametrize("name", list(WRITES))
def test_unset_every_write_command_writes_as_before(name: str) -> None:
    commands.add(USER, "Standing task", is_today=True)
    ledger = _ledger()
    reply = WRITES[name]()
    assert reply != MOVED
    assert _ledger() != ledger  # each of them, on this standing task, appends


# --- mail-to-tasks refuses before it does anything ----------------------------------------


@pytest.mark.parametrize("argv", [[], ["--dry-run"], ["--no-extract", "--no-notify"]])
def test_mail_to_tasks_on_a_closed_list_refuses_before_anything(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def touched(*_: object, **__: object) -> None:
        raise AssertionError("mail-to-tasks did something on a closed list")

    for name in ("_run_extract", "pkm_root", "project_action_items", "_resolve_user_id"):
        monkeypatch.setattr(mail_to_tasks, name, touched)
    monkeypatch.setattr(sys, "argv", ["mail_to_tasks.py", *argv])
    _close(monkeypatch)
    assert mail_to_tasks.main() == 1
    assert MOVED in capsys.readouterr().err
    assert _ledger() == ""


def test_unset_mail_to_tasks_runs_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []

    class Report:
        total_emails = total_items = nonactionable_filtered = filed = 0
        fresh: tuple[object, ...] = ()
        notified = False

    monkeypatch.setattr(mail_to_tasks, "pkm_root", lambda: ran.append("read") or Path("."))
    monkeypatch.setattr(mail_to_tasks, "project_action_items",
                        lambda *_a, **_k: ran.append("project") or Report())
    monkeypatch.setattr(sys, "argv", ["mail_to_tasks.py", "--no-extract"])
    assert mail_to_tasks.main() == 0
    assert ran == ["read", "project"]


# --- the digest: never the task database; the scans line alone, or nothing ----------------


def _write_scans_status(waiting: int) -> None:
    import os

    Path(os.environ["SCANS_REVIEW_STATUS"]).write_text(json.dumps({
        "waiting": waiting, "url": "https://scans.example.test/review",
        "updated": datetime.now(UTC).isoformat(),
    }))


@pytest.fixture()
def no_task_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opening the task database, by any route the digest has, fails the test."""
    def opened(*_: object, **__: object) -> None:
        raise AssertionError("the digest opened the task database on a closed list")

    monkeypatch.setattr(reach_digest, "get_db", opened)
    monkeypatch.setattr(store, "get_db", opened)
    monkeypatch.setattr(sqlite3, "connect", opened)


def _told(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    told: list[str] = []
    monkeypatch.setattr(reach_digest.inbox, "hand_over",
                        lambda text: told.append(text) or (True, "put"))
    return told


@pytest.mark.usefixtures("no_task_database")
def test_a_closed_lists_digest_with_scans_is_the_scans_line_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_scans_status(3)
    told = _told(monkeypatch)
    _close(monkeypatch)
    reach_digest.main()
    assert told == ["PHOTO SCANS: 3 waiting for review at https://scans.example.test/review"]


@pytest.mark.usefixtures("no_task_database")
def test_a_closed_lists_digest_without_scans_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    told = _told(monkeypatch)
    sent: list[str] = []
    monkeypatch.setenv("TELEGRAM_REACH", "on")
    monkeypatch.setattr(reach_digest.telegram, "send_message", lambda _u, t: sent.append(t))
    _close(monkeypatch)
    reach_digest.main()
    assert told == [] and sent == []


@pytest.mark.usefixtures("no_task_database")
def test_a_closed_lists_digest_on_telegram_names_the_owner_without_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_scans_status(1)
    _told(monkeypatch)
    sent: list[tuple[int, str]] = []
    monkeypatch.setenv("TELEGRAM_REACH", "on")
    monkeypatch.setattr(reach_digest.telegram, "send_message",
                        lambda u, t: sent.append((u, t)))
    _close(monkeypatch)
    reach_digest.main()
    assert [u for u, _ in sent] == [USER]
    assert sent[0][1].startswith("PHOTO SCANS: 1 waiting")


def test_unset_the_digest_names_tasks_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    commands.add(USER, "A task for today", is_today=True)
    _write_scans_status(2)
    told = _told(monkeypatch)
    reach_digest.main()
    assert len(told) == 1
    assert "A task for today" in told[0] and "PHOTO SCANS: 2" in told[0]


# --- ask says the list has moved ------------------------------------------------------------


def _seed(ledger: Path) -> None:
    ev.append(ledger, [
        ev.asserted("id-1", {"user_id": USER, "text": "buy milk"}, tx_time="2026-06-01T10:00:00"),
        ev.asserted("id-2", {"user_id": USER, "text": "post the form"},
                    tx_time="2026-06-01T10:01:00"),
        ev.disposed("id-2", reason="done", tx_time="2026-06-02T09:00:00"),
    ])


def test_a_closed_lists_knowledge_says_it_has_moved_and_keeps_its_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger, state = tmp_path / "events.jsonl", tmp_path / "state.md"
    _seed(ledger)
    _close(monkeypatch)
    knowledge.write_state(ledger, state)
    text = state.read_text()
    current = text.split("## Current tasks")[1].split("## History")[0]
    assert current.strip() == MOVED
    assert "(no tasks)" not in text and "buy milk" not in current
    assert "completed: post the form" in text  # the history stays
    assert knowledge.stamped_closed(text)


def test_ask_re_projects_when_the_list_closes_and_when_it_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger, state = tmp_path / "events.jsonl", tmp_path / "state.md"
    monkeypatch.setattr(ask.C, "TASKS_LEDGER", ledger)
    monkeypatch.setattr(ask.C, "TASKS_STATE", state)
    _seed(ledger)
    knowledge.write_state(ledger, state)
    assert ask.gtd_stale() is False
    _close(monkeypatch)
    assert ask.gtd_stale() is True  # the open list's document no longer holds
    knowledge.write_state(ledger, state)
    assert ask.gtd_stale() is False and MOVED in state.read_text()
    monkeypatch.delenv("TASKS_CLOSED")
    assert ask.gtd_stale() is True


def test_unset_the_lists_knowledge_is_byte_for_byte_as_before(tmp_path: Path) -> None:
    ledger, state = tmp_path / "events.jsonl", tmp_path / "state.md"
    _seed(ledger)
    knowledge.write_state(ledger, state)
    text = state.read_text()
    assert not knowledge.stamped_closed(text) and MOVED not in text
    assert text.splitlines()[4].endswith(f"render v{knowledge.RENDER_VERSION}")
    assert "- task 1: buy milk" in text


# --- import-open <file>: open tasks, with their dates, as new ones -------------------------


def _file(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "open.json"
    path.write_text(body)
    return path


ENTRIES = [
    {"text": "Renew the lease", "due_date": "2027-01-31"},
    {"text": "Call the plumber", "list": "next", "is_today": True},
    {"text": "Read the manual"},
    {"text": "Pay the bill", "due_date": "2027-02-01", "list": "inbox"},
]


def _open_rows() -> list[tuple[Any, ...]]:
    with store.get_db() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT text, list, due_date, is_today, origin FROM tasks "
            "WHERE completed_at IS NULL ORDER BY id")]


@pytest.mark.parametrize("shape", ["array", "lines"])
def test_import_open_adds_each_task_with_its_date_as_a_new_one(
    shape: str, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    body = (json.dumps(ENTRIES) if shape == "array"
            else "\n".join(json.dumps(e) for e in ENTRIES) + "\n\n")
    assert tasks_cli.main(["import-open", str(_file(tmp_path, body))]) == 0
    assert _open_rows() == [
        ("Renew the lease", "scheduled", "2027-01-31", 0, "import"),
        ("Call the plumber", "next", None, 1, "import"),
        ("Read the manual", "inbox", None, 0, "import"),
        ("Pay the bill", "inbox", "2027-02-01", 0, "import"),
    ]
    assert "Imported 4 of 4 open task(s); 0 already there." in capsys.readouterr().out


def test_import_open_adds_new_tasks_even_beside_a_closed_one_of_the_same_words(
    tmp_path: Path,
) -> None:
    """The way back: the old list never reopens a closed task, so each comes back new."""
    commands.add(USER, "Renew the lease", due_date="2027-01-31")
    commands.complete(USER, 1)
    assert tasks_cli.main(["import-open", str(_file(tmp_path, json.dumps(ENTRIES[:1])))]) == 0
    assert _open_rows() == [("Renew the lease", "scheduled", "2027-01-31", 0, "import")]
    with store.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2


def test_import_open_twice_adds_each_task_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = _file(tmp_path, json.dumps(ENTRIES[:3]))
    assert tasks_cli.main(["import-open", str(path)]) == 0
    assert tasks_cli.main(["import-open", str(path)]) == 0
    assert len(_open_rows()) == 3
    assert len(_ledger().splitlines()) == 3
    assert "Imported 0 of 3 open task(s); 3 already there." in capsys.readouterr().out


def test_import_open_after_a_run_that_stopped_part_way_adds_each_task_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Killed between the ledger's append and the read-model's write of entry 2: run again,
    and entry 1 is not doubled, entry 2 (in the ledger only) reaches the read-model, and
    entry 3 is added."""
    path = _file(tmp_path, json.dumps(ENTRIES[:3]))
    real_apply, applied = store.apply, []

    def dies_on_the_second(conn: sqlite3.Connection, event: ev.Event) -> None:
        applied.append(event)
        if len(applied) == 2:
            raise KeyboardInterrupt("killed")
        real_apply(conn, event)

    monkeypatch.setattr(store, "apply", dies_on_the_second)
    with pytest.raises(KeyboardInterrupt):
        tasks_cli.main(["import-open", str(path)])
    monkeypatch.setattr(store, "apply", real_apply)
    assert len(_ledger().splitlines()) == 2 and len(_open_rows()) == 1

    assert tasks_cli.main(["import-open", str(path)]) == 0
    assert [row[0] for row in _open_rows()] == [e["text"] for e in ENTRIES[:3]]
    assert len(_ledger().splitlines()) == 3


@pytest.mark.parametrize("odd", ["\u2028", "\u2029", "\u0085", "\x1c", "\x0b", "\x0c"])
def test_import_open_keeps_words_with_line_separators_in_them(
    odd: str, tmp_path: Path,
) -> None:
    text = f"Before{odd}after"
    body = json.dumps({"text": text}, ensure_ascii=False) + "\n"  # the raw character, in JSONL
    assert odd in body or ord(odd) < 0x20  # JSON escapes the control characters
    assert tasks_cli.main(["import-open", str(_file(tmp_path, body))]) == 0
    assert [e.payload["text"] for e in ev.load(commands.LEDGER_PATH)] == [text]
    assert [row[0] for row in _open_rows()] == [text]


def test_import_open_refuses_words_that_cannot_be_written_before_adding_any(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    body = '{"text": "A good task"}\n{"text": "half an emoji \\ud83d"}\n'
    assert tasks_cli.main(["import-open", str(_file(tmp_path, body))]) == 2
    err = capsys.readouterr().err
    assert "entry 2: text cannot be written as UTF-8" in err and "nothing added" in err
    assert _ledger() == "" and _open_rows() == []


@pytest.mark.parametrize("due", ["2026-W51-4", "20261217", "2026-12-17T00:00", "2026-1-7"])
def test_a_due_date_in_any_form_but_yyyy_mm_dd_is_refused(due: str, tmp_path: Path) -> None:
    assert commands.add(USER, "A task", due_date=due).startswith("Invalid date")
    commands.add(USER, "Standing task")
    assert commands.move(USER, 1, "scheduled", due).startswith("Invalid date")
    assert tasks_cli.main(["import-open", str(_file(
        tmp_path, json.dumps({"text": "x", "due_date": due})))]) == 2
    assert [row[2] for row in _open_rows()] == [None]


# --- the board, closed: 409, so the page keeps what he typed ------------------------------


@pytest.mark.parametrize(("path", "body"), [
    ("/api/tasks", {"text": "His words", "list": "inbox"}),
    ("/api/tasks/1/complete", {}),
    ("/api/tasks/1/delete", {}),
    ("/api/tasks/1/today", {"is_today": False}),
    ("/api/tasks/1/move", {"list": "next"}),
    ("/api/tasks/1/due", {"list": "scheduled", "due_date": "2027-01-01"}),
    ("/api/today/clear", {}),
])
def test_the_board_on_a_closed_list_answers_409_and_changes_nothing(
    path: str, body: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands.add(USER, "Standing task", is_today=True)
    ledger = _ledger()
    _close(monkeypatch)
    status, payload = dispatch(USER, "POST", path, json.dumps(body).encode())
    assert (status, payload) == (409, {"error": MOVED})
    assert _ledger() == ledger


def test_the_page_keeps_the_typed_words_when_the_add_is_refused() -> None:
    """The page clears its box only after a 2xx: a 409 throws in api(), mutate() is false."""
    page = (Path(__file__).resolve().parents[1]
            / "src/life_agent/reach/web/index.html").read_text()
    assert "if (!res.ok) throw" in page
    submit = page.split('getElementById("addForm").addEventListener')[1]
    assert submit.index("if (!ok) return;") < submit.index('getElementById("addText").value = ""')


@pytest.mark.parametrize(("entry", "said"), [
    ("[1]", "entry 1: not an object"),
    ('{"text": "x", "title": "x"}', "unknown key(s) title"),
    ('{"text": "  "}', "entry 2: no text"),
    ('{"due_date": "2027-01-31"}', "entry 2: no text"),
    ('{"text": "x", "due_date": "2027-01-31T00:00:00Z"}', "is not YYYY-MM-DD"),
    ('{"text": "x", "due_date": "31/01/2027"}', "is not YYYY-MM-DD"),
    ('{"text": "x", "list": "later"}', "list 'later' is not one of"),
    ('{"text": "x", "is_today": 1}', "is_today 1 is not true or false"),
    ('{"text": "x"', "not JSON"),
])
def test_import_open_refuses_the_whole_file_on_one_bad_entry(
    entry: str, said: str, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    good = json.dumps({"text": "A good task"})
    body = f"{good}\n{entry}\n" if entry.startswith("{") else entry
    assert tasks_cli.main(["import-open", str(_file(tmp_path, body))]) == 2
    err = capsys.readouterr().err
    assert said in err and "nothing added" in err
    assert _ledger() == "" and _open_rows() == []


def test_import_open_names_the_entry_that_is_wrong(tmp_path: Path) -> None:
    body = json.dumps([{"text": "fine"}, {"text": "fine too"}, {"text": "x", "list": "nope"}])
    with pytest.raises(import_open.ImportRefusedError, match="entry 3:"):
        import_open.read_open(_file(tmp_path, body))


def test_import_open_on_a_closed_list_refuses_before_it_reads_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def read(_path: Path) -> list[import_open.OpenTask]:
        raise AssertionError("import-open read the file on a closed list")

    monkeypatch.setattr(import_open, "read_open", read)
    _close(monkeypatch)
    assert tasks_cli.main(["import-open", str(tmp_path / "open.json")]) == 1
    assert MOVED in capsys.readouterr().err
    assert _ledger() == ""


def test_import_open_of_a_missing_file_adds_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert tasks_cli.main(["import-open", str(tmp_path / "absent.json")]) == 2
    assert "nothing added" in capsys.readouterr().err
    assert _ledger() == ""


# --- the re-review: torn lines, doubles, the lock, the page's numbers, ask, old dates ------


def test_an_append_after_a_torn_last_line_starts_a_line_of_its_own(tmp_path: Path) -> None:
    from life_agent.core import jsonl_log

    log = tmp_path / "log.jsonl"
    log.write_text('{"whole": 1}\n{"torn": ')
    jsonl_log.append_line(log, '{"next": 2}')
    assert jsonl_log.read_lines(log) == ['{"whole": 1}', '{"torn": ', '{"next": 2}']


def test_import_open_after_a_torn_last_line_in_the_ledger_loses_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    commands.add(USER, "Standing task")
    with commands.LEDGER_PATH.open("a") as fh:
        fh.write('{"type": "asserted", "identity": "cut sh')  # a write killed part way
    path = _file(tmp_path, json.dumps([{"text": "one"}, {"text": "two"}]))
    assert tasks_cli.main(["import-open", str(path)]) == 0
    assert [row[0] for row in _open_rows()] == ["Standing task", "one", "two"]
    assert [e.payload["text"] for e in ev.load(commands.LEDGER_PATH)] == [
        "Standing task", "one", "two"]


def test_import_open_fails_naming_an_entry_the_rebuild_did_not_bring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The check after the rebuild, alone: with the torn-line guard taken away, "one" joins
    the torn line and is lost, and the run must say so and fail."""
    from life_agent.core import jsonl_log

    monkeypatch.setattr(jsonl_log, "_ends_open", lambda _path: False)
    commands.LEDGER_PATH.write_text('{"type": "asserted", "identity": "cut sh')
    path = _file(tmp_path, json.dumps([{"text": "one"}, {"text": "two"}]))
    assert tasks_cli.main(["import-open", str(path)]) == 3
    captured = capsys.readouterr()
    assert "entry 1 'one'" in captured.err and "entry 2" not in captured.err
    assert "Imported" not in captured.out


def test_import_open_of_an_edited_file_refuses_what_is_open_already(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    first = _file(tmp_path, json.dumps([{"text": "one"},
                                        {"text": "two", "due_date": "2027-01-02"}]))
    assert tasks_cli.main(["import-open", str(first)]) == 0
    capsys.readouterr()
    again = tmp_path / "again.json"
    again.write_text(json.dumps([{"text": "one"}, {"text": "two", "due_date": "2027-01-02"},
                                 {"text": "two!"}]))
    assert tasks_cli.main(["import-open", str(again)]) == 2
    err = capsys.readouterr().err
    assert "entry 1 'one' is open already as [1]" in err
    assert "entry 2 'two' (due 2027-01-02) is open already as [2]" in err
    assert "nothing added" in err and "--even-if-open" in err
    assert len(_open_rows()) == 2

    assert tasks_cli.main(["import-open", "--even-if-open", str(again)]) == 0
    assert len(_open_rows()) == 5


def test_import_open_refuses_nothing_for_a_done_task_or_another_date(tmp_path: Path) -> None:
    commands.add(USER, "one")
    commands.complete(USER, 1)
    commands.add(USER, "two", due_date="2027-01-01")
    path = _file(tmp_path, json.dumps([{"text": "one"}, {"text": "two", "due_date": "2027-01-02"}]))
    assert tasks_cli.main(["import-open", str(path)]) == 0


def test_a_task_the_page_adds_during_the_rebuild_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page adds a task just after the rebuild has read the ledger. It must wait for the
    rebuild's lock, and then be on the list, not wiped by a rebuild from an older read."""
    import threading

    real_load, loads, page = import_open.ev.load, [], []

    def load_then_the_page_adds(ledger: Path) -> list[ev.Event]:
        events = real_load(ledger)
        loads.append(1)
        if len(loads) == 2:  # the rebuild's read
            page.append(threading.Thread(target=commands.add, args=(USER, "From the page")))
            page[0].start()
            page[0].join(timeout=0.5)
        return events

    monkeypatch.setattr(import_open.ev, "load", load_then_the_page_adds)
    path = _file(tmp_path, json.dumps([{"text": "one"}]))
    assert tasks_cli.main(["import-open", "--even-if-open", str(path)]) == 0
    page[0].join(timeout=10)
    assert not page[0].is_alive()
    assert sorted(row[0] for row in _open_rows()) == ["From the page", "one"]


def test_import_open_says_to_reload_the_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert tasks_cli.main(["import-open", str(_file(tmp_path, json.dumps([{"text": "x"}])))]) == 0
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert last.endswith("Task numbers may have changed: reload the task page.")


def test_a_mistyped_switch_makes_ask_say_so_and_answer_as_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    ledger, state = tmp_path / "events.jsonl", tmp_path / "state.md"
    monkeypatch.setattr(ask.C, "TASKS_LEDGER", ledger)
    monkeypatch.setattr(ask.C, "TASKS_STATE", state)
    _seed(ledger)
    knowledge.write_state(ledger, state)
    before = state.read_text()
    monkeypatch.setenv("TASKS_CLOSED", "yes")
    ask.ensure_gtd_fresh()  # never raises
    assert "TASKS_CLOSED='yes'" in capsys.readouterr().out
    assert state.read_text() == before


def test_a_task_with_a_date_stored_in_an_old_form_can_still_change_list() -> None:
    old = ev.asserted("old-1", {"user_id": USER, "text": "Old task", "list": "scheduled",
                                "due_date": "20261217"})
    ev.append(commands.LEDGER_PATH, [old])
    with store.get_db() as conn:
        store.apply(conn, old)
    status, payload = dispatch(USER, "POST", "/api/tasks/1/move",
                               json.dumps({"list": "next", "due_date": "20261217"}).encode())
    assert status == 200, payload
    with store.get_db() as conn:
        assert tuple(conn.execute("SELECT list, due_date FROM tasks").fetchone()) == (
            "next", "20261217")
    assert commands.move(USER, 1, "next", "20261218").startswith("Invalid date")
    assert commands.move(USER, 1, "next", "2026-12-18") == (
        "Moved [1] Old task to #next (due 2026-12-18)")
