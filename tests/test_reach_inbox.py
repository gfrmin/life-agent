"""The inbox (reach/inbox.py): the morning list told to the owner's inbox as one tell a
day, never urgent, and nothing handed to the door. Against a stub inbox: no network. Every
address here is a synthetic stand-in (``*.example.test``)."""

from __future__ import annotations

import hashlib
import importlib.util
from datetime import date
from pathlib import Path
from typing import Any

import inbox_protocol
import pytest

from life_agent.reach import digest as reach_digest
from life_agent.reach import inbox
from life_agent.tasks import commands, store

USER = 12345
DAY = date(2026, 1, 2)
# gfrmin/inbox-protocol v1.1.0's src/inbox_protocol.py: the client this repo depends on
CLIENT_SHA256 = "d0a278f390a2f0c504db5f54f1499c2acfcf79497c98b0a8a5f455834f181437"
SRC = Path(__file__).resolve().parents[1] / "src"


class Stub:
    """An inbox that is a dict of items, and a list of what it was asked."""

    def __init__(self, showing: dict[str, str] | None = None) -> None:
        self.items_put: dict[str, dict[str, Any]] = {}
        self.showing = dict(showing or {})
        self.asked: list[tuple[str, str]] = []

    def put(self, name: str, item: Any) -> str:
        self.asked.append(("put", name))
        inbox_protocol.checked(item)  # an item the inbox would refuse fails the test
        self.items_put[name] = dict(item)
        self.showing[name] = "open"
        return "open"

    def items(self) -> dict[str, str]:
        self.asked.append(("items", ""))
        return dict(self.showing)

    def withdraw(self, name: str) -> str | None:
        self.asked.append(("withdraw", name))
        return "withdrawn" if self.showing.pop(name, None) else None


@pytest.fixture(autouse=True)
def temp_gtd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(commands, "LEDGER_PATH", tmp_path / "events.jsonl")
    store.init_db()
    monkeypatch.setenv("JARVIS_USER_ID", str(USER))


def _run_digest(monkeypatch: pytest.MonkeyPatch, stub: Stub) -> None:
    monkeypatch.setattr(inbox, "configured", lambda: stub)
    reach_digest.main()


# --- the client is the pinned one -------------------------------------------------------


def test_the_installed_client_is_the_pinned_file() -> None:
    installed = Path(inbox_protocol.__file__).read_bytes()
    assert hashlib.sha256(installed).hexdigest() == CLIENT_SHA256
    assert inbox_protocol.VERSION == "1.1.0"


# --- one tell, not urgent -----------------------------------------------------------


def test_the_digest_puts_exactly_one_tell(monkeypatch: pytest.MonkeyPatch) -> None:
    commands.add(USER, "A task", is_today=True)
    stub = Stub()
    _run_digest(monkeypatch, stub)
    assert [kind for kind, _ in stub.asked if kind == "put"] == ["put"]
    ((name, item),) = stub.items_put.items()
    assert name.startswith("list.")
    assert item["title"].startswith("Your list for ")
    assert "A task" in item["body"] and "TODAY'S FOCUS:" in item["body"]
    assert "options" not in item  # a tell: nothing to choose


def test_the_tell_is_never_urgent(monkeypatch: pytest.MonkeyPatch) -> None:
    commands.add(USER, "A task", is_today=True)
    stub = Stub()
    _run_digest(monkeypatch, stub)
    ((_, item),) = stub.items_put.items()
    assert inbox_protocol.checked(item).get("urgent", False) is False


def test_the_same_list_again_is_the_same_tell_and_the_earlier_lists_are_withdrawn() -> None:
    stub = Stub({"list.0000000000000000": "open", "other.1": "open"})
    inbox.tell("UP NEXT:\n  [1] x", DAY, stub)
    inbox.tell("UP NEXT:\n  [1] x", DAY, stub)
    assert len(stub.items_put) == 1  # the id is made from the content
    assert stub.showing == {next(iter(stub.items_put)): "open", "other.1": "open"}


def test_a_withdrawal_that_fails_never_fails_the_days_tell() -> None:
    class Flaky(Stub):
        def items(self) -> dict[str, str]:
            raise inbox_protocol.Unwell("status 503")

    told, said = inbox.hand_over("UP NEXT:\n  [1] x", DAY, Flaky())
    assert told and "earlier lists not withdrawn" in said


def test_the_body_is_cut_to_the_protocols_limit() -> None:
    item = inbox.the_list("x‮" * 5000, DAY)  # a direction override is made a space
    checked = inbox_protocol.checked(item)
    assert len(checked["body"]) <= inbox_protocol.LIMITS["body"] and "‮" not in checked["body"]


# --- what fails the run ---------------------------------------------------------------


def test_a_list_the_inbox_did_not_take_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    commands.add(USER, "A task", is_today=True)

    class Down(Stub):
        def put(self, name: str, item: Any) -> str:
            raise inbox_protocol.Unwell("URLError")

    with pytest.raises(SystemExit) as stopped:
        _run_digest(monkeypatch, Down())
    assert stopped.value.code == 1


def test_with_no_inbox_url_nothing_is_sent_and_the_run_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands.add(USER, "A task", is_today=True)
    assert inbox.configured() is None
    with pytest.raises(SystemExit) as stopped:
        reach_digest.main()
    assert stopped.value.code == 1 and inbox.NOT_CONFIGURED in capsys.readouterr().err


def test_inbox_url_without_the_credential_is_said_not_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INBOX_URL", "https://inbox.example.test:6170")
    told, said = inbox.hand_over("x", DAY)
    assert not told and "inbox_token" in said
    (tmp_path / "inbox_token").write_text("a-token\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    box = inbox.configured()
    assert isinstance(box, inbox_protocol.Inbox) and box.token == "a-token"


# --- nothing reaches the door ------------------------------------------------------------


def test_no_code_path_hands_in_to_the_door() -> None:
    assert importlib.util.find_spec("life_agent.reach.door") is None
    assert importlib.util.find_spec("life_agent.reach.words") is None
    marks = ("in.gfrm.door.", '"DOOR_ACCOUNT"', "hand-in")  # the keeper's events and room
    named = [
        f"{path.relative_to(SRC)}: {mark}"
        for path in sorted(SRC.rglob("*.py"))
        for mark in marks
        if mark in path.read_text()
    ]
    assert named == []
    assert "door" not in Path(reach_digest.__file__).read_text().lower()
