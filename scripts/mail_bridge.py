#!/usr/bin/env python3
"""mail_bridge.py — stage curated Fastmail mailboxes for pkm as ``.eml`` files, over JMAP.

pkm routes by file extension and extracts ``.eml`` via its email producer (SPEC §7.3). This
bridge downloads every message in the curated ``include`` mailboxes over JMAP (read-only:
Mailbox/get, Email/query, Email/get, Email/changes and blob downloads, nothing else) and
writes it to a staging directory as ``<mailbox path>/<email id>.eml``. pkm then ingests the
staging tree with no mail knowledge of its own. The local Maildir is a backup and is never
read here.

**Curation — which mailboxes are worth indexing — lives here, in life-agent, not in pkm.**
``include``/``exclude`` are Fastmail mailbox paths (names joined by ``/``, matched without
regard to case, so the IMAP name ``INBOX`` still names Fastmail's ``Inbox``). Including a
mailbox includes the mailboxes nested under it; ``exclude`` globs drop some of them again.

**Incremental.** The staging dir belongs to the bridge. A state file beside it
(``.<staging name>.jmap-state.json``, outside the tree pkm ingests) records the account, the
selected mailboxes and the Email state of the last complete run; the next run asks the server
for ``Email/changes`` since that state and touches only what changed. A full resync runs
instead on the first run, when the server cannot calculate changes from the stored state, or
when the selected mailboxes changed (a rename, a new nested mailbox, an edited include). A
full resync removes every ``.eml`` under the staging dir that is not a selected message
(symlinks included), so a leftover tree is cleaned rather than mixed in. A run with any
failed download does not advance the state, so the next run retries it.

**Already in pkm.** ``known_message_ids`` names messages pkm already holds (``ingest_sources.py``
reads them from pkm's email artifacts). A message whose Message-ID is in it is not downloaded:
the same message staged again would be a second pkm source, because pkm keys a source on its
bytes, and the bytes differ by copy (the retired Maildir corpus carries mbsync's ``X-TUID``
header and LF line endings; JMAP serves CRLF). A message with no Message-ID is always staged.

The curation manifest is PII-bearing (real mailbox names can reveal personal context) and
therefore lives OUTSIDE this public repo, at ``$LIFE_AGENT_KB/config/mail-corpus.yaml``.
A fake example of the schema is at ``config/mail-corpus.example.yaml``. The same staging is
what ``ingest_sources.py`` runs for a ``kind: jmap`` root of the data-source registry.

Usage (run in any env with PyYAML, e.g. ``uv run --project . python``):
    python scripts/mail_bridge.py [--manifest PATH] [--dry-run]
    python scripts/mail_bridge.py --sample 30 --staging-dir DIR   # a random sample only
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import random
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from life_agent.core import config
from life_agent.core import jmap as _jmap
from pkm.mail_index import email_message_ids

STATE_VERSION = 1
SUFFIX = ".eml"
WORKERS = 4         # concurrent blob downloads; Fastmail allows 10 concurrent requests

Staged = tuple[str, str]  # (mailbox path, email id) <-> <staging>/<path>/<id>.eml


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #


def load_manifest(path: Path) -> dict[str, Any]:
    """Load the curation manifest, failing fast if absent (it holds PII and is
    not in this repo) or malformed — never run on a degraded/empty set."""
    if not path.exists():
        raise SystemExit(
            f"manifest not found: {path}\n"
            "It holds your real mailbox selections and lives in $LIFE_AGENT_KB, "
            "outside this public repo.\n"
            "See config/mail-corpus.example.yaml for the schema."
        )
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise SystemExit(f"manifest {path} must be a mapping with `version: 1`")
    if "maildir_root" in data:
        raise SystemExit(
            f"manifest {path} has `maildir_root`: the Maildir is a backup and is no longer "
            "read. Remove it; `include`/`exclude` now name Fastmail mailboxes (read over JMAP)."
        )
    for key in ("staging_dir", "include"):
        if key not in data:
            raise SystemExit(f"manifest {path} missing required key: {key!r}")
    return data


# --------------------------------------------------------------------------- #
# Pure: selection, planning, state
# --------------------------------------------------------------------------- #


class SelectionError(ValueError):
    """An include names no mailbox, or nothing is selected: fail, never stage an empty set."""


def select_mailboxes(paths: Mapping[str, str], include: Sequence[str],
                     exclude: Sequence[str]) -> dict[str, str]:
    """``{mailbox id: path}`` for the mailboxes at or below each ``include`` path, minus any
    whose path matches an ``exclude`` glob. Matching ignores case. An include that names no
    mailbox raises (a typo must not silently shrink the corpus)."""
    def under(path: str, base: str) -> bool:
        p, b = path.casefold(), base.casefold().strip("/")
        return p == b or p.startswith(b + "/")

    missing = [inc for inc in include if not any(under(p, inc) for p in paths.values())]
    if missing:
        raise SelectionError(f"include names no mailbox on the server: {missing}")
    chosen = {
        mid: p for mid, p in paths.items()
        if any(under(p, inc) for inc in include)
        and not any(fnmatch.fnmatchcase(p.casefold(), pat.casefold()) for pat in exclude)
    }
    if not chosen:
        raise SelectionError("include/exclude select no mailbox")
    return dict(sorted(chosen.items(), key=lambda kv: kv[1]))


def normalise_message_id(raw: str) -> str:
    """A Message-ID as compared here: no surrounding space or angle brackets. pkm records the
    header as written (``<id@host>``); JMAP's ``messageId`` property has no brackets."""
    return raw.strip().strip("<>").strip()


