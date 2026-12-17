"""Tests for the reach (`life_agent.reach`): the morning digest and the Telegram pipe.

Hermetic: the digest reads a temp event-sourced store; the Telegram transport is exercised
with a fake ``urlopen`` (no network). No live I/O.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from life_agent.reach import digest as reach_digest
from life_agent.reach import telegram
from life_agent.tasks import commands, store

USER = 12345


@pytest.fixture(autouse=True)
def temp_gtd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(commands, "LEDGER_PATH", tmp_path / "events.jsonl")
    store.init_db()


class _FakeResp:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_: object) -> bool:
        return False


# --- transport (mocked HTTP) --------------------------------------------------


def test_telegram_request_builds_url_and_returns_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telegram, "secret", lambda _name: "TOK")
    captured: dict[str, str] = {}

    def fake_urlopen(req: object, timeout: int = 0) -> _FakeResp:
        captured["url"] = req.full_url  # type: ignore[attr-defined]
        return _FakeResp(json.dumps({"ok": True, "result": [1, 2]}).encode())

    monkeypatch.setattr(telegram, "urlopen", fake_urlopen)
    assert telegram.telegram_request("getUpdates", {"offset": 0}) == [1, 2]
    assert "getUpdates" in captured["url"] and "TOK" in captured["url"]


# --- digest (over the projection) ---------------------------------------------


def test_digest_summarises_today_and_inbox() -> None:
    commands.add(USER, "Inbox thing")
    commands.add(USER, "Focus thing")
    commands.mark_today(USER, 2)
    d = reach_digest.build_digest(USER)
    assert d is not None
    assert "Focus thing" in d
    assert "inbox" in d.lower()


def test_digest_is_none_when_empty() -> None:
    assert reach_digest.build_digest(USER) is None


# --- daily briefing: contract sections, truncation naming, owner targeting ----------


def test_digest_renders_overdue_and_due_today(monkeypatch: pytest.MonkeyPatch) -> None:
    import datetime as _dt

    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    today = _dt.date.today().isoformat()
    commands.add(USER, "File the appeal", list_name="scheduled", due_date=yesterday)
    commands.add(USER, "Pay the deposit", list_name="scheduled", due_date=today)
    out = reach_digest.build_digest(USER)
    assert out is not None
    assert reach_digest.SECTIONS["overdue"] in out and "File the appeal" in out
    assert reach_digest.SECTIONS["due_today"] in out and "Pay the deposit" in out


def test_digest_names_the_up_next_truncation() -> None:
    # invariant 3 (interaction contract): nothing vanishes silently — the sixth and
    # seventh #next tasks are not shown, so the digest must SAY they exist
    for i in range(7):
        commands.add(USER, f"Next thing {i}", list_name="next")
    out = reach_digest.build_digest(USER)
    assert out is not None
    assert "Next thing 4" in out and "Next thing 5" not in out
    assert reach_digest.SECTIONS["next_more"].format(n=2) in out


def test_digest_shows_all_next_without_truncation_line() -> None:
    commands.add(USER, "Only next", list_name="next")
    out = reach_digest.build_digest(USER)
    assert out is not None and "more in #next" not in out


def test_digest_main_targets_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    # the owner convention (JARVIS_USER_ID env/keyring, else the store's sole user) —
    # not a 30-day distinct-user scan
    commands.add(USER, "A task", is_today=True)
    sent: list[tuple[int, str]] = []
    monkeypatch.setenv("TELEGRAM_REACH", "on")
    monkeypatch.setattr(reach_digest.telegram, "send_message",
                        lambda uid, text: sent.append((uid, text)))
    monkeypatch.setenv("JARVIS_USER_ID", str(USER))
    reach_digest.main()
    assert [uid for uid, _ in sent] == [USER]
    assert "A task" in sent[0][1]


def _write_scans_status(waiting: int, *, age_hours: float = 0) -> None:
    import datetime as _dt
    import os

    updated = _dt.datetime.now(_dt.UTC) - _dt.timedelta(hours=age_hours)
    Path(os.environ["SCANS_REVIEW_STATUS"]).write_text(json.dumps(
        {"waiting": waiting, "url": "https://review-box.example.test:8444",
         "updated": updated.isoformat()}))


def test_digest_names_scans_waiting_for_review() -> None:
    _write_scans_status(3)
    out = reach_digest.build_digest(USER)
    # scans alone are reason enough to send a digest, with nothing else to say
    assert out is not None and "3 waiting for review at https://review-box.example.test:8444" in out


def test_digest_is_silent_about_scans_when_none_stale_or_absent() -> None:
    assert reach_digest.build_digest(USER) is None  # no status file (conftest)
    _write_scans_status(0)
    assert reach_digest.build_digest(USER) is None
    _write_scans_status(5, age_hours=72)  # scans-review not running: say nothing stale
    assert reach_digest.build_digest(USER) is None


def test_digest_sections_drift_gate() -> None:
    # every push-mode section in the table renders in a fully-populated digest —
    # the contract's §push enumeration, enforced (its only conformance test)
    import datetime as _dt

    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    today = _dt.date.today().isoformat()
    commands.add(USER, "Focus", is_today=True)
    commands.add(USER, "Late", list_name="scheduled", due_date=yesterday)
    commands.add(USER, "Due", list_name="scheduled", due_date=today)
    for i in range(6):
        commands.add(USER, f"N{i}", list_name="next")
    commands.add(USER, "Inbox thing")
    _write_scans_status(2)
    out = reach_digest.build_digest(USER)
    assert out is not None
    for key, template in reach_digest.SECTIONS.items():
        head = template.split("{")[0].strip()
        assert head and head in out, key


# --- later: off today's focus, list and deadline kept --------------------------------


def _row(task_id: int) -> tuple[str, str | None, int]:
    with store.get_db() as conn:
        r = conn.execute("SELECT list, due_date, is_today FROM tasks WHERE id = ?",
                         (task_id,)).fetchone()
    return (r["list"], r["due_date"], r["is_today"])


def test_later_takes_a_task_off_todays_focus_and_keeps_its_list_and_its_deadline() -> None:
    """The review of #223: a deadline of 12-20 became tomorrow, and a #next task went to
    #scheduled for good and sat in "overdue". Only the focus changes."""
    commands.add(USER, "File the appeal", list_name="scheduled", due_date="2026-12-20",
                 is_today=True)
    commands.add(USER, "Learn Hebrew", list_name="next", is_today=True)
    assert commands.later(USER, 1) == (
        "Later: [1] File the appeal, off today's focus and still #scheduled"
    )
    assert _row(1) == ("scheduled", "2026-12-20", 0)
    assert commands.later(USER, 2) == "Later: [2] Learn Hebrew, off today's focus and still #next"
    assert _row(2) == ("next", None, 0)
    out = reach_digest.build_digest(USER)
    assert out is not None and reach_digest.SECTIONS["focus"] not in out
    assert reach_digest.SECTIONS["next"] in out and "[2] Learn Hebrew" in out


