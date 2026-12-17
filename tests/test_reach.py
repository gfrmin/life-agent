"""Tests for the morning digest (`life_agent.reach.digest`): the photo-scans line alone, told
to the inbox, and nothing on a day without one.

Hermetic: the scans status is a temp file (conftest points SCANS_REVIEW_STATUS at it); the
inbox is stubbed. No live I/O.
"""

from __future__ import annotations

import ast
import datetime as _dt
import json
import os
from pathlib import Path

import pytest

from life_agent.reach import digest as reach_digest

URL = "https://review-box.example.test:8444"


def _write_scans_status(waiting: int, *, age_hours: float = 0, **extra: object) -> None:
    updated = _dt.datetime.now(_dt.UTC) - _dt.timedelta(hours=age_hours)
    Path(os.environ["SCANS_REVIEW_STATUS"]).write_text(json.dumps(
        {"waiting": waiting, "url": URL, "updated": updated.isoformat(), **extra}))


def _told(monkeypatch: pytest.MonkeyPatch, result: tuple[bool, str] = (True, "put")) -> list[str]:
    told: list[str] = []
    monkeypatch.setattr(reach_digest.inbox, "hand_over",
                        lambda text, title: told.append(f"{title} | {text}") or result)
    return told


# --- what it says ---------------------------------------------------------------------


def test_the_digest_is_the_scans_line_alone() -> None:
    _write_scans_status(3)
    assert reach_digest.build_digest() == (
        "Photo scans to review: 3", f"PHOTO SCANS: 3 waiting for review at {URL}")


def test_the_digest_is_silent_when_scans_are_none_stale_absent_or_unreadable() -> None:
    assert reach_digest.build_digest() is None  # no status file (conftest)
    _write_scans_status(0)
    assert reach_digest.build_digest() is None
    _write_scans_status(5, age_hours=72)  # scans-review not running: say nothing stale
    assert reach_digest.build_digest() is None
    Path(os.environ["SCANS_REVIEW_STATUS"]).write_text("{not json")
    assert reach_digest.build_digest() is None


def test_unset_scans_status_says_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCANS_REVIEW_STATUS")
    assert reach_digest.build_digest() is None


# --- where it goes ----------------------------------------------------------------------


def test_a_day_without_scans_sends_nothing_and_succeeds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    told = _told(monkeypatch)
    monkeypatch.setattr(reach_digest.inbox, "withdraw_lists", lambda: (True, "nothing to tell"))
    reach_digest.main()  # returns: no SystemExit
    assert told == []
    assert "nothing to tell" in capsys.readouterr().out


def test_a_day_without_scans_and_no_inbox_named_succeeds_and_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    reach_digest.main()  # INBOX_URL unset (conftest): nothing of ours to withdraw
    assert reach_digest.inbox.NOT_CONFIGURED in capsys.readouterr().err


def test_a_day_without_scans_whose_withdrawal_fails_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reach_digest.inbox, "withdraw_lists",
                        lambda: (False, "not withdrawn: Unwell: status 503"))
    with pytest.raises(SystemExit) as stopped:
        reach_digest.main()
    assert stopped.value.code == 1


def test_a_day_with_scans_tells_the_inbox_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    _write_scans_status(2)
    told = _told(monkeypatch)
    reach_digest.main()
    assert told == [f"Photo scans to review: 2 | PHOTO SCANS: 2 waiting for review at {URL}"]


def test_a_line_the_inbox_did_not_take_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _write_scans_status(2)
    _told(monkeypatch, (False, "URLError"))
    with pytest.raises(SystemExit) as stopped:
        reach_digest.main()
    assert stopped.value.code == 1
    assert "URLError" in capsys.readouterr().err


def test_the_title_says_what_it_is_and_never_that_it_is_his_list() -> None:
    _write_scans_status(4)
    digest = reach_digest.build_digest()
    assert digest is not None and digest[0] == "Photo scans to review: 4"
    assert "list" not in digest[0].lower()


# --- nothing of the task list or Telegram is left -------------------------------------


def test_the_digest_reads_no_owner_id_and_imports_no_task_or_telegram_code() -> None:
    source = Path(reach_digest.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    names += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert [n for n in names if "tasks" in n or "telegram" in n] == []
    for gone in ("JARVIS_USER_ID", "TELEGRAM", "TASKS_CLOSED"):
        assert gone not in source
    wrapper = (Path(__file__).resolve().parents[1] / "bin" / "daily-digest").read_text()
    for gone in ("JARVIS_USER_ID", "TELEGRAM", "secret-tool"):
        assert gone not in wrapper