def _message_id(email: Mapping[str, Any]) -> str:
    ids = email.get("messageId") or []
    return normalise_message_id(str(ids[0])) if ids else ""


def staged_path(staging: Path, item: Staged) -> Path:
    """``<staging>/<mailbox path>/<email id>.eml``. A path segment that could leave the
    staging tree (empty, ``.``, ``..``) raises."""
    path, email_id = item
    parts = [] if path == "." else path.split("/")
    if any(p in ("", ".", "..") for p in [*parts, email_id]) or "/" in email_id:
        raise SelectionError(f"refusing to stage {path!r}/{email_id!r}: unsafe path")
    return staging.joinpath(*parts) / f"{email_id}{SUFFIX}"


def state_path(staging: Path) -> Path:
    """The state file sits BESIDE the staging dir, so pkm never ingests it."""
    return staging.parent / f".{staging.name}.jmap-state.json"


@dataclass(frozen=True)
class Plan:
    """What a run does to the staging tree: (path, id) pairs to write and to remove."""

    write: frozenset[Staged] = frozenset()
    remove: frozenset[Staged] = frozenset()


def plan_full(desired: Iterable[Staged], present: Iterable[Staged]) -> Plan:
    """A full resync: write what is selected and absent, remove what is present and not."""
    want, have = frozenset(desired), frozenset(present)
    return Plan(write=want - have, remove=have - want)


def plan_changes(emails: Mapping[str, Iterable[str]], destroyed: Iterable[str],
                 selected: Mapping[str, str]) -> Plan:
    """An incremental run. ``emails`` maps each changed email id to the mailbox ids it is in
    now; ``selected`` maps the selected mailbox ids to their paths. A changed email is
    written into each selected mailbox it is in and removed from each it is not; a destroyed
    one is removed everywhere. Writing an existing file is skipped at execution, so the plan
    may name it (email content is immutable in JMAP)."""
    write: set[Staged] = set()
    remove: set[Staged] = set()
    for email_id, mailbox_ids in emails.items():
        inside = {selected[m] for m in mailbox_ids if m in selected}
        write |= {(p, email_id) for p in inside}
        remove |= {(p, email_id) for p in selected.values() if p not in inside}
    for email_id in destroyed:
        remove |= {(p, email_id) for p in selected.values()}
    return Plan(write=frozenset(write), remove=frozenset(remove))


def state_matches(state: Mapping[str, Any] | None, account_id: str,
                  selected: Mapping[str, str]) -> bool:
    """May this run continue from ``state`` incrementally?"""
    return bool(
        state
        and state.get("version") == STATE_VERSION
        and state.get("accountId") == account_id
        and state.get("mailboxes") == dict(selected)
        and isinstance(state.get("emailState"), str)
    )


# --------------------------------------------------------------------------- #
# Thin I/O
# --------------------------------------------------------------------------- #


