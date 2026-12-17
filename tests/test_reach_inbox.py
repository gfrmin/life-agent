"""The inbox (reach/inbox.py): the morning line told to the owner's inbox as one tell a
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

TITLE = "Photo scans to review: 2"
# gfrmin/inbox-protocol v1.1.0's src/inbox_protocol.py: the client this repo depends on
CLIENT_SHA256 = "d0a278f390a2f0c504db5f54f1499c2acfcf79497c98b0a8a5f455834f181437"
SRC = Path(__file__).resolve().parents[1] / "src"


class Stub:
    """An inbox as the protocol has it: an id's content never changes (409), a closed id
    stays closed and its state is the answer to a put, and only open or answered items
    are listed. And a list of what it was asked."""

    CLOSED = frozenset({"taken", "seen", "withdrawn", "expired"})

    def __init__(self, showing: dict[str, str] | None = None) -> None:
        self.items_put: dict[str, dict[str, Any]] = {}
        self.state: dict[str, str] = dict(showing or {})
        self.asked: list[tuple[str, str]] = []

    @property
    def showing(self) -> dict[str, str]:
        return {n: st for n, st in self.state.items() if st not in self.CLOSED}

    def put(self, name: str, item: Any) -> str:
        self.asked.append(("put", name))
        sent = inbox_protocol.checked(item)  # an item the inbox would refuse fails the test
        if name in self.items_put and self.items_put[name] != sent:
            raise inbox_protocol.Refused(409, "other content", self.state[name])
        if name not in self.state:
            self.items_put[name], self.state[name] = sent, "open"
        return self.state[name]

    def items(self) -> dict[str, str]:
        self.asked.append(("items", ""))
        return self.showing

    def withdraw(self, name: str) -> str | None:
        self.asked.append(("withdraw", name))
        if name not in self.state:
            return None
        if self.state[name] not in self.CLOSED:
            self.state[name] = "withdrawn"
        return self.state[name]


@pytest.fixture(autouse=True)
def scans_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A day with something to say: the digest's one line."""
    monkeypatch.setattr(reach_digest, "scans_status", lambda: (2, "https://review.example.test"))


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
    stub = Stub()
    _run_digest(monkeypatch, stub)
    assert [kind for kind, _ in stub.asked if kind == "put"] == ["put"]
    ((name, item),) = stub.items_put.items()
    assert name.startswith("scans.")
    assert item["title"].startswith("Photo scans to review: 2 (")  # what it is, not "your list"
    assert item["body"] == "PHOTO SCANS: 2 waiting for review at https://review.example.test"
    assert "options" not in item  # a tell: nothing to choose


