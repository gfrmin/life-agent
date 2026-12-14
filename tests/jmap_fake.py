"""A fake JMAP server for tests: answers the read methods from an in-memory mailbox store.

It speaks the wire (request bodies in, response bodies out) so tests exercise core/jmap's
request building and response reading, not a stand-in for them. Every method call is recorded
in ``calls``; a method not in its table is answered with ``unknownMethod``, so a write
reaching the fake would fail the test loudly as well as being refused by the client.
"""
from __future__ import annotations

from typing import Any

from life_agent.core import jmap

SESSION_URL = "https://jmap.example.invalid/session"
API_URL = "https://jmap.example.invalid/api/"
DOWNLOAD = "https://jmap.example.invalid/download/{accountId}/{blobId}/{name}?type={type}"
ACCOUNT = "acct1"


class FakeServer:
    def __init__(self, mailboxes: list[dict[str, Any]], emails: dict[str, dict[str, Any]],
                 blobs: dict[str, bytes]) -> None:
        self.mailboxes = mailboxes
        self.emails = emails            # id -> {blobId, mailboxIds, receivedAt, headers...}
        self.blobs = blobs
        self.state = 0
        self.history: list[tuple[int, str, str]] = []   # (state, id, created|updated|destroyed)
        self.expired_before = -1        # changes since a state below this -> cannotCalculate
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.downloads: list[str] = []
        self.fail_blobs: set[str] = set()

    # -- mutation helpers for tests (the server side changing between runs) --------------- #

    def bump(self, email_id: str, kind: str) -> None:
        self.state += 1
        self.history.append((self.state, email_id, kind))

    # -- the transport surface -------------------------------------------------------------- #

    def get_json(self, url: str) -> dict[str, Any]:
        assert url == SESSION_URL
        return {"apiUrl": API_URL, "downloadUrl": DOWNLOAD,
                "primaryAccounts": {jmap.MAIL_CAPABILITY: ACCOUNT}}

    def get_bytes(self, url: str) -> bytes:
        blob = url.split("/download/")[1].split("/")[1]
        self.downloads.append(blob)
        if blob in self.fail_blobs:
            raise jmap.JmapError("JMAP HTTP 503")
        return self.blobs[blob]

    def post_json(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        assert url == API_URL
        assert body["using"] == list(jmap.USING)
        out = []
        for method, args, call_id in body["methodCalls"]:
            self.calls.append((method, args))
            handler = {"Mailbox/get": self._mailbox_get, "Email/query": self._email_query,
                       "Email/get": self._email_get, "Email/changes": self._email_changes
                       }.get(method)
            if handler is None:
                out.append(["error", {"type": "unknownMethod"}, call_id])
                continue
            res = handler(args)
            out.append(["error", res, call_id] if "type" in res else [method, res, call_id])
        return {"methodResponses": out, "sessionState": "s"}

    # -- methods ---------------------------------------------------------------------------- #

    def _mailbox_get(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"accountId": ACCOUNT, "state": "m", "list": self.mailboxes, "notFound": []}

    def _match(self, email: dict[str, Any], f: dict[str, Any] | None) -> bool:
        if f is None:
            return True
        if "operator" in f:
            parts = [self._match(email, c) for c in f["conditions"]]
            return {"AND": all(parts), "OR": any(parts), "NOT": not any(parts)}[f["operator"]]
        for key, value in f.items():
            if key == "inMailbox":
                if value not in email.get("mailboxIds", {}):
                    return False
            elif key == "header":
                name, text = value
                if text not in email.get("headers", {}).get(name, ""):
                    return False
            elif key in ("after", "before"):
                ok = email["receivedAt"] >= value if key == "after" \
                    else email["receivedAt"] < value
                if not ok:
                    return False
            elif value.lower() not in str(email.get(key, "")).lower():
                return False
        return True

    def _email_query(self, args: dict[str, Any]) -> dict[str, Any]:
        hits = [i for i, e in self.emails.items() if self._match(e, args.get("filter"))]
        asc = args["sort"][0]["isAscending"]
        hits.sort(key=lambda i: self.emails[i]["receivedAt"], reverse=not asc)
        pos, limit = args.get("position", 0), min(args.get("limit", 2), 2)  # tiny pages
        return {"accountId": ACCOUNT, "ids": hits[pos:pos + limit], "total": len(hits),
                "position": pos}

    def _email_get(self, args: dict[str, Any]) -> dict[str, Any]:
        props = args["properties"]
        found = [{p: (i if p == "id" else self.emails[i].get(p)) for p in props}
                 for i in args["ids"] if i in self.emails]
        return {"accountId": ACCOUNT, "state": str(self.state), "list": found,
                "notFound": [i for i in args["ids"] if i not in self.emails]}

    def _email_changes(self, args: dict[str, Any]) -> dict[str, Any]:
        since = int(args["sinceState"])
        if since < self.expired_before:
            return {"type": "cannotCalculateChanges"}
        created, updated, destroyed = [], [], []
        for state, eid, kind in self.history:
            if state > since:
                {"created": created, "updated": updated, "destroyed": destroyed}[kind].append(eid)
        return {"accountId": ACCOUNT, "oldState": str(since), "newState": str(self.state),
                "hasMoreChanges": False, "created": created, "updated": updated,
                "destroyed": destroyed}


def session(server: FakeServer) -> jmap.Session:
    return jmap.Session.open(SESSION_URL, server)
