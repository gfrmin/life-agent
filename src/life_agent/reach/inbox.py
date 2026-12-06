"""The inbox — where the morning list goes. Outbound only.

The owner's agents reach him through one inbox, an HTTP service that speaks
gfrmin/inbox-protocol; nothing of theirs comes to him as mail. Its client is a dependency
pinned to a tag (``pyproject.toml``), and ``tests/test_reach_inbox.py`` holds the installed
file to its sha256.

The morning list is one tell a day: its title, and the list as its body, each through the
client's ``plain``. It is never urgent: it waits on the inbox page, and only a short list of
things rings his phone. The id is made from the content (the protocol's first rule), so a
run tried again with the same list changes nothing he sees. Once today's list is in, every
earlier list still open is withdrawn: one list at a time. A withdrawal that fails never
fails the day's tell.

Configured entirely by the deploying box; nothing about any inbox is baked in here:

- ``INBOX_URL``   the inbox, ``https://``. Unset: nothing is sent anywhere.
- the token       the systemd credential ``inbox_token``, one line, read from
                  ``$CREDENTIALS_DIRECTORY``: never from the environment or the repo.

``hand_over`` never raises into its caller: it says whether the list went, and what
happened, and the caller decides what a failure means.
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from inbox_protocol import LIMITS, Inbox, Refused, Unwell, ident, plain

CREDENTIAL = "inbox_token"  # the systemd credential's name: the token, one line
PREFIX = "list"  # every morning list's id starts "list."
NOT_CONFIGURED = "no inbox configured"


class Box(Protocol):
    """What of the client's ``Inbox`` the morning list uses."""

    def put(self, name: str, item: Any) -> str: ...
    def items(self) -> dict[str, str]: ...
    def withdraw(self, name: str) -> str | None: ...


def configured() -> Box | None:
    """The inbox this box tells, or None when it names none. INBOX_URL set without the
    credential is a mistake, and raises."""
    url = os.environ.get("INBOX_URL", "").strip()
    if not url:
        return None
    creds = os.environ.get("CREDENTIALS_DIRECTORY", "")
    if not creds:
        raise RuntimeError(f"INBOX_URL is set and the credential {CREDENTIAL} is not given")
    return Inbox(url, (Path(creds) / CREDENTIAL).read_text())  # type: ignore[no-any-return]


def the_list(digest: str, day: date) -> dict[str, Any]:
    """The day's list as a tell: a title, the list as the body, no options, not urgent."""
    return {
        "title": plain(f"Your list for {day.isoformat()}", LIMITS["title"]),
        "body": plain(digest, LIMITS["body"], lines=True),
        "urgent": False,
    }


def tell(digest: str, day: date, inbox: Box) -> str:
    """Put today's list, then withdraw the earlier ones still open. What happened, in one
    line. Raises what the put raises; never what a withdrawal does."""
    item = the_list(digest, day)
    name = ident(PREFIX, item)
    state = inbox.put(name, item)
    said = f"put {name} ({state})"
    gone: list[str] = []
    try:
        earlier = [n for n in inbox.items() if n.startswith(f"{PREFIX}.") and n != name]
        gone = [n for n in earlier if inbox.withdraw(n) is not None]
    except (Unwell, Refused, ValueError) as error:  # never into today's tell
        return f"{said}; earlier lists not withdrawn: {type(error).__name__}: {str(error)[:120]}"
    return f"{said}; withdrew {', '.join(gone)}" if gone else said


def hand_over(digest: str, day: date | None = None, inbox: Box | None = None) -> tuple[bool, str]:
    """Tell the inbox today's list, if this box names one: whether it went, and what
    happened, in one line. Never raises: the caller decides what a failure means."""
    try:
        box = inbox or configured()
        if box is None:
            return False, NOT_CONFIGURED
        return True, tell(digest, day or date.today(), box)
    except (Exception, SystemExit) as error:  # never into the caller
        return False, f"not told: {type(error).__name__}: {str(error)[:200]}"
