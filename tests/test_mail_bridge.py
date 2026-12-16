"""scripts/mail_bridge.py: Fastmail mailboxes staged as .eml over JMAP, incrementally.

Pure planning is tested directly; ``sync`` runs against the fake JMAP server, so the full and
incremental paths, the cannotCalculateChanges resync and the failed-download rule are all
exercised over real request/response bodies with no socket.
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mail_bridge as mb  # noqa: E402
from jmap_fake import FakeServer, session  # noqa: E402

MAILBOXES = [
    {"id": "mb-in", "name": "Inbox", "parentId": None, "role": "inbox"},
    {"id": "mb-sent", "name": "Sent", "parentId": None, "role": "sent"},
    {"id": "mb-ar", "name": "Archive", "parentId": None, "role": "archive"},
    {"id": "mb-git", "name": "git", "parentId": "mb-ar", "role": None},
    {"id": "mb-pers", "name": "personal", "parentId": "mb-ar", "role": None},
]
PATHS = {"mb-in": "Inbox", "mb-sent": "Sent", "mb-ar": "Archive", "mb-git": "Archive/git",
         "mb-pers": "Archive/personal"}


def _email(i: int, *boxes: str) -> dict:
    return {"blobId": f"B{i}", "mailboxIds": dict.fromkeys(boxes, True),
            "receivedAt": f"2020-01-{i + 1:02d}T00:00:00Z"}


def _server() -> FakeServer:
    emails = {"E0": _email(0, "mb-in"), "E1": _email(1, "mb-sent"),
              "E2": _email(2, "mb-git"), "E3": _email(3, "mb-pers"),
              "E4": _email(4, "mb-in", "mb-pers")}
    return FakeServer(MAILBOXES, emails, {f"B{i}": f"raw-{i}".encode() for i in range(5)})


def _tree(staging: Path) -> set[str]:
    return {p.relative_to(staging).as_posix() for p in staging.rglob("*.eml")}


def _quiet(_: str) -> None:
    pass


# --- pure ---------------------------------------------------------------------------- #


def test_select_includes_nested_ignores_case_and_excludes_by_glob() -> None:
    got = mb.select_mailboxes(PATHS, ["INBOX", "archive"], ["Archive/git"])
    assert got == {"mb-ar": "Archive", "mb-pers": "Archive/personal", "mb-in": "Inbox"}


def test_an_include_naming_nothing_fails_loudly() -> None:
    with pytest.raises(mb.SelectionError, match="Trips"):
        mb.select_mailboxes(PATHS, ["Inbox", "Trips"], [])
    with pytest.raises(mb.SelectionError, match="select no mailbox"):
        mb.select_mailboxes(PATHS, ["Inbox"], ["*"])


def test_plan_full_writes_missing_and_removes_unselected() -> None:
    plan = mb.plan_full({("Inbox", "E0"), ("Sent", "E1")}, {("Inbox", "E0"), ("INBOX", "old")})
    assert plan.write == {("Sent", "E1")}
    assert plan.remove == {("INBOX", "old")}


def test_plan_changes_moves_and_destroys() -> None:
    selected = {"mb-in": "Inbox", "mb-sent": "Sent"}
    plan = mb.plan_changes({"E0": ["mb-sent"], "E9": ["mb-git"]}, ["E5"], selected)
    assert plan.write == {("Sent", "E0")}
    assert plan.remove == {("Inbox", "E0"), ("Inbox", "E9"), ("Sent", "E9"),
                           ("Inbox", "E5"), ("Sent", "E5")}


def test_staged_path_refuses_to_leave_the_tree(tmp_path: Path) -> None:
    assert mb.staged_path(tmp_path, ("Archive/git", "E1")) == tmp_path / "Archive/git/E1.eml"
    for bad in [("..", "E1"), ("Inbox/../..", "E1"), ("Inbox", "../E1")]:
        with pytest.raises(mb.SelectionError):
            mb.staged_path(tmp_path, bad)


def test_the_state_file_is_outside_the_tree_pkm_ingests(tmp_path: Path) -> None:
    staging = tmp_path / "mail-staging"
    assert mb.state_path(staging).parent == tmp_path


def test_manifest_with_a_maildir_root_is_refused(tmp_path: Path) -> None:
    m = tmp_path / "mail-corpus.yaml"
    m.write_text("version: 1\nmaildir_root: /data/mail\nstaging_dir: /data/s\n"
                 "include: [INBOX]\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="Maildir is a backup"):
        mb.load_manifest(m)


# --- sync against the fake server ---------------------------------------------------- #


def test_first_run_is_full_and_writes_the_selected_tree(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"
    rep = mb.sync(session(server), staging, ["Inbox", "Archive"], ["Archive/git"], log=_quiet)
    assert rep.mode == "full" and rep.written == 4 and rep.failed == 0 and rep.state_saved
    assert _tree(staging) == {"Inbox/E0.eml", "Inbox/E4.eml", "Archive/personal/E3.eml",
                              "Archive/personal/E4.eml"}
    assert (staging / "Inbox/E0.eml").read_bytes() == b"raw-0"
    assert {m for m, _ in server.calls} <= {"Mailbox/get", "Email/get", "Email/query"}


def test_second_run_uses_changes_and_touches_only_what_changed(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"
    mb.sync(session(server), staging, ["Inbox"], [], log=_quiet)
    server.downloads.clear()
    server.emails["E0"]["mailboxIds"] = {"mb-sent": True}       # moved out of the Inbox
    server.bump("E0", "updated")
    server.emails["E7"] = _email(7, "mb-in")
    server.blobs["B7"] = b"raw-7"
    server.bump("E7", "created")
    server.bump("E4", "destroyed")
    del server.emails["E4"]
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=_quiet)
    assert rep.mode == "changes"
    assert _tree(staging) == {"Inbox/E7.eml"}
    assert server.downloads == ["B7"]                           # nothing else re-fetched
    assert rep.removed == 2 and rep.written == 1


def test_a_quiet_second_run_writes_nothing(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"
    mb.sync(session(server), staging, ["Inbox"], [], log=_quiet)
    server.downloads.clear()
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=_quiet)
    assert rep.mode == "changes" and rep.written == 0 and server.downloads == []


def test_cannot_calculate_changes_falls_back_to_a_full_resync(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"
    mb.sync(session(server), staging, ["Inbox"], [], log=_quiet)
    server.emails["E8"] = _email(8, "mb-in")
    server.blobs["B8"] = b"raw-8"
    server.bump("E8", "created")
    server.expired_before = 10**6                               # every stored state expired
    said: list[str] = []
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=said.append)
    assert rep.mode == "full" and "full resync" in said[0]
    assert _tree(staging) == {"Inbox/E0.eml", "Inbox/E4.eml", "Inbox/E8.eml"}


def test_a_changed_selection_resyncs_in_full_and_cleans_the_old_tree(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"
    mb.sync(session(server), staging, ["Inbox"], [], log=_quiet)
    rep = mb.sync(session(server), staging, ["Sent"], [], log=_quiet)
    assert rep.mode == "full"
    assert _tree(staging) == {"Sent/E1.eml"}


def test_a_leftover_symlink_tree_is_removed_by_a_full_resync(tmp_path: Path) -> None:
    staging = tmp_path / "s"
    (staging / "INBOX").mkdir(parents=True)
    (staging / "INBOX" / "1700000000.M1P1.host:2,S.eml").symlink_to(tmp_path / "gone")
    mb.sync(session(_server()), staging, ["Sent"], [], log=_quiet)
    assert _tree(staging) == {"Sent/E1.eml"}


def test_a_failed_download_does_not_advance_the_state(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"
    server.fail_blobs = {"B4"}
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=_quiet)
    assert rep.failed == 1 and not rep.state_saved
    assert not mb.state_path(staging).exists()
    server.fail_blobs = set()
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=_quiet)
    assert rep.mode == "full" and rep.written == 1 and rep.unchanged == 0 and rep.state_saved


def test_dry_run_counts_and_touches_nothing(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"
    rep = mb.sync(session(server), staging, ["Inbox"], [], dry_run=True, log=_quiet)
    assert rep.written == 2 and not staging.exists() and server.downloads == []


def test_sample_writes_only_a_random_few_and_saves_no_state(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"
    rep = mb.sync(session(server), staging, ["Inbox", "Sent", "Archive"], [], sample=2,
                  rng=random.Random(1), log=_quiet)
    assert rep.written == 2 and len(_tree(staging)) == 2
    assert not rep.state_saved and not mb.state_path(staging).exists()


# --- messages pkm already holds (by Message-ID) -------------------------------------- #


def _with_ids(server: FakeServer) -> FakeServer:
    for i, e in enumerate(sorted(server.emails)):
        server.emails[e]["messageId"] = [f"m{i}@example.org"]
    return server


def test_normalise_message_id_strips_brackets_and_space() -> None:
    assert mb.normalise_message_id("  <abc@example.org>\n") == "abc@example.org"
    assert mb.normalise_message_id("abc@example.org") == "abc@example.org"
    assert mb.normalise_message_id(" <> ") == ""


def test_a_message_pkm_already_holds_is_not_downloaded(tmp_path: Path) -> None:
    server, staging = _with_ids(_server()), tmp_path / "s"
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=_quiet,
                  known_message_ids=frozenset({"m0@example.org"}))    # E0
    assert _tree(staging) == {"Inbox/E4.eml"}
    assert server.downloads == ["B4"]
    assert rep.known == 1 and rep.written == 1 and rep.state_saved
    assert "1 already in pkm" in mb.describe(rep)


def test_a_message_without_a_message_id_is_always_staged(tmp_path: Path) -> None:
    server, staging = _server(), tmp_path / "s"                  # no messageId anywhere
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=_quiet,
                  known_message_ids=frozenset({"m0@example.org", ""}))
    assert _tree(staging) == {"Inbox/E0.eml", "Inbox/E4.eml"} and rep.known == 0


def test_an_incremental_run_skips_known_messages_too(tmp_path: Path) -> None:
    server, staging = _with_ids(_server()), tmp_path / "s"
    known = frozenset({"new@example.org"})
    mb.sync(session(server), staging, ["Inbox"], [], log=_quiet, known_message_ids=known)
    server.downloads.clear()
    server.emails["E7"] = {**_email(7, "mb-in"), "messageId": ["new@example.org"]}
    server.blobs["B7"] = b"raw-7"
    server.bump("E7", "created")
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=_quiet,
                  known_message_ids=known)
    assert rep.mode == "changes" and rep.known == 1 and rep.written == 0
    assert server.downloads == [] and "Inbox/E7.eml" not in _tree(staging)


def test_dry_run_counts_known_messages_without_writing(tmp_path: Path) -> None:
    server, staging = _with_ids(_server()), tmp_path / "s"
    rep = mb.sync(session(server), staging, ["Inbox"], [], log=_quiet, dry_run=True,
                  known_message_ids=frozenset({"m0@example.org"}))
    assert rep.known == 1 and rep.written == 1 and not staging.exists()


def test_held_in_pkm_reads_the_store_the_config_names(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "pkm.yaml"
    cfg.write_text(f"root_dir: {tmp_path / 'store'}\n", encoding="utf-8")
    monkeypatch.setattr(mb, "email_message_ids",
                        lambda root: frozenset({"<a@x>", ""}) if root == tmp_path / "store"
                        else frozenset())
    assert mb.held_in_pkm(cfg, log=_quiet) == frozenset({"a@x"})


def test_held_in_pkm_without_a_pkm_config_skips_nothing(tmp_path: Path) -> None:
    lines: list[str] = []
    assert mb.held_in_pkm(tmp_path / "none.yaml", log=lines.append) == frozenset()
    assert "nothing skipped" in lines[0]
