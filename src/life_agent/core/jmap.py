"""Fastmail over JMAP (RFC 8620 core, RFC 8621 mail), read-only: the one way life-agent reads mail.

The owner's mail is read and acted on only over JMAP; the local Maildir is a backup that only
backup and restore tooling reads. This module is the whole wire: pure request builders and
response readers, and one thin I/O class (:class:`Session`) over an injected transport, so
every caller is testable from JSON fixtures with no socket.

Read-only by construction: :meth:`Session.call` refuses any method not in
:data:`READ_METHODS`. Nothing here can set, move, flag, send or destroy mail.

Failures RAISE (:class:`JmapError`): an unreachable server, a rejected token or a method error
invalidates the run, and the owner must see it — never a silent empty result. The token is
sent in the Authorization header only; it never reaches argv, a log line or an exception.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

USING: tuple[str, ...] = ("urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail")
MAIL_CAPABILITY = "urn:ietf:params:jmap:mail"

#: The only methods a Session will send. Every one is a read (RFC 8621 §2, §4).
READ_METHODS: frozenset[str] = frozenset(
    {"Mailbox/get", "Email/query", "Email/get", "Email/changes"}
)

_TIMEOUT_SECONDS = 60
_GET_BATCH = 500        # ids per Email/get; under every server's maxObjectsInGet we have seen
_QUERY_PAGE = 1000      # ids per Email/query page

Json = dict[str, Any]


class JmapError(RuntimeError):
    """A JMAP request failed — abort loudly (never a silent empty result)."""


class CannotCalculateChangesError(JmapError):
    """The server cannot give changes since the stored state: the caller must resync in full."""


# --------------------------------------------------------------------------- #
# Pure: request building and response reading
# --------------------------------------------------------------------------- #


def request_body(calls: Sequence[tuple[str, Json]]) -> Json:
    """A JMAP request for ``calls`` (method, arguments), call ids ``c0``, ``c1``, ..."""
    for method, _ in calls:
        if method not in READ_METHODS:
            raise JmapError(f"refusing JMAP method {method!r}: this client is read-only")
    return {
        "using": list(USING),
        "methodCalls": [[m, args, f"c{i}"] for i, (m, args) in enumerate(calls)],
    }


def method_results(body: Json, n_calls: int) -> list[Json]:
    """The arguments of each method response, in call order. A method-level error raises;
    ``cannotCalculateChanges`` raises its own subclass so callers can resync."""
    by_id: dict[str, tuple[str, Json]] = {}
    for item in body.get("methodResponses") or []:
        name, args, call_id = item
        by_id[call_id] = (name, args)
    out: list[Json] = []
    for i in range(n_calls):
        name, args = by_id.get(f"c{i}", ("missing", {"type": "noResponse"}))
        if name == "error" or name == "missing":
            kind = args.get("type", "unknown")
            if kind == "cannotCalculateChanges":
                raise CannotCalculateChangesError("server cannot calculate changes; resync in full")
            raise JmapError(f"JMAP method error: {kind} {args.get('description', '')}".strip())
        out.append(args)
    return out


def download_url(template: str, account_id: str, blob_id: str,
                 name: str = "message.eml", content_type: str = "message/rfc822") -> str:
    """Fill the session's RFC 6570 level-1 download template (RFC 8620 §2)."""
    q = urllib.parse.quote
    return (template.replace("{accountId}", q(account_id, safe=""))
            .replace("{blobId}", q(blob_id, safe=""))
            .replace("{name}", q(name, safe=""))
            .replace("{type}", q(content_type, safe="")))


