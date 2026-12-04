"""An agent's side of doorman: five calls, and nothing else (jobs/doorman/README.md says what
each means). Copied by whoever needs it; standard library only; it keeps nothing.

    door = Door("https://<the box>:6170", token)
    door.alert("B-1", "a find")          # raised: it rings. The same again is a no-op.
    for entry in door.inbox(wait=50):    # what he wrote to this agent and it has not taken
        if door.entry(entry["id"]):      # it still stands: act now, and write its id down
            door.take(entry["id"], "Noted.")   # with no text: a tick

An entry comes again until it is taken, so acting is by its id: acted on already, it is only
taken. `Unwell` is try again later; `Refused` is never, and says why. Two answers of alert()
an agent must handle: "refused" (the door took it and the room never will: it is never shown)
and Refused 409 (the id was used before, with other words or taken down: use another).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

TEXT_CHARS, TEXT_BYTES = 16_000, 32_000
ANSWER_CHARS, ANSWER_BYTES = 2_000, 8_000
WAIT_MAX = 55
AGAIN = frozenset({0, 408, 425, 429})  # and 5xx: the door, and not what was asked of it


class Unwell(Exception):
    """The door did not answer, or not now: the same call again later is right."""


class Refused(Exception):
    """The door will not do this, now or later."""

    def __init__(self, status: int, why: str) -> None:
        super().__init__(f"status {status}: {why}")
        self.status = status


def cut(text: str, chars: int, size: int) -> str:
    """Text that fits, its end marked if it was cut."""
    if len(text) <= chars and len(text.encode(errors="replace")) <= size:
        return text
    short = text[: chars - 1].encode(errors="replace")[: size - 3].decode(errors="ignore")
    return short.rstrip() + "…"


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None  # a token goes nowhere else


class Door:
    def __init__(self, url: str, token: str, timeout: float = 20.0) -> None:
        if not url.startswith("https://"):
            raise ValueError("the door is asked over HTTPS alone")
        self.url, self.token, self.timeout = url.rstrip("/") + "/v1", token, timeout
        self.open = urllib.request.build_opener(_Stay, urllib.request.ProxyHandler({})).open

    def _call(self, method: str, *path: str, body: dict | None = None, wait: int = 0) -> dict:
        query = f"?wait={wait}" if wait else ""
        url = "/".join([self.url, *(urllib.parse.quote(p, safe="") for p in path)]) + query
        data = (
            json.dumps(body, ensure_ascii=False).encode(errors="replace")
            if body is not None
            else None
        )
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        request = urllib.request.Request(url, data, headers, method=method)
        try:
            with self.open(request, timeout=self.timeout + wait) as answer:
                found = json.loads(answer.read(4_000_000))
        except urllib.error.HTTPError as no:
            try:
                why = str(json.loads(no.read(10_000)).get("error"))
            except (OSError, ValueError, AttributeError):
                why = "no reason given"
            if no.code in AGAIN or no.code >= 500:
                raise Unwell(f"status {no.code}: {why}") from None
            raise Refused(no.code, why) from None
        except (OSError, ValueError) as error:
            raise Unwell(type(error).__name__) from None
        if not isinstance(found, dict):
            raise Unwell("the answer is not an object")
        return found

    def alert(self, name: str, text: str) -> str:
        body = {"id": name, "text": cut(text, TEXT_CHARS, TEXT_BYTES)}
        return str(self._call("POST", "alerts", body=body).get("state"))

    def state(self, name: str) -> dict | None:
        """The alert as the door has it, or None: it never had it."""
        try:
            return self._call("GET", "alerts", name)
        except Refused as no:
            if no.status == 404:
                return None
            raise

    def withdraw(self, name: str) -> None:
        """No longer needed. One the door never had is as good as taken down."""
        try:
            self._call("DELETE", "alerts", name)
        except Refused as no:
            if no.status != 404:
                raise

    def inbox(self, wait: int = 0) -> list[dict]:
        found = self._call("GET", "inbox", wait=min(wait, WAIT_MAX)).get("inbox")
        if not isinstance(found, list):
            raise Unwell("the inbox is not a list")
        return found

    def entry(self, name: str) -> dict | None:
        """The entry as it now stands, or None when it is not to be acted on: he took it back
        or reworded it, or it was taken already."""
        try:
            found = self._call("GET", "inbox", name)
        except Refused as no:
            if no.status in (404, 410):
                return None
            raise
        return None if found.get("taken") else found

    def take(self, name: str, text: str | None = None) -> None:
        """Taken, with an answer under his message or a tick. One he took back is let go. An
        answer the door will not show (nothing printable in it) is a tick instead: an entry
        that is never taken would come again for ever."""
        said = cut(text.strip(), ANSWER_CHARS, ANSWER_BYTES) if text else ""
        try:
            self._call("POST", "inbox", name, body={"text": said} if said else {})
        except Refused as no:
            if no.status in (400, 413) and said:
                self.take(name)
            elif no.status not in (404, 410):
                raise
