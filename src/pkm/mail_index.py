"""The Message-IDs of the mail a knowledge root already holds, read without writing.

A source is keyed on its bytes (SPEC §2), so the same message staged from two places (the
retired Maildir corpus, whose copies carry mbsync's ``X-TUID`` header and LF line endings,
and a JMAP download, which is CRLF) is two sources. life-agent's mail bridge asks this
module which messages are already here, by the ``message_id`` the email producer records in
each artifact's ``meta.json``, and does not stage them again.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

from pkm.cache import meta_file
from pkm.catalogue import catalogue_path

EMAIL_PRODUCER = "email"


def email_message_ids(root: Path) -> frozenset[str]:
    """Every Message-ID header value, as written, of a successful ``email`` artifact under
    ``root``. A root with no catalogue holds nothing. The catalogue is opened read-only. A
    catalogue row whose ``meta.json`` is missing or unreadable raises (a cache
    inconsistency is never read as "not held")."""
    path = catalogue_path(root)
    if not path.exists():
        return frozenset()
    conn = duckdb.connect(str(path), read_only=True)
    try:
        keys = [str(k) for (k,) in conn.execute(
            "SELECT cache_key FROM artifacts WHERE producer_name = ? AND status = 'success'",
            [EMAIL_PRODUCER],
        ).fetchall()]
    finally:
        conn.close()
    ids: set[str] = set()
    for key in keys:
        meta = json.loads(meta_file(root, key).read_text(encoding="utf-8"))
        value = (meta.get("producer_metadata") or {}).get("message_id")
        if isinstance(value, str) and value.strip():
            ids.add(value)
    return frozenset(ids)
