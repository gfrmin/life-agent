"""The inbox — where the morning digest goes. Outbound only.

The owner's agents reach him through one inbox, an HTTP service that speaks
gfrmin/inbox-protocol; nothing of theirs comes to him as mail. Its client is a dependency
pinned to a tag (``pyproject.toml``), and ``tests/test_reach_inbox.py`` holds the installed
file to its sha256.

The morning digest is one tell a day: a title that says what it is (the caller's, e.g.
"Photo scans to review: 3") through the client's ``plain``, and the digest as its body,
each character the protocol refuses made a space (the client's ``fits``). It is never
urgent: it waits on the inbox page, and only a short list of things rings his phone. A
body longer than the protocol takes is cut at a line end, and the lines left out are
counted ("… and N more lines"): nothing goes without a word.

The id is made from the content (the protocol's first rule), so a run tried again with the
same list changes nothing he sees. A closed id stays closed: when the list's id was
withdrawn by an earlier run (lists A, B, then A again the same day), it is put again under
the next id of that content (``<id>-2``, ``-3``, ...). Once today's list is open, every
other list still open is withdrawn: one list at a time. A list he has marked seen is left
seen, and nothing else is withdrawn. A withdrawal that fails never fails the day's tell.

Configured entirely by the deploying box; nothing about any inbox is baked in here:

- ``INBOX_URL``   the inbox, ``https://``. Unset: nothing is sent anywhere.
- the token       the systemd credential ``inbox_token``, one line, read from
                  ``$CREDENTIALS_DIRECTORY``: never from the environment or the repo.

``hand_over`` never raises into its caller: it says whether the list went, and what
happened, and the caller decides what a failure means.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Protocol

from inbox_protocol import LIMITS, Inbox, Refused, Unwell, fits, ident, plain

CREDENTIAL = "inbox_token"  # the systemd credential's name: the token, one line
PREFIX = "scans"  # every morning tell's id starts "scans."
OLD_PREFIX = "list"  # the old task lists' ids ("Your list for ..."): withdrawn on sight
NOT_CONFIGURED = "no inbox configured"
AGAIN_AT_MOST = 50  # how many ids of one content are tried past a withdrawn one
MORE = "… and {n} more lines"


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


def fitted(text: str, limit: int) -> str:
    """The text as a body: whole lines while they fit, then one line counting the rest.
    Each character the protocol refuses is made a space (the client's ``fits``); a line's
    indent is kept, and the text's end is trimmed."""
    shown = "".join(c if fits(c, lines=True) else " " for c in text.replace("\r", ""))
    lines = [line.rstrip() for line in shown.strip("\n").split("\n")]
    if len("\n".join(lines)) <= limit:
        return "\n".join(lines)
    kept: list[str] = []
    for line in lines:
        tail = MORE.format(n=len(lines) - len(kept) - 1)
        if len("\n".join([*kept, line, tail])) > limit:
            break
        kept.append(line)
    return "\n".join([*kept, MORE.format(n=len(lines) - len(kept))])


def the_list(digest: str, title: str) -> dict[str, Any]:
    """The day's digest as a tell: its title, the digest as the body, no options, not
    urgent."""
    return {
        "title": plain(title, LIMITS["title"]),
        "body": fitted(digest, LIMITS["body"]),
        "urgent": False,
    }


def tell(digest: str, title: str, inbox: Box) -> str:
    """Put today's tell, then withdraw the earlier ones still open (an old task list among
    them). What happened, in one line. Raises what the put raises; never what a withdrawal
    does."""
    item = the_list(digest, title)
    first = ident(PREFIX, item)
    name, state = first, inbox.put(first, item)
    for again in range(2, AGAIN_AT_MOST + 2):
        if state != "withdrawn":
            break
        name = f"{first}-{again}"
        state = inbox.put(name, item)
    said = f"put {name} ({state})"
    if state == "seen":
        return f"{said}: he has seen this list; nothing withdrawn"
    if state not in ("open", "answered"):
        raise RuntimeError(f"{said}: no list is open")
    gone: list[str] = []
    try:
        earlier = [n for n in inbox.items()
                   if n.startswith((f"{PREFIX}.", f"{OLD_PREFIX}.")) and n != name]
        gone = [n for n in earlier if inbox.withdraw(n) is not None]
    except (Unwell, Refused, ValueError) as error:  # never into today's tell
        return f"{said}; earlier lists not withdrawn: {type(error).__name__}: {str(error)[:120]}"
    return f"{said}; withdrew {', '.join(gone)}" if gone else said


def hand_over(digest: str, title: str, inbox: Box | None = None) -> tuple[bool, str]:
    """Tell the inbox today's list, if this box names one: whether it went, and what
    happened, in one line. Never raises: the caller decides what a failure means."""
    try:
        box = inbox or configured()
        if box is None:
            return False, NOT_CONFIGURED
        return True, tell(digest, title, box)
    except (Exception, SystemExit) as error:  # never into the caller
        return False, f"not told: {type(error).__name__}: {str(error)[:200]}"


def withdraw_lists(inbox: Box | None = None, *, scans: bool) -> tuple[bool, str]:
    """On a day with nothing to tell: send nothing, and withdraw every old task list still
    open, so none waits on the inbox page; and the scans tells too only when ``scans`` (the
    caller knows there are none waiting, not merely that it cannot tell). Whether that
    worked, and what happened, in one line. Never raises: the caller decides."""
    prefixes = (f"{OLD_PREFIX}.", f"{PREFIX}.") if scans else (f"{OLD_PREFIX}.",)
    try:
        box = inbox or configured()
        if box is None:
            return False, NOT_CONFIGURED
        still = [n for n in box.items() if n.startswith(prefixes)]
        gone = [n for n in still if box.withdraw(n) is not None]
        return True, f"nothing to tell; withdrew {', '.join(gone)}" if gone else "nothing to tell"
    except (Exception, SystemExit) as error:  # never into the caller
        return False, f"not withdrawn: {type(error).__name__}: {str(error)[:200]}"
