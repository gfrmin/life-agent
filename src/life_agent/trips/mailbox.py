"""Mailbox-scale ingest: JMAP selection -> forward resolution -> extract -> observe.

The tier-2 (email-kitinerary) upgrade path. Selection is a list of JMAP filter clauses
(``trips.ingest.select`` in data-sources.yaml, never a literal; trips/jmap.py documents the
shape). A selected forward is resolved to its original and extraction runs on whichever of
{original, forward} yields more — the original is better evidence, so it wins a tie. Every
reservation is observed idempotently (observe dedups on (identity, source_id)), so re-running
a broadened query costs nothing. A failure of the top-level SELECTION search raises (a bad
selection / unreachable server invalidates the whole run); per-message fetch or parse failures are
logged, skipped, and counted, and a per-message forward-resolution failure degrades to the
forward — one bad mail never aborts the batch. A message with no candidate carrying a usable
Date header is likewise logged, skipped, and counted: kitinerary needs a real context date to
resolve partial dates, so we never fabricate one (e.g. via ``datetime.now()``) — a fabricated
context date is worse than no extraction at all. One extraction seam, one write path.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from typing import Any

from life_agent.core import config
from life_agent.trips import commands, forwards
from life_agent.trips import jmap as _jmap
from life_agent.trips.extract import extract as _extract

_log = logging.getLogger(__name__)


class IngestConfigError(RuntimeError):
    """The ingest selection is not configured (data-sources.yaml:trips.ingest.select)."""


@dataclass
class Stats:
    selected: int = 0
    forwards_resolved: int = 0
    messages_with_yield: int = 0
    reservations: int = 0
    errors: int = 0


def configured_selection() -> tuple[Mapping[str, str], ...]:
    """The owner's booking-signal selection from data-sources.yaml. Raises when unset or
    malformed — never a silent empty run. A leftover notmuch ``query`` is refused by name."""
    ds = config.data_sources()
    trips = ds.get("trips") if isinstance(ds, dict) else None
    ingest = trips.get("ingest") if isinstance(trips, dict) else None
    ingest = ingest if isinstance(ingest, dict) else {}
    if "select" not in ingest:
        legacy = " (trips.ingest.query is a notmuch query; mail is read over JMAP now)" \
            if "query" in ingest else ""
        raise IngestConfigError(
            f"no trips.ingest.select in {config.DATA_SOURCES}{legacy}; set it or pass --select"
        )
    try:
        return _jmap.parse_select(ingest["select"])
    except _jmap.SelectionError as exc:
        raise IngestConfigError(f"trips.ingest.select in {config.DATA_SOURCES}: {exc}") from exc


def _parse(raw: bytes) -> EmailMessage:
    msg = message_from_bytes(raw, policy=policy.default)
    assert isinstance(msg, EmailMessage)
    return msg


def _context_date(msg: EmailMessage) -> datetime | None:
    """The email's Date header as a datetime, or None if absent/unparseable. kitinerary needs
    a real context date to resolve partial dates; we never fabricate one (a wrong context date
    is the top source of garbage output), so a date-less message is skipped upstream."""
    raw = msg.get("Date")
    if raw:
        try:
            return parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            pass
    return None


def _message_id(msg: EmailMessage, fallback: str) -> str:
    mid = (msg.get("Message-ID") or "").strip().strip("<>").strip()
    return mid or fallback


def ingest_selection(
    selection: Sequence[Mapping[str, str]],
    *,
    mail: Any = None,
    extract_fn: Callable[[bytes, datetime], list[dict[str, Any]]] = _extract,
    observe_fn: Callable[..., str] = commands.observe,
    limit: int | None = None,
    dry_run: bool = False,
) -> Stats:
    """Ingest every reservation ``selection`` selects. See module docstring for the contract.
    ``mail`` is the producer (trips/jmap.Producer); ``None`` opens the owner's account."""
    mail = _jmap.producer() if mail is None else mail
    stats = Stats()
    ids = mail.select(selection)    # an error propagates: a bad selection invalidates the run
    if limit is not None:
        ids = ids[:limit]
    stats.selected = len(ids)

    for msgid in ids:
        try:
            fwd_raw = mail.fetch_raw(msgid)
            fwd_msg = _parse(fwd_raw)
            candidates: list[tuple[bytes, EmailMessage]] = [(fwd_raw, fwd_msg)]

            # Forward resolution is BEST-EFFORT: a per-message lookup failure (e.g. a
            # rejected lookup, or a server blip mid-scan) must NOT skip an otherwise
            # extractable message, and must never abort the batch.
            try:
                original_id = forwards.resolve_original(
                    dict(fwd_msg.items()), mail.lookup, own_id=msgid)
            except mail.Error:
                original_id = None
            if original_id and original_id != msgid:
                try:
                    orig_raw = mail.fetch_raw(original_id)
                    candidates.insert(0, (orig_raw, _parse(orig_raw)))  # original first (tie->orig)
                    stats.forwards_resolved += 1
                except mail.Error:
                    pass                # original unfetchable (e.g. deleted) -> use the forward

            best: tuple[bytes, EmailMessage, list[dict[str, Any]], datetime | None] = (
                fwd_raw, fwd_msg, [], None,
            )
            dated = 0
            for raw, msg in candidates:
                ctx = _context_date(msg)
                if ctx is None:
                    continue            # never fabricate a context date; skip this candidate
                dated += 1
                found = extract_fn(raw, ctx)
                if len(found) > len(best[2]):
                    best = (raw, msg, found, ctx)
            if dated == 0:              # no candidate carried a usable Date -> can't extract safely
                _log.warning("trips ingest: skipped %s (no usable Date header)", msgid)
                stats.errors += 1
                continue
        except Exception as exc:        # one malformed/unfetchable message never aborts the batch
            _log.warning("trips ingest: skipped %s (%s)", msgid, type(exc).__name__)
            stats.errors += 1
            continue

        best_raw, best_msg, best_yield, best_ctx = best
        if not best_yield:
            continue
        stats.messages_with_yield += 1
        if dry_run:
            stats.reservations += len(best_yield)
            continue

        message_id = _message_id(best_msg, msgid)
        sha = hashlib.sha256(best_raw).hexdigest()
        assert best_ctx is not None     # a non-empty yield came from a dated candidate
        received = best_ctx.isoformat()
        for jsonld in best_yield:
            observe_fn(
                jsonld, fidelity="email-kitinerary", source_id=f"mail:{message_id}",
                received_at=received,
                source_meta={"message_id": message_id, "sha256": sha, "kind": "email"},
            )
            stats.reservations += 1
    return stats