def mailbox_paths(mailboxes: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """``{mailbox id: path}``, where a path is the names from the top joined by ``/``
    (``Archive/2019``). A parent the server did not return ends the walk."""
    by_id = {m["id"]: m for m in mailboxes}

    def path(mid: str) -> str:
        names: list[str] = []
        seen: set[str] = set()
        cur: str | None = mid
        while cur is not None and cur in by_id and cur not in seen:
            seen.add(cur)
            names.append(str(by_id[cur]["name"]))
            cur = by_id[cur].get("parentId")
        return "/".join(reversed(names))

    return {mid: path(mid) for mid in by_id}


def chunks(items: Sequence[str], size: int) -> Iterator[Sequence[str]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


@dataclass(frozen=True)
class Changes:
    """What changed in Email since a state: ids to re-read, ids gone, and the new state."""

    changed: tuple[str, ...]
    destroyed: tuple[str, ...]
    new_state: str


# --------------------------------------------------------------------------- #
# Thin I/O: the transport and the session
# --------------------------------------------------------------------------- #


class Transport:
    """HTTP with a bearer token. The token lives only in this object's headers."""

    def __init__(self, token: str, timeout: float = _TIMEOUT_SECONDS) -> None:
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout

    def __repr__(self) -> str:
        return "Transport(<token>)"

    def _open(self, req: urllib.request.Request) -> bytes:
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return bytes(resp.read())
        except urllib.error.HTTPError as exc:
            raise JmapError(f"JMAP HTTP {exc.code} from {req.full_url.split('?')[0]}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise JmapError(f"JMAP request failed: {type(exc).__name__}: {exc}") from None

    def get_json(self, url: str) -> Json:
        return dict(json.loads(self._open(urllib.request.Request(url, headers=self._headers))))

    def post_json(self, url: str, body: Json) -> Json:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="POST",
            headers={**self._headers, "Content-Type": "application/json"},
        )
        return dict(json.loads(self._open(req)))

    def get_bytes(self, url: str) -> bytes:
        return self._open(urllib.request.Request(url, headers=self._headers))


@dataclass
class Session:
    """One JMAP session: the API and download endpoints and the mail account."""

    transport: Any                       # Transport, or a test fake with the same three methods
    api_url: str
    download_template: str
    account_id: str
    _mailboxes: dict[str, str] | None = field(default=None, repr=False)

    @classmethod
    def open(cls, session_url: str, transport: Any) -> Session:
        s = transport.get_json(session_url)
        try:
            account = s["primaryAccounts"][MAIL_CAPABILITY]
            return cls(transport, s["apiUrl"], s["downloadUrl"], account)
        except KeyError as exc:
            raise JmapError(f"JMAP session has no {exc.args[0]!r}: no mail account?") from None

    def calls(self, calls: Sequence[tuple[str, Json]]) -> list[Json]:
        body = self.transport.post_json(self.api_url, request_body(calls))
        return method_results(body, len(calls))

    def call(self, method: str, args: Json) -> Json:
        return self.calls([(method, {"accountId": self.account_id, **args})])[0]

    # -- mailboxes ----------------------------------------------------------- #

    def mailbox_paths(self) -> dict[str, str]:
        """``{mailbox id: path}`` for every mailbox, fetched once per session."""
        if self._mailboxes is None:
            got = self.call("Mailbox/get", {"ids": None,
                                            "properties": ["id", "name", "parentId", "role"]})
            self._mailboxes = mailbox_paths(got.get("list") or [])
        return self._mailboxes

    # -- email --------------------------------------------------------------- #

    def query(self, filter_: Json | None, *, newest_first: bool = True,
              limit: int | None = None) -> list[str]:
        """Every email id matching ``filter_``, newest first by default. Paged by position
        until the server's total is reached (a server may cap a page below what was asked)."""
        ids: list[str] = []
        sort = [{"property": "receivedAt", "isAscending": not newest_first}]
        while True:
            page = _QUERY_PAGE if limit is None else min(_QUERY_PAGE, limit - len(ids))
            if page <= 0:
                return ids
            args: Json = {"sort": sort, "position": len(ids), "limit": page,
                          "calculateTotal": True}
            if filter_ is not None:
                args["filter"] = filter_
            res = self.call("Email/query", args)
            got = [str(i) for i in res.get("ids") or []]
            ids.extend(got)
            if not got or len(ids) >= int(res.get("total", len(ids))):
                return ids

    def get(self, ids: Sequence[str], properties: Sequence[str]) -> list[Json]:
        """Email/get in batches; an id the server does not know is simply absent."""
        out: list[Json] = []
        for batch in chunks(list(ids), _GET_BATCH):
            got = self.call("Email/get", {"ids": list(batch), "properties": list(properties)})
            out.extend(got.get("list") or [])
        return out

    def email_state(self) -> str:
        """The current Email state string (read before a full listing, so changes made while
        listing are replayed by the next incremental run rather than lost)."""
        return str(self.call("Email/get", {"ids": [], "properties": ["id"]})["state"])

    def changes(self, since: str) -> Changes:
        """Every Email change since ``since``. Raises :class:`CannotCalculateChangesError` when the
        server has expired that state."""
        changed: dict[str, None] = {}
        destroyed: dict[str, None] = {}
        state = since
        while True:
            got = self.call("Email/changes", {"sinceState": state, "maxChanges": 5000})
            for i in (got.get("created") or []) + (got.get("updated") or []):
                changed[str(i)] = None
                destroyed.pop(str(i), None)
            for i in got.get("destroyed") or []:
                destroyed[str(i)] = None
                changed.pop(str(i), None)
            state = str(got["newState"])
            if not got.get("hasMoreChanges"):
                return Changes(tuple(changed), tuple(destroyed), state)

    def download(self, blob_id: str) -> bytes:
        """The raw RFC 5322 bytes of one blob. An empty body raises."""
        out = self.transport.get_bytes(
            download_url(self.download_template, self.account_id, blob_id))
        if not out:
            raise JmapError(f"JMAP download returned no bytes for blob {blob_id}")
        return bytes(out)


def open_session(token_fn: Callable[[], str] | None = None,
                 session_url: str | None = None) -> Session:
    """A live session with the owner's token (env, then keyring; never printed)."""
    from life_agent.core import config
    from life_agent.core.llm import secret

    token = (token_fn or (lambda: secret(config.FASTMAIL_TOKEN_KEY)))()
    return Session.open(session_url or config.JMAP_SESSION_URL, Transport(token))
