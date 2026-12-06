"""GTD webapp — a direct-manipulation reach channel over the event-sourced GTD store.

NLU (the CLI ask path, the Telegram bot) is sometimes the wrong tool for what is really direct
manipulation — "complete this", "move that to next", "mark today", "set a due date". This is a
button surface for exactly that: a tiny stdlib ``http.server`` that serves one self-contained
page and a small JSON API. It is a **reach channel** (same category as ``reach.telegram`` — a
dumb transport, no truth of its own), which is why it lives under ``reach/`` rather than beside
the answer-brain ``bridge`` (that one serves the *body*, not the owner).

Every write goes through the existing command seam (``tasks.commands``) so it lands in the
append-only ledger exactly like a Telegram command; reads go through ``tasks.store.get_board``.
The webapp never touches SQLite or the ledger directly. After each mutation it returns the freshly
re-read board, so the page re-renders from one authoritative source with no client-side state to
sync.

**Single-threaded, HTTP/1.0** (the ``BaseHTTPRequestHandler`` default — we deliberately do NOT
override ``protocol_version`` to 1.1): connection-per-request means a polling browser never holds
a keep-alive connection open and stalls the single accept loop. Requests are millisecond SQLite
reads/writes; serialising them is imperceptible for a personal single-user app, and it sidesteps
intra-process write races entirely. Cross-process concurrency with ``jarvis.service`` /
``mail-to-tasks`` is the pre-existing, safe case (the ledger is truth; folds are idempotent under
WAL).

**One address, failing closed.** ``LIFE_AGENT_WEB_HOST`` is the one address it binds, by
default ``127.0.0.1``. ``0.0.0.0``, ``::`` (any unspecified address) and an empty value are
refused, and so is an address that cannot be bound: the server exits non-zero rather than serve
somewhere it was not meant to. There is no login: who can reach that address is the gate.

**Changes only from the page itself.** The page's own origin is ``http://<host>:<port>``, or
``LIFE_AGENT_WEB_URL`` when it is served under a name (a tailnet name, say). Every request whose
``Host`` is not that origin's is refused (421), so a name that merely resolves to this address
reaches nothing. Every POST needs an ``Origin`` exactly equal to it (a missing one and ``null``
are refused, 403) and a ``Content-Type: application/json`` body, ``{}`` included (else 415), which
a cross-site form cannot send without the browser asking first. The page's own script sends both
on every POST. So no other web page open in the owner's browser can change the task list. A GET
changes nothing and costs nothing (no paid lookup is reachable from one).

The owner id is never hard-coded: it is resolved at boot from ``JARVIS_USER_ID`` (env /
gnome-keyring), like jarvis.
"""
from __future__ import annotations

import ipaddress
import os
import sys
import traceback
from collections.abc import Callable
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, HTTPServer
from json import JSONDecodeError, dumps, loads
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from life_agent.core import secret
from life_agent.tasks import commands, store

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8797  # adjacent to bridge 8798
MAX_BODY = 64 * 1024  # the most a request body may be; more is refused unread (413)

Payload = dict[str, Any]
_INDEX = Path(__file__).parent / "index.html"


