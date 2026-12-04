"""The task list at doorman (reach/tasks_door.py): what doorman gives this agent, acted on
once and taken; and the morning list posted there. The door here is a fake that keeps
doorman's rules (business-ops jobs/doorman/README.md): an entry comes again until it is
taken, one he took back or reworded is gone, and taking again is a no-op. Every name is a
synthetic stand-in (``*.example.test``)."""

from __future__ import annotations

import functools
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from life_agent.reach import digest, doorman, jarvis, matrix, tasks_door
from life_agent.tasks import commands, store

USER = 12345
DAY = date(2026, 1, 2)


@pytest.fixture(autouse=True)
def temp_gtd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(commands, "LEDGER_PATH", tmp_path / "events.jsonl")
    store.init_db()


class Door:
    """Doorman's inbox and alerts, kept by its rules, and a list of what it was asked."""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.state: dict[str, str] = {}  # open, taken, gone
        self.taken: list[tuple[str, str | None]] = []
        self.alerts: dict[str, str] = {}
        self.withdrawn: list[str] = []
        self.unwell = False

    def his(self, name: str, kind: str, text: str, replaces: str | None = None,
            alert: str | None = None) -> None:
        if replaces:  # new wording: what of the earlier wordings was not taken is gone
            for other, entry in self.entries.items():
                if self.state[other] == "open" and replaces in (other, entry["replaces"]):
                    self.state[other] = "gone"
        self.entries[name] = {"id": name, "kind": kind, "text": text, "alert": alert,
                              "replaces": replaces, "at": len(self.entries)}
        self.state[name] = "open"

    def inbox(self, wait: int = 0) -> list[dict[str, Any]]:
        if self.unwell:
            raise doorman.Unwell("status 503: down")
        return [dict(e) for n, e in self.entries.items() if self.state[n] == "open"]

    def entry(self, name: str) -> dict[str, Any] | None:
        return dict(self.entries[name]) if self.state.get(name) == "open" else None

    def take(self, name: str, text: str | None = None) -> None:
        if self.state.get(name) == "open":
            self.state[name] = "taken"
            self.taken.append((name, text))

    def alert(self, name: str, text: str) -> str:
        if name in self.withdrawn or self.alerts.get(name, text) != text:
            raise doorman.Refused(409, "that id was used before")
        self.alerts[name] = text
        return "queued"

    def withdraw(self, name: str) -> None:
        if name in self.alerts and name not in self.withdrawn:
            self.withdrawn.append(name)


@pytest.fixture
def door() -> Door:
    return Door()


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "kb" / "reach" / "jarvis-doorman.json"


ANSWER = functools.partial(jarvis.doorman_answer, user_id=USER)


def run(door: Door, path: Path, answer: tasks_door.Answer = ANSWER) -> int:
    kept = matrix.load(path)
    return tasks_door.one_pass(door, kept, path, answer, wait=0)  # type: ignore[arg-type]


def open_tasks() -> list[str]:
    with store.get_db() as conn:
        rows = conn.execute(
            "SELECT text FROM tasks WHERE completed_at IS NULL ORDER BY id"
        ).fetchall()
    return [row["text"] for row in rows]


def test_new_text_is_one_task_word_for_word_and_ticked(door: Door, path: Path) -> None:
    door.his("$a", "task", "renew the   domain\nbefore friday")
    assert run(door, path) == 1
    assert open_tasks() == ["renew the domain before friday"]
    assert door.taken == [("$a", None)]  # a tick, and no line that rings


def test_a_task_carries_the_identity_the_old_door_gives_the_same_message(
    door: Door, path: Path
) -> None:
    """Both doors may deliver one message while they stand side by side: one task."""
    jarvis.verbatim_answer("call the bank", USER, matrix.identity_of("$a"))
    door.his("$a", "task", "call the bank")
    run(door, path)
    assert open_tasks() == ["call the bank"]


def test_a_reply_to_the_list_is_done_or_later_and_answered_under_it(
    door: Door, path: Path
) -> None:
    commands.add(USER, "first")
    commands.add(USER, "second")
    door.his("$r", "words", "done 1", alert="T-2026-01-02")
    run(door, path)
    assert open_tasks() == ["second"]
    [(name, said)] = door.taken
    assert name == "$r" and said is not None and "first" in said


def test_any_other_reply_is_told_what_a_reply_takes_and_nothing_is_done(
    door: Door, path: Path
) -> None:
    commands.add(USER, "first")
    door.his("$r", "words", "delete 1", alert="T-2026-01-02")
    run(door, path)
    assert open_tasks() == ["first"]
    assert door.taken == [("$r", jarvis.ONLY_THESE)]