def test_the_tell_is_never_urgent(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = Stub()
    _run_digest(monkeypatch, stub)
    ((_, item),) = stub.items_put.items()
    assert inbox_protocol.checked(item).get("urgent", False) is False


def test_the_same_list_again_is_the_same_tell_and_the_earlier_lists_are_withdrawn() -> None:
    stub = Stub({"list.0000000000000000": "open", "scans.0000000000000000": "open",
                 "other.1": "open"})
    inbox.tell("UP NEXT:\n  [1] x", TITLE, stub)
    inbox.tell("UP NEXT:\n  [1] x", TITLE, stub)
    assert len(stub.items_put) == 1  # the id is made from the content
    assert stub.showing == {next(iter(stub.items_put)): "open", "other.1": "open"}


def test_a_same_day_rerun_a_b_a_leaves_one_list_open_and_it_is_a() -> None:
    stub = Stub()
    first, second = "UP NEXT:\n  [1] x", "UP NEXT:\n  [1] x\n  [2] y"
    inbox.tell(first, TITLE, stub)
    inbox.tell(second, TITLE, stub)
    said = inbox.tell(first, TITLE, stub)  # A's first id is spent: withdrawn by B's run
    ((name, state),) = stub.showing.items()
    assert state == "open" and name.endswith("-2") and name in said
    assert "[2] y" not in stub.items_put[name]["body"]
    inbox.tell(first, TITLE, stub)  # and again: the same open list, nothing new
    assert list(stub.showing) == [name] and len(stub.items_put) == 3


def test_a_list_he_has_seen_is_left_seen_and_nothing_withdrawn() -> None:
    stub = Stub()
    inbox.tell("UP NEXT:\n  [1] x", TITLE, stub)
    (seen,) = stub.showing
    stub.state[seen] = "seen"
    stub.state["scans.other"] = "open"
    said = inbox.tell("UP NEXT:\n  [1] x", TITLE, stub)
    assert "seen" in said and stub.showing == {"scans.other": "open"}


def test_a_put_that_leaves_no_list_open_fails_the_tell() -> None:
    class Spent(Stub):
        def put(self, name: str, item: Any) -> str:
            return "withdrawn"

    told, said = inbox.hand_over("UP NEXT:\n  [1] x", TITLE, Spent())
    assert not told and "no list is open" in said


def test_a_withdrawal_that_fails_never_fails_the_days_tell() -> None:
    class Flaky(Stub):
        def items(self) -> dict[str, str]:
            raise inbox_protocol.Unwell("status 503")

    told, said = inbox.hand_over("UP NEXT:\n  [1] x", TITLE, Flaky())
    assert told and "earlier lists not withdrawn" in said


def test_a_direction_override_is_made_a_space() -> None:
    item = inbox.the_list("x\u202e" * 50, TITLE)
    assert "\u202e" not in inbox_protocol.checked(item)["body"]


def test_a_long_list_is_cut_at_a_line_end_and_every_line_left_out_is_counted() -> None:
    overdue = [
        f"  [{n}] an overdue task number {n}, with a longer name (due 2025-12-31)"
        for n in range(1, 61)
    ]
    digest = "\n".join(["OVERDUE:", *overdue])
    body = inbox_protocol.checked(inbox.the_list(digest, TITLE))["body"]
    assert len(body) <= inbox_protocol.LIMITS["body"]
    *kept, last = body.split("\n")
    assert all(line in digest.split("\n") for line in kept)  # whole lines only
    more = int(last.removeprefix("… and ").removesuffix(" more lines"))
    assert more > 0 and len(kept) + more == len(digest.split("\n"))


def test_a_list_that_fits_is_whole() -> None:
    assert inbox.the_list("UP NEXT:\n  [1] x\n", TITLE)["body"] == "UP NEXT:\n  [1] x"


# --- a day with nothing to tell ------------------------------------------------------------


def _day(monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    class Day(date):
        @classmethod
        def today(cls) -> date:  # type: ignore[override]
            return day

    monkeypatch.setattr(reach_digest, "date", Day)


def test_the_same_count_on_the_next_day_is_a_new_tell_and_a_retry_the_same_day_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the day out of the title, the same count gave the same id: once he had marked
    it seen, every later batch of that size was put under the seen id, never shown."""
    stub = Stub()
    _day(monkeypatch, date(2026, 12, 17))
    _run_digest(monkeypatch, stub)
    _run_digest(monkeypatch, stub)  # a retry the same day: the same item
    (first,) = stub.items_put
    stub.state[first] = "seen"
    _day(monkeypatch, date(2026, 12, 18))
    _run_digest(monkeypatch, stub)  # the same count the next day: a new item, shown
    assert len(stub.items_put) == 2
    assert stub.showing == {next(n for n in stub.items_put if n != first): "open"}


def test_a_day_without_scans_withdraws_the_last_old_list_and_puts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last old task list ("Your list for ...") must not wait on his inbox page until a
    day with scans; a scans tell stays while the count is unknown."""
    monkeypatch.setattr(reach_digest, "scans_status", lambda: None)
    stub = Stub({"list.0000000000000000": "open", "list.1111111111111111": "seen",
                 "scans.2222222222222222": "open", "other.1": "open"})
    _run_digest(monkeypatch, stub)
    assert [kind for kind, _ in stub.asked if kind == "put"] == []
    # the old list goes; a seen one stays seen; the scans tell and others' items stay
    assert stub.showing == {"scans.2222222222222222": "open", "other.1": "open"}


def test_a_fresh_zero_withdraws_the_scans_tell_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reach_digest, "scans_status", lambda: (0, "https://review.example.test"))
    stub = Stub({"list.0000000000000000": "open", "scans.2222222222222222": "open",
                 "other.1": "open"})
    _run_digest(monkeypatch, stub)
    assert [kind for kind, _ in stub.asked if kind == "put"] == []
    assert stub.showing == {"other.1": "open"}


def test_a_day_without_scans_and_no_list_open_withdraws_nothing() -> None:
    stub = Stub({"other.1": "open"})
    assert inbox.withdraw_lists(stub, scans=True) == (True, "nothing to tell")
    assert [kind for kind, _ in stub.asked if kind == "withdraw"] == []


def test_a_withdrawal_on_an_empty_day_that_fails_is_said_not_raised() -> None:
    class Down(Stub):
        def items(self) -> dict[str, str]:
            raise inbox_protocol.Unwell("status 503")

    done, said = inbox.withdraw_lists(Down(), scans=True)
    assert not done and "Unwell" in said


# --- what fails the run ---------------------------------------------------------------


def test_a_list_the_inbox_did_not_take_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:

    class Down(Stub):
        def put(self, name: str, item: Any) -> str:
            raise inbox_protocol.Unwell("URLError")

    with pytest.raises(SystemExit) as stopped:
        _run_digest(monkeypatch, Down())
    assert stopped.value.code == 1


def test_with_no_inbox_url_nothing_is_sent_and_the_run_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert inbox.configured() is None
    with pytest.raises(SystemExit) as stopped:
        reach_digest.main()
    assert stopped.value.code == 1 and inbox.NOT_CONFIGURED in capsys.readouterr().err


def test_inbox_url_without_the_credential_is_said_not_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INBOX_URL", "https://inbox.example.test:6170")
    told, said = inbox.hand_over("x", TITLE)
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