class WebError(Exception):
    """A request the webapp rejects with a 4xx — malformed body, missing field, bad task id,
    unknown route. Carries the status; ``dispatch`` maps it to a JSON error (a bad request never
    crashes the loop)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# --- request helpers -------------------------------------------------------------------

def _parse_body(body: bytes) -> Payload:
    """Parse a JSON object body; an empty body is an empty object (some POSTs carry no fields)."""
    if not body:
        return {}
    try:
        payload = loads(body)
    except (JSONDecodeError, UnicodeDecodeError) as e:
        raise WebError(400, f"malformed JSON body: {e}") from e
    if not isinstance(payload, dict):
        raise WebError(400, "request body must be a JSON object")
    return payload


def _req_str(p: Payload, key: str) -> str:
    v = p.get(key)
    if not isinstance(v, str) or not v:
        raise WebError(400, f"field {key!r} must be a non-empty string")
    return v


def _task_id(seg: str) -> int:
    try:
        return int(seg)
    except ValueError as e:
        raise WebError(400, f"invalid task id {seg!r}") from e


@lru_cache(maxsize=1)
def _index_html() -> str:
    """The self-contained page, read once and cached (edit-then-restart, like any static asset)."""
    return _INDEX.read_text(encoding="utf-8")


# --- command results -------------------------------------------------------------------

# ``commands.*`` return a human string. Map its shape to a status: a missing task is 404, a
# validation failure (bad list / bad date) is 400, anything else is a successful mutation whose
# response carries the freshly re-read board so the page re-renders from one source of truth.
# This prefix match is coupled to the command replies, but the webapp only ever calls commands by
# task_id (never by text), so the only reachable error replies are exactly "Task not found." and
# "Invalid …" — the text-ambiguity / "Specify a task_id" branches cannot occur here.
def _apply(user_id: int, reply: str) -> tuple[int, Payload]:
    if reply.startswith("Task not found"):
        return 404, {"error": reply}
    if reply.startswith("Invalid"):
        return 400, {"error": reply}
    return 200, {"reply": reply, "board": store.get_board(user_id)}


def _add(user_id: int, p: Payload) -> tuple[int, Payload]:
    text = _req_str(p, "text")
    list_name = p.get("list") or "inbox"
    return _apply(user_id, commands.add(
        user_id, text, str(list_name), p.get("due_date"), bool(p.get("is_today", False))))


def _task_action(user_id: int, tid: int, verb: str, p: Payload) -> tuple[int, Payload]:
    if verb == "complete":
        return _apply(user_id, commands.complete(user_id, task_id=tid))
    if verb == "delete":
        return _apply(user_id, commands.delete(user_id, tid))
    if verb == "today":
        return _apply(user_id, commands.mark_today(user_id, tid, bool(p.get("is_today", True))))
    if verb in ("move", "due"):
        # `due` reuses `move`: it amends {list, due_date} together, so the client sends the task's
        # current list plus the new (or null → cleared) date. One command, no new event type.
        return _apply(user_id, commands.move(user_id, tid, _req_str(p, "list"), p.get("due_date")))
    raise WebError(404, f"no action {verb!r} on a task")


# --- where it is served, and who may change it ------------------------------------------

def bind_host(value: str | None) -> str:
    """The one address to bind: ``value``, else the default. Every-address binds and an empty
    value are refused (ValueError): the page serves one address or none."""
    host = DEFAULT_HOST if value is None else value.strip()
    if not host:
        raise ValueError("LIFE_AGENT_WEB_HOST is empty: name one address")
    try:
        unspecified = ipaddress.ip_address(host.strip("[]")).is_unspecified
    except ValueError:
        unspecified = False  # a name: bound as the resolver says, or not at all
    if unspecified:
        raise ValueError(f"LIFE_AGENT_WEB_HOST={host} binds every address: name one")
    return host


def own_origin(host: str, port: int, url: str | None = None) -> str:
    """The page's own origin, ``scheme://host[:port]`` in lower case: from ``url`` when it is
    served under a name, else the bound address and port."""
    if url:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"LIFE_AGENT_WEB_URL={url!r} is not an http(s) origin")
        return f"{parts.scheme}://{parts.netloc}".lower()
    shown = f"[{host}]" if ":" in host else host
    return f"http://{shown}:{port}".lower()


def refused(
    method: str, header: Callable[[str], str | None], origin: str
) -> tuple[int, Payload] | None:
    """Why this request is refused, or None; ``header`` reads one request header. Any
    request: a ``Host`` other than the page's own (421). A POST: an ``Origin`` other than the
    page's own, exactly, missing and ``null`` included (403); a body that is not
    ``application/json`` (415)."""
    own_host = urlsplit(origin).netloc
    if (header("Host") or "").strip().lower() != own_host:
        return 421, {"error": "not this page's address"}
    if method != "POST":
        return None
    if (header("Origin") or "").strip().lower() != origin:
        return 403, {"error": "changes come only from the page itself"}
    kind = (header("Content-Type") or "").split(";", 1)[0].strip().lower()
    if kind != "application/json":
        return 415, {"error": "a change is sent as application/json"}
    return None


# --- routing ---------------------------------------------------------------------------

def dispatch(user_id: int, method: str, path: str,
             body: bytes) -> tuple[int, Payload | str]:
    """Route one request to ``(status, payload)``. A ``str`` payload is HTML (the page); a dict is
    JSON. Holds no state; every 4xx is returned (never raised past here) so a bad request never
    crashes the loop."""
    try:
        if method == "GET":
            if path == "/":
                return 200, _index_html()
            if path == "/ready":
                return 200, {"status": "ok"}
            if path == "/api/board":
                return 200, store.get_board(user_id)
            raise WebError(404, f"no GET endpoint {path!r}")
        if method == "POST":
            p = _parse_body(body)
            if path == "/api/tasks":
                return _add(user_id, p)
            if path == "/api/today/clear":
                return _apply(user_id, commands.clear_today(user_id))
            segs = path.strip("/").split("/")
            if len(segs) == 4 and segs[0] == "api" and segs[1] == "tasks":
                return _task_action(user_id, _task_id(segs[2]), segs[3], p)
            raise WebError(404, f"no POST endpoint {path!r}")
        raise WebError(405, f"method {method!r} not allowed")
    except WebError as e:
        return e.status, {"error": e.message}


# --- the HTTP service ------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    # protocol_version left at the HTTP/1.0 default on purpose (see module docstring).

    def _respond(self, status: int, payload: Payload | str) -> None:
        if isinstance(payload, str):
            data = payload.encode("utf-8")
            ctype = "text/html; charset=utf-8"
        else:
            data = dumps(payload).encode("utf-8")
            ctype = "application/json"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method: str) -> None:
        try:
            # A malformed Content-Length must not escape as a traceback (the "a bad request never
            # crashes the loop" contract): a non-numeric header reads as a 0-length body, which
            # dispatch then rejects as a normal 4xx.
            server = cast("WebServer", self.server)
            no = refused(method, self.headers.get, server.origin)
            if no is not None:
                self._respond(*no)  # nothing read, nothing changed
                return
            raw_len = self.headers.get("Content-Length") or "0"
            length = int(raw_len) if raw_len.isdigit() else 0
            if length > MAX_BODY:
                self._respond(413, {"error": f"a body is at most {MAX_BODY} bytes"})
                return
            body = self.rfile.read(length) if length else b""
            status, payload = dispatch(server.user_id, method, self.path, body)
        except Exception:
            # A seam failure (locked/corrupt DB, disk full, …) is logged to the journal for
            # diagnosis and returned as a GENERIC 500 — the raw exception (which may embed the KB
            # path or SQL) is never leaked to the client, which is unauthenticated on the tailnet.
            traceback.print_exc()
            status, payload = 500, {"error": "internal error"}
        self._respond(status, payload)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def log_message(self, format: str, *args: Any) -> None:
        return  # quiet: a personal backend, not an access log


class WebServer(HTTPServer):
    """Single-threaded by design (see module docstring): connection-per-request over HTTP/1.0, so
    a polling browser never stalls the accept loop and intra-process writes never race."""

    def __init__(self, user_id: int, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 url: str | None = None) -> None:
        self.origin = own_origin(host, port, url)  # before the bind: a bad URL binds nothing
        super().__init__((bind_host(host), port), _Handler)
        if ipaddress.ip_address(str(self.server_address[0])).is_unspecified:
            # "0", "0x0", "000.0.0.0" or a name that resolves so: not a literal bind_host knows,
            # and every address all the same. Closed, never served.
            self.server_close()
            raise ValueError(f"LIFE_AGENT_WEB_HOST={host} bound every address: name one")
        self.user_id = user_id
        if not url and port == 0:  # an ephemeral port (tests): the origin names the real one
            self.origin = own_origin(host, self.server_address[1])


def build_user_id() -> int:
    """The owner's id, resolved at boot from ``JARVIS_USER_ID`` (env / gnome-keyring) — never
    hard-coded (this is a public repo; the id is PII)."""
    return int(secret("JARVIS_USER_ID"))


def main() -> None:
    try:
        host = bind_host(os.environ.get("LIFE_AGENT_WEB_HOST"))
        port = int(os.environ.get("LIFE_AGENT_WEB_PORT", str(DEFAULT_PORT)))
        url = os.environ.get("LIFE_AGENT_WEB_URL") or None
        store.init_db()  # idempotent; the read-model normally already exists (jarvis made it)
        server = WebServer(build_user_id(), host, port, url)
    except (ValueError, OSError) as no:  # refused, or an address that cannot be bound
        print(f"life-agent GTD webapp: not started: {no}", file=sys.stderr)
        sys.exit(2)
    print(f"life-agent GTD webapp → {server.origin} (bound {host}:{port})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
