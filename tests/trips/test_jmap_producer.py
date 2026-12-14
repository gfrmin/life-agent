"""trips/jmap: the selection config -> JMAP filter translation, and the producer seam."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from life_agent.core.jmap import JmapError
from life_agent.trips import jmap as tj

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jmap_fake import FakeServer, session

ADDR = "ingest@example.com"
BOXES = {"Trips": "mb-trips", "Archive/2019": "mb-19"}


# --- the translation (pure) ------------------------------------------------------------ #


def test_recipient_is_to_cc_or_bcc_as_notmuch_to_was() -> None:
    # notmuch's `to:` matched every recipient header; the selection keeps that meaning.
    assert tj.selection_filter(tj.parse_select({"recipient": ADDR}), {}) == {
        "operator": "OR", "conditions": [{"to": ADDR}, {"cc": ADDR}, {"bcc": ADDR}]}


def test_to_is_the_to_header_only() -> None:
    assert tj.selection_filter(tj.parse_select([{"to": ADDR}]), {}) == {"to": ADDR}


def test_clauses_or_together_and_keys_within_a_clause_and() -> None:
    sel = tj.parse_select([{"inMailbox": "Trips"},
                           {"from": "airline.example", "subject": "itinerary",
                            "after": "2015-01-01"}])
    assert tj.selection_filter(sel, BOXES) == {"operator": "OR", "conditions": [
        {"inMailbox": "mb-trips"},
        {"operator": "AND", "conditions": [
            {"from": "airline.example"}, {"subject": "itinerary"},
            {"after": "2015-01-01T00:00:00Z"}]}]}


def test_nested_mailbox_is_named_by_its_path() -> None:
    assert tj.clause_filter({"inMailbox": "Archive/2019"}, BOXES) == {"inMailbox": "mb-19"}


@pytest.mark.parametrize("raw, match", [
    ([], "non-empty"),
    ("to:x", "non-empty"),                         # a notmuch string is not a selection
    ([{}], "non-empty mapping"),
    ([{"folder": "Trips"}], "unknown key"),
    ([{"subject": ""}], "non-empty string"),
    ([{"subject": 3}], "non-empty string"),
])
def test_malformed_selection_raises(raw: object, match: str) -> None:
    with pytest.raises(tj.SelectionError, match=match):
        tj.parse_select(raw)


def test_unknown_mailbox_and_bad_date_raise() -> None:
    with pytest.raises(tj.SelectionError, match="names no mailbox"):
        tj.clause_filter({"inMailbox": "Nope"}, BOXES)
    with pytest.raises(tj.SelectionError, match="YYYY-MM-DD"):
        tj.clause_filter({"after": "last tuesday"}, BOXES)


def test_lookup_filters() -> None:
    assert tj.lookup_filter(("message-id", "orig@x")) == {"header": ["Message-ID", "<orig@x>"]}
    assert tj.lookup_filter(("subject", "Your booking")) == {"subject": "Your booking"}


# --- the producer against a fake server ------------------------------------------------- #


def _server() -> FakeServer:
    mailboxes = [{"id": "mb-trips", "name": "Trips", "parentId": None},
                 {"id": "mb-in", "name": "Inbox", "parentId": None}]
    emails = {
        "E1": {"blobId": "B1", "mailboxIds": {"mb-trips": True}, "subject": "Booking",
               "to": ADDR, "receivedAt": "2019-08-01T00:00:00Z",
               "headers": {"Message-ID": "<orig@x>"}},
        "E2": {"blobId": "B2", "mailboxIds": {"mb-in": True}, "subject": "Fwd: Booking",
               "cc": ADDR, "receivedAt": "2019-08-02T00:00:00Z",
               "headers": {"Message-ID": "<fwd@x>"}},
        "E3": {"blobId": "B3", "mailboxIds": {"mb-in": True}, "subject": "Lunch",
               "receivedAt": "2019-08-03T00:00:00Z", "headers": {"Message-ID": "<l@x>"}},
    }
    return FakeServer(mailboxes, emails, {"B1": b"orig", "B2": b"fwd", "B3": b"lunch"})


def test_producer_selects_fetches_and_looks_up() -> None:
    p = tj.Producer(session(_server()))
    assert p.select(tj.parse_select({"recipient": ADDR})) == ["E2", "E1"]   # newest first
    assert p.select(tj.parse_select({"inMailbox": "Trips"})) == ["E1"]
    assert p.fetch_raw("E2") == b"fwd"
    assert p.lookup(("message-id", "orig@x")) == ["E1"]
    assert p.lookup(("subject", "Booking")) == ["E2", "E1"]


def test_fetching_an_unknown_id_raises_the_producer_error() -> None:
    p = tj.Producer(session(_server()))
    with pytest.raises(p.Error):
        p.fetch_raw("nope")
    assert p.Error is JmapError