def test_later_of_a_task_not_in_focus_or_done_changes_nothing() -> None:
    commands.add(USER, "Not in focus", list_name="next")
    before = commands.LEDGER_PATH.read_text()
    assert commands.later(USER, 1) == (
        "[1] Not in focus is not on today's focus: nothing to put off."
    )
    assert commands.LEDGER_PATH.read_text() == before  # no event
    assert commands.later(USER, 99) == "Task not found."
    commands.add(USER, "Already done", is_today=True)
    commands.complete(USER, 2)
    assert commands.later(USER, 2) == "Task not found."


# --- the morning report fails loudly (#221) ---------------------------------------


def test_a_morning_report_that_could_not_be_sent_fails_the_run_after_the_inbox(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands.add(USER, "A task", is_today=True)
    monkeypatch.setenv("JARVIS_USER_ID", str(USER))

    def down(_uid: int, _text: str) -> None:
        raise OSError("telegram unreachable")

    told: list[str] = []
    monkeypatch.setenv("TELEGRAM_REACH", "on")
    monkeypatch.setattr(reach_digest.telegram, "send_message", down)
    monkeypatch.setattr(reach_digest.inbox, "hand_over",
                        lambda text: told.append(text) or (True, "put"))
    with pytest.raises(SystemExit) as stopped:
        reach_digest.main()
    assert stopped.value.code == 1
    assert len(told) == 1 and "A task" in told[0]  # the inbox still had its chance
    assert "Failed to send digest" in capsys.readouterr().err


def test_with_telegram_on_an_inbox_the_box_does_not_name_is_no_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands.add(USER, "A task", is_today=True)
    monkeypatch.setenv("JARVIS_USER_ID", str(USER))
    monkeypatch.setenv("TELEGRAM_REACH", "on")
    monkeypatch.setattr(reach_digest.telegram, "send_message", lambda *_: None)
    reach_digest.main()  # returns: no SystemExit, and INBOX_URL is unset (conftest)


# --- Telegram off unless the box says on -------------------------------------------


@pytest.mark.parametrize(("value", "on"), [
    (None, False), ("", False), ("off", False), ("1", False), ("yes", False),
    ("on", True), (" ON ", True),
])
def test_telegram_is_off_unless_the_box_says_on(
    value: str | None, on: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if value is not None:
        monkeypatch.setenv("TELEGRAM_REACH", value)
    assert telegram.enabled() is on
