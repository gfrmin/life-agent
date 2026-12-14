"""Resolve a forwarded booking mail back to the original it forwarded, before extraction.

Resolution doubles corpus yield (39->80
reservations) and is the sole recovery path for pre-2018 history. Pure logic — the lookups
are injected (trips/jmap.py runs them as JMAP Email/query filters), so this is socket-free and
fully unit-tested. Precedence, first that resolves to an existing, different message wins:
X-Forwarded-Message-Id -> In-Reply-To -> last References id -> subject match (prefixes stripped).
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Literal

#: One lookup: a message by its Message-ID (no angle brackets), or by subject text.
Lookup = tuple[Literal["message-id", "subject"], str]

# Forwarding / reply subject prefixes across the clients in a 15-year corpus (en/fr/de/nl...).
_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|fwd?|tr|wg|rv|sv|vs|aw|antw)\s*:\s*)+", re.IGNORECASE
)


def _clean_id(raw: str) -> str:
    """Strip surrounding <> and whitespace from a Message-ID header value."""
    return raw.strip().strip("<>").strip()


def _strip_prefixes(subject: str) -> str:
    return _PREFIX_RE.sub("", subject).strip()


def _references_last(value: str) -> str | None:
    ids = re.findall(r"<[^>]+>", value)
    return _clean_id(ids[-1]) if ids else None


def resolve_original(
    headers: Mapping[str, str],
    lookup: Callable[[Lookup], list[str]],
    *,
    own_id: str | None = None,
) -> str | None:
    """Return the id of the message this forward forwarded, or ``None`` if unresolved.

    ``lookup`` returns the ids of the messages matching one :data:`Lookup` — injected so this
    stays pure. ``own_id`` is the forward's own id in that same id space: it is never returned
    as its 'original' (a subject match finds the forward too).
    """
    h = {k.lower(): v for k, v in headers.items()}

    queries: list[Lookup] = []
    if xfwd := h.get("x-forwarded-message-id"):
        queries.append(("message-id", _clean_id(xfwd)))
    if irt := h.get("in-reply-to"):
        queries.append(("message-id", _clean_id(irt)))
    if (refs := h.get("references")) and (last := _references_last(refs)):
        queries.append(("message-id", last))

    for query in queries:
        for mid in lookup(query):
            if mid and mid != own_id:
                return mid

    subject = h.get("subject")
    if subject:
        stripped = _strip_prefixes(subject)
        # Only search when the subject ACTUALLY carried a forwarding prefix — otherwise a plain
        # booking would trigger a broad subject match against unrelated mail.
        if stripped and stripped != subject.strip():
            for mid in lookup(("subject", stripped)):
                if mid and mid != own_id:
                    return mid
    return None