def read_state(staging: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(state_path(staging).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_state(staging: Path, state: Mapping[str, Any]) -> None:
    target = state_path(staging)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)


def present_files(staging: Path) -> set[Staged]:
    """Every ``.eml`` under the staging dir (regular file or symlink, dangling or not)."""
    out: set[Staged] = set()
    if not staging.is_dir():
        return out
    for dirpath, _dirs, files in os.walk(staging):
        rel = Path(dirpath).relative_to(staging).as_posix()
        out |= {(rel, f[: -len(SUFFIX)]) for f in files if f.endswith(SUFFIX)}
    return out


def _write_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.part")
    tmp.write_bytes(data)
    tmp.replace(target)


@dataclass
class Report:
    mode: str = ""                 # "full" | "changes"
    selected_mailboxes: int = 0
    written: int = 0
    unchanged: int = 0
    removed: int = 0
    known: int = 0                 # selected but already in pkm (by Message-ID): not staged
    failed: int = 0
    bytes: int = 0
    seconds: float = 0.0
    state_saved: bool = False
    failures: list[str] = field(default_factory=list)


def _desired(session: _jmap.Session, selected: Mapping[str, str]) -> set[Staged]:
    return {(path, email_id)
            for mid, path in selected.items()
            for email_id in session.query({"inMailbox": mid})}


def _execute(session: _jmap.Session, staging: Path, plan: Plan, report: Report,
             *, dry_run: bool, known_message_ids: frozenset[str] = frozenset()) -> None:
    for item in sorted(plan.remove):
        target = staged_path(staging, item)
        if target.is_symlink() or target.exists():
            report.removed += 1
            if not dry_run:
                target.unlink()
    todo = sorted(i for i in plan.write if not staged_path(staging, i).exists())
    report.unchanged += len(plan.write) - len(todo)
    if dry_run and not known_message_ids:
        report.written += len(todo)
        return
    got = {str(e["id"]): e
           for e in session.get(sorted({i for _, i in todo}), ["id", "blobId", "messageId"])}
    held = {i for i, e in got.items() if (m := _message_id(e)) and m in known_message_ids}
    report.known += sum(1 for _, i in todo if i in held)
    todo = [item for item in todo if item[1] not in held]
    if dry_run:
        report.written += len(todo)
        return
    blobs = {i: str(e["blobId"]) for i, e in got.items()}

    def fetch(item: Staged) -> tuple[Staged, bytes | None, str]:
        blob = blobs.get(item[1])
        if blob is None:
            return item, None, "gone from the server"
        try:
            return item, session.download(blob), ""
        except _jmap.JmapError as exc:
            return item, None, str(exc)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for item, data, why in pool.map(fetch, todo):
            if data is None:
                report.failed += 1
                report.failures.append(f"{item[0]}/{item[1]}: {why}")
                continue
            _write_atomic(staged_path(staging, item), data)
            report.written += 1
            report.bytes += len(data)


def sync(session: _jmap.Session, staging: Path, include: Sequence[str],
         exclude: Sequence[str], *, dry_run: bool = False, sample: int | None = None,
         rng: random.Random | None = None,
         log: Callable[[str], None] = print,
         known_message_ids: frozenset[str] = frozenset()) -> Report:
    """Bring ``staging`` in line with the selected mailboxes. ``sample`` writes only that many
    randomly chosen messages of a full plan, removes nothing and saves no state (a look at
    the output before a full run). ``known_message_ids`` (normalised) are messages pkm already
    holds; they are not staged."""
    t0 = time.monotonic()
    report = Report()
    selected = select_mailboxes(session.mailbox_paths(), include, exclude)
    report.selected_mailboxes = len(selected)
    state = read_state(staging)
    plan: Plan | None = None
    new_state = ""

    if sample is None and state is not None and state_matches(state, session.account_id,
                                                              selected):
        try:
            ch = session.changes(str(state["emailState"]))
            boxes = {str(e["id"]): list((e.get("mailboxIds") or {}).keys())
                     for e in session.get(list(ch.changed), ["id", "mailboxIds"])}
            # a changed id that Email/get no longer returns was destroyed in between
            gone = [*ch.destroyed, *(i for i in ch.changed if i not in boxes)]
            plan, new_state, report.mode = plan_changes(boxes, gone, selected), ch.new_state, \
                "changes"
        except _jmap.CannotCalculateChangesError:
            log("  server cannot calculate changes from the stored state: full resync")

    if plan is None:
        new_state = session.email_state()  # read BEFORE listing: changes meanwhile replay next run
        plan = plan_full(_desired(session, selected), present_files(staging))
        report.mode = "full"

    if sample is not None:
        pool = sorted(plan.write)
        chosen = (rng or random.Random()).sample(pool, min(sample, len(pool)))
        plan = Plan(write=frozenset(chosen))
        log(f"  sampling {len(chosen)} of {len(pool)} message(s) a full run would write")

    _execute(session, staging, plan, report, dry_run=dry_run,
             known_message_ids=known_message_ids)
    if not dry_run and sample is None and report.failed == 0:
        write_state(staging, {"version": STATE_VERSION, "accountId": session.account_id,
                              "mailboxes": selected, "emailState": new_state})
        report.state_saved = True
    report.seconds = time.monotonic() - t0
    return report


def describe(report: Report, *, dry_run: bool = False) -> str:
    per = (report.seconds / report.written) if report.written else 0.0
    verb = "would write" if dry_run else "written"
    return (f"{report.mode}: {report.selected_mailboxes} mailbox(es), +{report.written} {verb}"
            f" ({report.bytes / 1e6:.1f} MB), {report.unchanged} unchanged, "
            f"-{report.removed} removed, {report.known} already in pkm, "
            f"{report.failed} failed, {report.seconds:.1f}s "
            f"({per:.2f}s/message), state {'saved' if report.state_saved else 'not saved'}")


def held_ids(pkm_root: Path) -> frozenset[str]:
    """The normalised Message-IDs of the mail the pkm store at ``pkm_root`` already holds."""
    return frozenset(m for m in map(normalise_message_id, email_message_ids(pkm_root)) if m)


def held_in_pkm(pkm_config: Path, log: Callable[[str], None] = print) -> frozenset[str]:
    """The normalised Message-IDs the pkm store named by ``pkm_config`` already holds. No
    pkm config means no store, so nothing is skipped (and that is said)."""
    if not pkm_config.exists():
        log(f"no pkm config at {pkm_config}: no store to compare against, nothing skipped")
        return frozenset()
    root = (yaml.safe_load(pkm_config.read_text(encoding="utf-8")) or {}).get("root_dir")
    if not isinstance(root, str):
        raise SystemExit(f"error: pkm config {pkm_config} has no string root_dir")
    held = held_ids(Path(root).expanduser())
    log(f"pkm already holds {len(held)} message(s) by Message-ID; they are not staged")
    return held


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--manifest", type=Path, default=config.KB / "config/mail-corpus.yaml",
        help="curation manifest (default: $LIFE_AGENT_KB/config/mail-corpus.yaml)",
    )
    ap.add_argument("--staging-dir", type=Path, default=None,
                    help="override the manifest's staging_dir (e.g. for --sample)")
    ap.add_argument("--dry-run", action="store_true", help="report, don't touch the fs")
    ap.add_argument("--sample", type=int, default=None,
                    help="write only N random messages; remove nothing, save no state")
    ap.add_argument("--seed", type=int, default=None, help="seed for --sample")
    ap.add_argument("--pkm-config", type=Path, default=config.PKM_CONFIG,
                    help="pkm config whose store's mail is not staged again "
                         "(default: $PKM_CONFIG)")
    args = ap.parse_args()

    m = load_manifest(args.manifest)
    staging = (args.staging_dir or Path(m["staging_dir"])).expanduser()
    include = list(m["include"])
    exclude = list(m.get("exclude") or [])

    suffix = " (DRY RUN)" if args.dry_run else ""
    print(f"manifest:    {args.manifest}")
    print(f"staging_dir: {staging}{suffix}")
    print(f"include={include} exclude={exclude}")
    try:
        report = sync(_jmap.open_session(), staging, include, exclude, dry_run=args.dry_run,
                      sample=args.sample, rng=random.Random(args.seed),
                      known_message_ids=held_in_pkm(args.pkm_config))
    except (_jmap.JmapError, SelectionError) as exc:
        raise SystemExit(f"error: {exc}") from exc
    print(describe(report, dry_run=args.dry_run))
    for line in report.failures[:20]:
        print(f"  ! {line}")

    print("\nRegister the staging tree with pkm (separate step), e.g.:")
    print(
        f"  version: 1\n  sources:\n    - path: {str(staging)!r}\n"
        f"      recursive: true\n      tags: [email]"
    )
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
