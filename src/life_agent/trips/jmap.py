"""The mailbox selection seam: booking mail selected and fetched over JMAP (core/jmap.py).

A producer for trips/mailbox.py: ``select`` (selection -> email ids, newest first),
``fetch_raw`` (id -> RFC 5322 bytes) and ``lookup`` (a forwards.py lookup -> ids). Errors
RAISE (:class:`Error`): a bad selection or an unreachable server invalidates the run, never a
silent empty ingest. Read-only: core/jmap refuses every method that could change mail.

The selection is configured, never a literal (``trips.ingest.select`` in data-sources.yaml):
a list of clauses, ANY of which selects a message; within a clause EVERY key must hold::

    select:
      - inMailbox: Trips              # a mailbox path, names joined by "/"
      - recipient: <ingest-address>   # in To, Cc or Bcc
      - from: <booking-domain>
        subject: <booking-signal>
        after: 2015-01-01             # a date or an RFC 3339 UTC time

Keys: ``from``, ``to``, ``cc``, ``recipient``, ``subject``, ``text``, ``inMailbox``,
``after``, ``before``. Text keys are the server's contains-match (RFC 8621 §4.4.1), not a
regex. An unknown key, an empty clause or an unknown mailbox raises.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from life_agent.core import jmap as _jmap
from life_agent.trips.forwards import Lookup

Error = _jmap.JmapError
Json = dict[str, Any]

_TEXT_KEYS = {"from": "from", "to": "to", "cc": "cc", "subject": "subject", "text": "text"}
_DATE_KEYS = {"after": "after", "before": "before"}
KEYS: frozenset[str] = frozenset({*_TEXT_KEYS, *_DATE_KEYS, "recipient", "inMailbox"})
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UTC_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class SelectionError(ValueError):
    """The configured selection is malformed: fail the run, never select nothing."""


def parse_select(raw: object) -> tuple[Mapping[str, str], ...]:
    """Validate a ``select`` value: one clause (a mapping) or a list of them."""
    clauses = [raw] if isinstance(raw, Mapping) else raw
    if not isinstance(clauses, list) or not clauses:
        raise SelectionError("select must be a mapping or a non-empty list of mappings")
    out: list[Mapping[str, str]] = []
    for i, clause in enumerate(clauses):
        if not isinstance(clause, Mapping) or not clause:
            raise SelectionError(f"select[{i}] must be a non-empty mapping")
        unknown = sorted(set(map(str, clause)) - KEYS)
        if unknown:
            raise SelectionError(f"select[{i}] has unknown key(s) {unknown}; known: {sorted(KEYS)}")
        for k, v in clause.items():
            if not isinstance(v, str) or not v.strip():
                raise SelectionError(f"select[{i}].{k} must be a non-empty string")
        out.append({str(k): str(v) for k, v in clause.items()})
    return tuple(out)


def _utc(value: str, key: str) -> str:
    if _DATE_ONLY.match(value):
        return f"{value}T00:00:00Z"
    if _UTC_TIME.match(value):
        return value
    raise SelectionError(f"{key} must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ, got {value!r}")


def clause_filter(clause: Mapping[str, str], mailbox_ids: Mapping[str, str]) -> Json:
    """One clause -> a JMAP FilterOperator AND of its conditions. ``mailbox_ids`` maps a
    mailbox path to its id; an unknown path raises."""
    conds: list[Json] = []
    for key, value in clause.items():
        if key in _TEXT_KEYS:
            conds.append({_TEXT_KEYS[key]: value})
        elif key in _DATE_KEYS:
            conds.append({_DATE_KEYS[key]: _utc(value, key)})
        elif key == "recipient":
            conds.append({"operator": "OR",
                          "conditions": [{"to": value}, {"cc": value}, {"bcc": value}]})
        elif key == "inMailbox":
            if value not in mailbox_ids:
                raise SelectionError(f"inMailbox {value!r} names no mailbox on the server")
            conds.append({"inMailbox": mailbox_ids[value]})
    return conds[0] if len(conds) == 1 else {"operator": "AND", "conditions": conds}


def selection_filter(clauses: Sequence[Mapping[str, str]],
                     mailbox_ids: Mapping[str, str]) -> Json:
    """The whole selection -> one JMAP filter: an OR of the clauses."""
    parts = [clause_filter(c, mailbox_ids) for c in clauses]
    return parts[0] if len(parts) == 1 else {"operator": "OR", "conditions": parts}


def lookup_filter(lookup: Lookup) -> Json:
    """A forwards.py lookup -> a JMAP filter. A Message-ID is matched in the Message-ID
    header (angle brackets restored); a subject by the server's subject match."""
    kind, value = lookup
    if kind == "message-id":
        return {"header": ["Message-ID", f"<{value}>"]}
    if kind == "subject":
        return {"subject": value}
    raise ValueError(f"unknown lookup kind {kind!r}")


class Producer:
    """The seam mailbox.ingest_query injects: select / fetch_raw / lookup, plus Error."""

    Error = _jmap.JmapError

    def __init__(self, session: _jmap.Session) -> None:
        self._session = session
        self._blobs: dict[str, str] = {}

    def _mailbox_ids(self) -> dict[str, str]:
        return {path: mid for mid, path in self._session.mailbox_paths().items()}

    def select(self, clauses: Sequence[Mapping[str, str]]) -> list[str]:
        """Email ids matching the selection, newest first."""
        needs_mailboxes = any("inMailbox" in c for c in clauses)
        ids = self._mailbox_ids() if needs_mailboxes else {}
        return self._session.query(selection_filter(clauses, ids))

    def lookup(self, lookup: Lookup) -> list[str]:
        return self._session.query(lookup_filter(lookup))

    def fetch_raw(self, email_id: str) -> bytes:
        """Raw RFC 5322 bytes of one email. Raises when the server does not know the id."""
        if email_id not in self._blobs:
            got = self._session.get([email_id], ["id", "blobId"])
            if not got:
                raise Error(f"no email {email_id} on the server")
            self._blobs[email_id] = str(got[0]["blobId"])
        return self._session.download(self._blobs[email_id])


def producer() -> Producer:
    """A live producer over the owner's account (token from env, then keyring)."""
    return Producer(_jmap.open_session())