def test_an_emoji_does_nothing_and_shows_nothing(door: Door, path: Path) -> None:
    commands.add(USER, "first")
    door.his("$e", "reaction", "👍", alert="T-2026-01-02")
    called: list[str] = []
    run(door, path, lambda *a: called.append(a[0]) or "")
    assert called == [] and door.taken == [("$e", None)]
    assert open_tasks() == ["first"]


def test_what_he_took_back_before_it_was_read_again_is_not_acted_on(
    door: Door, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    door.his("$a", "task", "gone soon")
    monkeypatch.setattr(door, "entry", lambda name: None)  # 410 at the second look
    assert run(door, path) == 0
    assert open_tasks() == [] and door.taken == []


def test_an_entry_acted_on_and_not_taken_is_only_taken_after_a_crash(
    door: Door, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands.add(USER, "first")
    door.his("$r", "words", "done 1", alert="T-2026-01-02")

    def crash(name: str, text: str | None = None) -> None:
        raise doorman.Unwell("the line dropped")

    monkeypatch.setattr(door, "take", crash)
    with pytest.raises(doorman.Unwell):
        run(door, path)
    assert open_tasks() == []
    monkeypatch.undo()
    asked: list[str] = []
    run(door, path, lambda *a: asked.append(a[0]) or "")
    assert asked == []  # nothing is done twice
    [(name, said)] = door.taken
    assert name == "$r" and said is not None and "first" in said  # the first answer


def test_an_entry_that_cannot_be_acted_on_is_left_and_the_rest_go_on(
    door: Door, path: Path
) -> None:
    door.his("$bad", "task", "poison")
    door.his("$good", "task", "fine")

    def answer(text: str, identity: str, earlier: tuple[str, ...], reply: bool) -> str:
        if text == "poison":
            raise RuntimeError("the store is locked")
        return ANSWER(text, identity, earlier, reply)

    assert run(door, path, answer) == 1
    assert door.taken == [("$good", None)] and door.state["$bad"] == "open"
    assert open_tasks() == ["fine"]
    run(door, path)  # it comes again, and is filed once it can be
    assert open_tasks() == ["fine", "poison"]


def test_new_wording_takes_the_place_of_its_task_however_often_he_rewords(
    door: Door, path: Path
) -> None:
    door.his("$a", "task", "pay him 200")
    run(door, path)
    commands.move(USER, 1, "next")
    door.his("$a2", "task", "pay him 2000", replaces="$a")
    run(door, path)
    door.his("$a3", "task", "pay him 2500", replaces="$a")
    run(door, path)
    assert open_tasks() == ["pay him 2500"]
    with store.get_db() as conn:
        row = conn.execute("SELECT list FROM tasks WHERE text = 'pay him 2500'").fetchone()
    assert row["list"] == "next"  # where he had put it


def test_a_door_that_does_not_answer_stops_the_pass(door: Door, path: Path) -> None:
    door.unwell = True
    with pytest.raises(doorman.Unwell):
        run(door, path)


def test_what_was_done_is_kept_on_the_drive_before_it_is_taken(
    door: Door, path: Path
) -> None:
    door.his("$a", "task", "one")
    run(door, path)
    assert json.loads(path.read_text())["done"] == {"$a": None}


def test_it_is_off_unless_the_box_switches_it_on(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tasks_door.configured() is None
    monkeypatch.setenv("JARVIS_DOORMAN", "on")
    with pytest.raises(SystemExit):
        tasks_door.configured()  # on, and nowhere to ask: said, not guessed
    monkeypatch.setenv("DOORMAN_URL", "https://door.example.test:6170")
    assert tasks_door.configured() is not None


def test_jarvis_listens_at_doorman_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_DOORMAN", "on")
    monkeypatch.setenv("DOORMAN_URL", "https://door.example.test:6170")
    monkeypatch.setattr(jarvis, "_user_id", lambda: USER)
    ran: list[object] = []
    monkeypatch.setattr(tasks_door, "loop", lambda answer: ran.append(answer))
    jarvis.main()
    assert len(ran) == 1


# THE MORNING LIST


def test_the_list_is_the_days_alert_with_what_a_reply_takes(
    door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOORMAN_URL", "https://door.example.test:6170")
    door.alerts["T-2026-01-01"] = "yesterday"
    handed, said = tasks_door.post_list("Good morning!", DAY, door)  # type: ignore[arg-type]
    assert handed, said
    assert door.alerts["T-2026-01-02"] == f"Good morning!\n\n{tasks_door.LIST_HINT}"
    assert door.withdrawn == ["T-2026-01-01"]  # after today's is up, never before


def test_a_second_run_the_same_day_shows_nothing_twice(
    door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOORMAN_URL", "https://door.example.test:6170")
    tasks_door.post_list("Good morning!", DAY, door)  # type: ignore[arg-type]
    handed, said = tasks_door.post_list("Good morning, again", DAY, door)  # type: ignore[arg-type]
    assert handed and "up already" in said
    assert door.alerts["T-2026-01-02"].startswith("Good morning!\n")


@pytest.mark.parametrize("fault", ["unwell", "refused"])
def test_a_list_that_is_not_up_is_a_failed_run(
    door: Door, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setenv("DOORMAN_URL", "https://door.example.test:6170")

    def alert(name: str, text: str) -> str:
        if fault == "unwell":
            raise doorman.Unwell("status 503: down")
        return "refused"

    monkeypatch.setattr(door, "alert", alert)
    handed, said = tasks_door.post_list("Good morning!", DAY, door)  # type: ignore[arg-type]
    assert not handed and said
    assert door.withdrawn == []


def test_earlier_lists_that_cannot_be_taken_down_leave_todays_up(
    door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOORMAN_URL", "https://door.example.test:6170")

    def withdraw(name: str) -> None:
        raise doorman.Unwell("status 503: down")

    monkeypatch.setattr(door, "withdraw", withdraw)
    handed, said = tasks_door.post_list("Good morning!", DAY, door)  # type: ignore[arg-type]
    assert handed and "not all taken down" in said


def test_the_digest_goes_to_doorman_only_when_the_box_switches_it_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[str] = []

    def post(text: str, day: date) -> tuple[bool, str]:
        posted.append(text)
        return True, "up"

    monkeypatch.setattr(tasks_door, "post_list", post)
    monkeypatch.setattr(digest.door, "hand_over", lambda text: (False, "the old door"))
    assert digest.hand_over("list") == (False, "the old door") and posted == []
    monkeypatch.setenv("DIGEST_DOORMAN", "on")
    assert digest.hand_over("list") == (True, "up") and posted == ["list"]



def test_a_task_the_task_list_will_not_file_is_told_why_and_not_ticked(
    door: Door, path: Path
) -> None:
    door.his("$blank", "task", "   ")
    run(door, path)
    assert open_tasks() == []
    [(name, said)] = door.taken
    assert name == "$blank" and said is not None and not said.startswith(tasks_door.FILED)


def test_the_task_lists_words_for_a_filed_task_are_what_it_says_of_one() -> None:
    """FILED is read off what tasks.commands.add says: held to it, both ways in."""
    assert commands.add(USER, "x", identity="door-1").startswith(tasks_door.FILED)
    assert commands.add(USER, "x", identity="door-1").startswith(tasks_door.FILED)


class Stop(BaseException):
    """Out of a loop that would go on for ever."""


def test_a_key_the_keyring_will_not_give_now_is_asked_for_again(
    door: Door, path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """In a thread a SystemExit ends it without a word: it is said, and tried again."""
    monkeypatch.setenv("JARVIS_DOORMAN", "on")
    monkeypatch.setenv("DOORMAN_URL", "https://door.example.test:6170")
    monkeypatch.setenv("JARVIS_DOORMAN_STATE", str(path))
    keys = iter([SystemExit("the keyring is locked"), "the-key"])

    def secret(name: str) -> str:
        key = next(keys)
        if isinstance(key, BaseException):
            raise key
        return key

    def inbox(wait: int = 0) -> list[dict[str, Any]]:
        raise Stop

    monkeypatch.setattr(tasks_door, "secret", secret)
    monkeypatch.setattr(tasks_door.doorman, "Door", lambda url, key, timeout: door)
    monkeypatch.setattr(door, "inbox", inbox)
    slept: list[float] = []
    monkeypatch.setattr(tasks_door.time, "sleep", slept.append)
    with pytest.raises(Stop):  # the second look reached the door
        tasks_door.loop(ANSWER)
    assert slept == [tasks_door.AGAIN_S]
    assert "the keyring is locked" in caplog.text


def test_a_door_named_without_https_is_said_at_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JARVIS_DOORMAN", "on")
    monkeypatch.setenv("DOORMAN_URL", "http://door.example.test:6170")
    with pytest.raises(SystemExit):
        tasks_door.configured()


def test_a_stop_is_no_fault_and_ends_the_reading(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Doorman alone runs in jarvis's main thread, where SIGTERM's handler exits 0: that
    stops jarvis, and is never caught and tried again."""
    monkeypatch.setenv("JARVIS_DOORMAN", "on")
    monkeypatch.setenv("DOORMAN_URL", "https://door.example.test:6170")
    monkeypatch.setenv("JARVIS_DOORMAN_STATE", str(path))

    def stop(*_: object, **__: object) -> int:
        raise SystemExit(0)

    def again(seconds: float) -> None:
        raise Stop  # caught and tried again: the stop was taken for a fault

    monkeypatch.setattr(tasks_door, "one_pass", stop)
    monkeypatch.setattr(tasks_door.time, "sleep", again)
    with pytest.raises(SystemExit) as stopped:
        tasks_door.loop(ANSWER, door=Door())  # type: ignore[arg-type]
    assert stopped.value.code == 0
