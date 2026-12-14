"""core/jmap: the read-only JMAP wire, against a fake server that speaks the protocol."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from life_agent.core import jmap

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jmap_fake import ACCOUNT, FakeServer, session

MAILBOXES = [
    {"id": "mb-in", "name": "Inbox", "parentId": None, "role": "inbox"},
    {"id": "mb-ar", "name": "Archive", "parentId": None, "role": "archive"},
    {"id": "mb-ar19", "name": "2019", "parentId": "mb-ar", "role": None},
    {"id": "mb-git", "name": "git", "parentId": "mb-ar19", "role": None},
]


def _server(n: int = 5) -> FakeServer:
    emails = {f"e{i}": {"blobId": f"b{i}", "mailboxIds": {"mb-in": True},
                        "receivedAt": f"2020-01-0{i + 1}T00:00:00Z"} for i in range(n)}
    return FakeServer(MAILBOXES, emails, {f"b{i}": f"raw {i}".encode() for i in range(n)})


def test_every_write_method_is_refused_before_it_is_sent() -> None:
    for method in ("Email/set", "EmailSubmission/set", "Mailbox/set", "Email/import"):
        with pytest.raises(jmap.JmapError, match="read-only"):
            jmap.request_body([(method, {})])
    server = _server()
    with pytest.raises(jmap.JmapError, match="read-only"):
        session(server).call("Email/set", {"destroy": ["e1"]})
    assert server.calls == []                       # nothing reached the wire


def test_session_reads_the_mail_account_and_endpoints() -> None:
    s = session(_server())
    assert s.account_id == ACCOUNT
    assert s.api_url.endswith("/api/")


def test_session_without_a_mail_account_fails_loudly() -> None:
    class NoMail(FakeServer):
        def get_json(self, url: str) -> dict:
            return {"apiUrl": "x", "downloadUrl": "y", "primaryAccounts": {}}

    with pytest.raises(jmap.JmapError, match="no mail account"):
        jmap.Session.open("u", NoMail([], {}, {}))


def test_mailbox_paths_join_names_from_the_top() -> None:
    assert jmap.mailbox_paths(MAILBOXES) == {
        "mb-in": "Inbox", "mb-ar": "Archive", "mb-ar19": "Archive/2019",
        "mb-git": "Archive/2019/git"}


def test_mailbox_paths_survive_a_cycle_and_a_missing_parent() -> None:
    boxes = [{"id": "a", "name": "A", "parentId": "b"}, {"id": "b", "name": "B", "parentId": "a"},
             {"id": "c", "name": "C", "parentId": "gone"}]
    got = jmap.mailbox_paths(boxes)
    assert got["c"] == "C" and set(got["a"].split("/")) == {"A", "B"}


def test_query_pages_until_the_total_newest_first() -> None:
    server = _server(5)                              # the fake answers 2 ids per page
    ids = session(server).query(None)
    assert ids == ["e4", "e3", "e2", "e1", "e0"]
    assert sum(1 for m, _ in server.calls if m == "Email/query") == 3


def test_query_limit_stops_early() -> None:
    assert session(_server(5)).query(None, limit=3) == ["e4", "e3", "e2"]


def test_method_error_raises_and_cannot_calculate_has_its_own_type() -> None:
    with pytest.raises(jmap.CannotCalculateChangesError):
        jmap.method_results({"methodResponses": [
            ["error", {"type": "cannotCalculateChanges"}, "c0"]]}, 1)
    with pytest.raises(jmap.JmapError, match="invalidArguments"):
        jmap.method_results({"methodResponses": [
            ["error", {"type": "invalidArguments"}, "c0"]]}, 1)
    with pytest.raises(jmap.JmapError, match="noResponse"):
        jmap.method_results({"methodResponses": []}, 1)


def test_changes_folds_created_updated_destroyed() -> None:
    server = _server(3)
    server.bump("e1", "updated")
    server.bump("e9", "created")
    server.bump("e9", "destroyed")                  # created then gone: destroyed only
    ch = session(server).changes("0")
    assert ch.changed == ("e1",)
    assert ch.destroyed == ("e9",)
    assert ch.new_state == "3"


def test_download_fills_the_template_and_refuses_empty() -> None:
    url = jmap.download_url("https://h/d/{accountId}/{blobId}/{name}?type={type}",
                            "a b", "B/1")
    assert url == "https://h/d/a%20b/B%2F1/message.eml?type=message%2Frfc822"
    server = _server(1)
    assert session(server).download("b0") == b"raw 0"
    server.blobs["b0"] = b""
    with pytest.raises(jmap.JmapError, match="no bytes"):
        session(server).download("b0")


def test_transport_never_shows_its_token() -> None:
    t = jmap.Transport("SECRET-TOKEN-VALUE")         # PII-OK: synthetic token
    assert "SECRET" not in repr(t)
