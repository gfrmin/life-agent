"""Talking to the door: what the keeper and every agent on a box share.

Requests go to the door through no proxy and never on to where an answer points. An
account signs in once and keeps its token in its own job's directory, so it is one
device and not one a minute. Nothing here prints a password or a token, and an error
names a status and the door's own error code, never the door's words.

THE AGENT'S SIDE (business-ops#49). An agent hands its items to the keeper in a room the
keeper made for it. It finds that room by being invited to it, and it accepts an
invitation from the keeper's account only: a room anyone else invites it to is not where
it hands anything in. An item is sent under a name made from its id, so the door drops a
second sending of the same one. An agent that checks answers is also let into the door
room, to read it: it finds that room the same way, by the keeper's invitation and the
room's name, and reads there what it needs to see for itself what the owner tapped: single
events (`event`), what the door lists as related to one (`related`: its edits, the
reactions to it) and the removals made since (`removed_since`). An invitation is taken
only for the room it NAMES: an agent with two rooms must never take one for the other.

TWO READERS gather for the contract what it judges, so that no agent joins the two by
hand: `read_answer` for his answer to an item (a tap, or any other response), and
`read_said` for something he said in words. Each is handed the holder's own copy of the
contract, so this file imports nothing of it; neither judges anything; and a door that
cannot be asked raises, because "could not look" is never an event that is not there.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

# (status, the answer's JSON or None) of one request; status 0 when there was no answer
Ask = Callable[[str, str, object, "str | None"], tuple[int, object]]
KEEPER, OWNER = "keeper", "guy"
DOOR_ROOM = "Door"  # the one room the owner reads; its name is how an agent knows it
# How many pages of one listing are read before the door is taken to be going round.
PAGES = 40
# What an agent asks to be told when it looks for its invitation: who is in which room,
# and nothing of what was said.
INVITES = {
    "room": {"timeline": {"limit": 0}, "state": {"types": ["m.room.member"]}},
    "presence": {"types": []},
    "account_data": {"types": []},
}


class DoorError(Exception):
    """The door did not do what was asked. The pass stops and the next one starts again.
    `status` is the door's answer (0 when there was none)."""

    def __init__(self, said: str, status: int = 0) -> None:
        super().__init__(said)
        self.status = status


def asking(base: str, timeout: float = 20.0) -> Ask:
    """Requests to the door, through no proxy and never on to where an answer points."""

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def ask(method: str, path: str, body: object, token: str | None) -> tuple[int, object]:
        headers = {"content-type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        try:
            with opener.open(request, timeout=timeout) as answer:
                return answer.status, _json(answer.read(4_000_000))
        except urllib.error.HTTPError as refused:
            return refused.code, _json(refused.read(65536))
        except (OSError, ValueError):
            return 0, None

    return ask


def _json(raw: bytes) -> object:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def q(text: str) -> str:
    return urllib.parse.quote(text, safe="")


def code(answer: object) -> str:
    found = answer.get("errcode") if isinstance(answer, Mapping) else None
    return found if isinstance(found, str) else "no error code"


def write(path: Path, data: object) -> None:
    """Whole or not at all, and readable by this job only."""
    fresh = path.with_name(path.name + ".new")
    handle = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(handle, "w") as out:
        json.dump(data, out, indent=1, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    os.replace(fresh, path)


def signed_in(
    ask: Ask, kept: Path, account: str, password: str, device: str
) -> tuple[str | None, str | None]:
    """A token the door still takes: (token, None), or (None, what went wrong). The one
    kept from the last pass is used while it works."""
    try:
        token = json.loads(kept.read_text())["access_token"]
    except (OSError, ValueError, KeyError, TypeError):
        token = None
    if token:
        status, _ = ask("GET", "/_matrix/client/v3/account/whoami", None, token)  # PII-OK: a URL path on the door
        if status == 200:
            return token, None
        if status != 401:
            return None, f"the door did not say who {account} is (status {status})"
    status, answer = ask(
        "POST",
        "/_matrix/client/v3/login",  # PII-OK: a URL path on the door
        {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": account},
            "password": password,
            "initial_device_display_name": device,
        },
        None,
    )
    token = answer.get("access_token") if status == 200 and isinstance(answer, Mapping) else None
    if not isinstance(token, str):
        return None, f"{account} could not sign in (status {status}, {code(answer)})"
    write(kept, {"access_token": token})
    return token, None


# --- the agent's side --------------------------------------------------------------------


def invited(answer: object, me: str, keeper: str, name: str | None = None) -> list[str]:
    """The rooms a sync answer says the keeper has invited this account to, in a fixed
    order. An invitation from anyone else is not one of them. With a `name`, only the
    rooms whose invitation carries that name (the door sends a room's name with its
    invitation: read from the live door, 2026-11-23)."""
    rooms = answer.get("rooms") if isinstance(answer, Mapping) else None
    waiting = rooms.get("invite") if isinstance(rooms, Mapping) else None
    found = []
    for room, about in sorted(waiting.items()) if isinstance(waiting, Mapping) else []:
        state = about.get("invite_state") if isinstance(about, Mapping) else None
        events = state.get("events") if isinstance(state, Mapping) else None
        events = [e for e in events if isinstance(e, Mapping)] if isinstance(events, list) else []
        by_keeper = any(
            event.get("type") == "m.room.member"
            and event.get("state_key") == me
            and event.get("sender") == keeper
            and isinstance(event.get("content"), Mapping)
            and event["content"].get("membership") == "invite"
            for event in events
        )
        named = name is None or any(
            event.get("type") == "m.room.name"
            and event.get("state_key", "") == ""
            and isinstance(event.get("content"), Mapping)
            and event["content"].get("name") == name
            for event in events
        )
        if by_keeper and named:
            found.append(room)
    return found


def my_room(ask: Ask, token: str, me: str, keeper: str, known: str | None, name: str) -> str | None:
    """The room of this name the keeper has let this agent into (its own room to hand in
    through, or the door room to read): the one it already knows, while it is still
    in it (asked each pass: an agent that had left its room would otherwise learn of it
    only at the next failure it had to hand in); else the one of that NAME the
    keeper has invited it to, which it joins; else one it is ALREADY in that carries the
    name and has the keeper in it (the answer to a join can be
    lost, and a record can be: an agent that then waited for an invitation would wait for
    ever, and say nothing was wrong). None only while the keeper has made no such room."""
    if known and (_state(ask, token, known, "m.room.member", me) or {}).get("membership") == "join":
        return known  # still in it; a room it has left or lost is looked for afresh, below
    query = urllib.parse.urlencode({"timeout": "0", "filter": json.dumps(INVITES)})
    status, answer = ask("GET", f"/_matrix/client/v3/sync?{query}", None, token)  # PII-OK: a URL path on the door
    if status != 200:
        raise DoorError(f"GET /_matrix/client/v3/sync: status {status}, {code(answer)}", status)  # PII-OK: a URL path on the door
    rooms = invited(answer, me, keeper, name)
    if rooms:
        status, answer = ask("POST", f"/_matrix/client/v3/join/{q(rooms[0])}", {}, token)  # PII-OK: a URL path on the door
        if status != 200:
            raise DoorError(
                f"POST /_matrix/client/v3/join: status {status}, {code(answer)}", status  # PII-OK: a URL path on the door
            )
        return rooms[0]
    status, answer = ask("GET", "/_matrix/client/v3/joined_rooms", None, token)  # PII-OK: a URL path on the door
    if status != 200 or not isinstance(answer, Mapping):
        raise DoorError(
            f"GET /_matrix/client/v3/joined_rooms: status {status}, {code(answer)}", status  # PII-OK: a URL path on the door
        )
    for room in sorted(r for r in answer.get("joined_rooms", []) if isinstance(r, str)):
        called = _state(ask, token, room, "m.room.name")
        there = _state(ask, token, room, "m.room.member", keeper)
        if (called or {}).get("name") == name and (there or {}).get("membership") == "join":
            return room
    return None


def _state(ask: Ask, token: str, room: str, kind: str, key: str = "") -> Mapping | None:
    """One piece of a room's state, or None when the door says it has none (404,
    M_NOT_FOUND). Any other answer is the door being unwell."""
    path = f"/_matrix/client/v3/rooms/{q(room)}/state/{q(kind)}" + (f"/{q(key)}" if key else "")  # PII-OK: a URL path on the door
    status, answer = ask("GET", path, None, token)
    if status == 200 and isinstance(answer, Mapping):
        return answer
    if status == 404 and isinstance(answer, Mapping) and answer.get("errcode") == "M_NOT_FOUND":
        return None
    raise DoorError(f"GET {path}: status {status}, {code(answer)}", status)


def hand(ask: Ask, token: str, room: str, kind: str, name: str, content: Mapping) -> str:
    """Send one event of this kind in the agent's room, under this name. Its event id."""
    path = f"/_matrix/client/v3/rooms/{q(room)}/send/{q(kind)}/{q(name)}"  # PII-OK: a URL path on the door
    status, answer = ask("PUT", path, content, token)
    if status != 200 or not isinstance(answer, Mapping) or "event_id" not in answer:
        raise DoorError(f"PUT {path.rsplit('/', 1)[0]}: status {status}, {code(answer)}", status)
    return str(answer["event_id"])


def messages(
    ask: Ask, token: str, room: str, since: str | None, types: list[str], limit: int
) -> tuple[list[Mapping], str | None]:
    """The next events of these types in a room after `since` (None: from its start),
    oldest first and as the door gives them, and where to read from next (None: there is
    nothing further)."""
    query = {"dir": "f", "limit": str(limit), "filter": json.dumps({"types": types})}
    if since:
        query["from"] = since
    path = f"/_matrix/client/v3/rooms/{q(room)}/messages"  # PII-OK: a URL path on the door
    status, answer = ask("GET", f"{path}?{urllib.parse.urlencode(query)}", None, token)
    if status != 200 or not isinstance(answer, Mapping):
        raise DoorError(f"GET {path}: status {status}, {code(answer)}", status)
    chunk = answer.get("chunk")
    events = [e for e in chunk if isinstance(e, Mapping)] if isinstance(chunk, list) else []
    end = answer.get("end")
    return events, (end if isinstance(end, str) and end else None)


def event(ask: Ask, token: str, room: str, event_id: str) -> Mapping | None:
    """One event of a room, as the door gives it, or None when the door says it has no
    such event there (404, M_NOT_FOUND). Any other answer is the door being unwell."""
    path = f"/_matrix/client/v3/rooms/{q(room)}/event"  # PII-OK: a URL path on the door
    status, answer = ask("GET", f"{path}/{q(event_id)}", None, token)
    if status == 200 and isinstance(answer, Mapping):
        return answer
    if status == 404 and isinstance(answer, Mapping) and answer.get("errcode") == "M_NOT_FOUND":
        return None
    raise DoorError(f"GET {path}: status {status}, {code(answer)}", status)


def membership(ask: Ask, token: str, room: str, user: str) -> Mapping | None:
    """The event that says how an account stands in a room now, whole (with when the door
    took it), or None when the room has never known the account. An agent asks this of
    itself: an agent that was out of a room for a while is never shown what was sent in
    it meanwhile (tried against the live door, 2026-11-23)."""
    path = f"/_matrix/client/v3/rooms/{q(room)}/state/m.room.member"  # PII-OK: a URL path on the door
    status, answer = ask("GET", f"{path}/{q(user)}?format=event", None, token)
    if status == 200 and isinstance(answer, Mapping):
        return answer
    if status == 404 and isinstance(answer, Mapping) and answer.get("errcode") == "M_NOT_FOUND":
        return None
    raise DoorError(f"GET {path}: status {status}, {code(answer)}", status)


def read_by(ask: Ask, token: str, room: str, user: str) -> int | None:
    """When an account last read something new in a room, in milliseconds, as the door's
    read receipts say to a member of that room, or None when it shows none for the
    account. A receipt moves only when there is something the account had not read. (The
    keeper was shown the owner's in the door room this way on 2026-11-23.)"""
    wanted = {
        "room": {
            "rooms": [room],
            "timeline": {"limit": 1},
            "ephemeral": {"types": ["m.receipt"]},
            "state": {"types": ["m.room.member"], "lazy_load_members": True},
            "account_data": {"types": []},
        },
        "presence": {"types": []},
        "account_data": {"types": []},
    }
    query = urllib.parse.urlencode({"timeout": "0", "filter": json.dumps(wanted)})
    status, answer = ask("GET", f"/_matrix/client/v3/sync?{query}", None, token)  # PII-OK: a URL path on the door
    if status != 200 or not isinstance(answer, Mapping):
        raise DoorError(f"GET /_matrix/client/v3/sync: status {status}, {code(answer)}", status)  # PII-OK: a URL path on the door
    found: list[int] = []
    for event in _within(answer, "rooms", "join", room, "ephemeral").get("events") or []:
        if not isinstance(event, Mapping) or event.get("type") != "m.receipt":
            continue
        for kinds in _mapping(event.get("content")).values():
            at = _within(kinds, "m.read", user).get("ts")
            if type(at) is int and 0 < at < 10**14:
                found.append(at)
    return max(found) if found else None


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _within(value: object, *keys: str) -> Mapping:
    """The table at this path inside an answer, or an empty one where it has none."""
    for key in keys:
        value = _mapping(value).get(key)
    return _mapping(value)


def last_said(ask: Ask, token: str, room: str, sender: str) -> int | None:
    """When an account last said something in a room (its latest message among the
    room's last fifty), in milliseconds, or None when none of those is the account's."""
    query = {"dir": "b", "limit": "50", "filter": json.dumps({"types": ["m.room.message"]})}
    path = f"/_matrix/client/v3/rooms/{q(room)}/messages"  # PII-OK: a URL path on the door
    status, answer = ask("GET", f"{path}?{urllib.parse.urlencode(query)}", None, token)
    chunk = answer.get("chunk") if status == 200 and isinstance(answer, Mapping) else None
    if not isinstance(chunk, list):
        raise DoorError(f"GET {path}: status {status}, {code(answer)}", status)
    stamps = [
        event.get("origin_server_ts")
        for event in chunk
        if isinstance(event, Mapping) and event.get("sender") == sender
    ]
    found = [at for at in stamps if type(at) is int and 0 < at < 10**14]
    return max(found) if found else None


def related(ask: Ask, token: str, room: str, event_id: str, how: str) -> list[object]:
    """Everything the door lists as related to one event in this way, read to the end:
    its edits (`m.replace`) or the reactions to it (`m.annotation`). An event read alone
    shows nothing of an edit made to it, and a removed reaction is no longer listed (both
    read from the live door, 2026-11-23). The door names a next page even after the last
    one: the end is a page with nothing on it, or no next page, or the same one again."""
    path = f"/_matrix/client/v1/rooms/{q(room)}/relations"  # PII-OK: a URL path on the door
    found: list[object] = []
    since: str | None = None
    for _ in range(PAGES):
        query = {"limit": "50"} | ({"from": since} if since else {})
        asked = f"{path}/{q(event_id)}/{q(how)}?{urllib.parse.urlencode(query)}"
        status, answer = ask("GET", asked, None, token)
        chunk = answer.get("chunk") if status == 200 and isinstance(answer, Mapping) else None
        if not isinstance(chunk, list):
            raise DoorError(f"GET {path}: status {status}, {code(answer)}", status)
        found += chunk
        further = answer.get("next_batch")
        if not chunk or not isinstance(further, str) or not further or further == since:
            return found
        since = further
    raise DoorError(f"GET {path}: no end after {PAGES} pages")


def removed_since(ask: Ask, token: str, room: str, event_id: str) -> list[Mapping]:
    """Every removal in a room since one event, as the door gives them, read forward from
    that event's own place to the end."""
    path = f"/_matrix/client/v3/rooms/{q(room)}/context"  # PII-OK: a URL path on the door
    status, answer = ask("GET", f"{path}/{q(event_id)}?limit=0", None, token)
    since = answer.get("end") if status == 200 and isinstance(answer, Mapping) else None
    if not isinstance(since, str) or not since:
        raise DoorError(f"GET {path}: status {status}, {code(answer)}", status)
    found: list[Mapping] = []
    for _ in range(PAGES):
        events, end = messages(ask, token, room, since, ["m.room.redaction"], 50)
        found += events
        if not end or end == since:
            return found
        since = end
    raise DoorError(f"GET {path}: no end after {PAGES} pages")


def _shown(ask: Ask, token: str, k, door_room: str, content: object) -> Mapping | None:
    """The message an answer of his is on, as the door gives it, or None. A reaction is
    on one event. A reply in words names what it answers, and in a thread the thread's
    first message too: of those, the one the keeper showed an item as. Which of his
    answers count is not decided here: the contract does that."""
    hit = k.reacted(content)
    words = k.spoken(content) if hit is None else None
    targets = (hit[0],) if hit else (words.answers if words else ())
    found = [one for one in (event(ask, token, door_room, t) for t in targets) if one is not None]
    items = [
        one
        for one in found
        if isinstance(one.get("content"), Mapping)
        and isinstance(one["content"].get(k.MARK), Mapping)
        and "item" in one["content"][k.MARK]
    ]
    return (items or found or [None])[0]


def _named(event: object) -> str | None:
    """An event's id, when the door gave one that can be asked about."""
    on = event.get("event_id") if isinstance(event, Mapping) else None
    return on if isinstance(on, str) and on else None


def _since(ask: Ask, token: str, door_room: str, me: str, event: object) -> dict:
    """How the room has stood since an event: every removal in it since, and how this
    agent stands in it. Neither without an event to ask about."""
    on = _named(event)
    return {
        "removals": removed_since(ask, token, door_room, on) if on else None,
        "joined": membership(ask, token, door_room, me) if on else None,
    }


def _around(ask: Ask, token: str, door_room: str, me: str, message: Mapping | None) -> dict:
    """What is read about the message he answered: how often it was edited, and how the
    room has stood since. None of it without a message to ask about."""
    on = _named(message)
    return {
        "message": message,
        "edits": len(related(ask, token, door_room, on, "m.replace")) if on else None,
        **_since(ask, token, door_room, me, message),
    }


def read_answer(
    ask: Ask, token: str, k, told: object, *, own_room: str, door_room: str, me: str
) -> dict[str, object]:
    """What an agent reads of the door itself to check an answer the keeper passed on:
    the `read` that `k.believed` takes, each event as the door gives it and None where
    the door has none. `k` is the holder's own copy of the contract. Nothing is judged
    here. A door that cannot be asked raises DoorError: "could not look" is never an
    event that is not there."""
    answer = k.answered(told)
    if answer is None:
        return {}
    _, _, tap_id, handed_id = answer
    tap = event(ask, token, door_room, tap_id)
    content = tap.get("content") if isinstance(tap, Mapping) else None
    around = _around(ask, token, door_room, me, _shown(ask, token, k, door_room, content))
    on = _named(around["message"])
    return {
        "handed": event(ask, token, own_room, handed_id),
        "tap": tap,
        "taps": related(ask, token, door_room, on, "m.annotation") if on else None,
        **around,
    }


def read_said(
    ask: Ask, token: str, k, told: object, *, own_room: str, door_room: str, me: str
) -> dict[str, object]:
    """What an agent reads of the door itself to check something the keeper says he
    said: the `read` that `k.believed_said` takes. His event; every event the door lists
    as replacing his message (or the message his words replace); that earlier message,
    when they replace one; how the room has stood since he first said it (every removal,
    and this agent's own standing); and, when his words answer one of this agent's items,
    what `read_answer` reads about the message he answered. `k` is the holder's own copy
    of the contract. Nothing is judged here, and a door that cannot be asked raises
    DoorError."""
    heard = k.said_read(told)
    if heard is None:
        return {}
    his = event(ask, token, door_room, heard.event)
    read: dict[str, object] = {"said": his}
    if heard.kind == "words":
        read["newer"] = related(ask, token, door_room, heard.replaces or heard.event, "m.replace")
        if heard.replaces:
            read["first"] = event(ask, token, door_room, heard.replaces)
    # an edit answers what the message it replaces answered, and stands since that one
    source = read.get("first") if heard.replaces else his
    if heard.item is None:
        return read | _since(ask, token, door_room, me, source)
    content = source.get("content") if isinstance(source, Mapping) else None
    return read | {
        "handed": event(ask, token, own_room, heard.handed) if heard.handed else None,
        **_around(ask, token, door_room, me, _shown(ask, token, k, door_room, content)),
    }


def name_for(what: str, item_id: str) -> str:
    """The name an event is sent under: the same for the same item."""
    return f"{what}-{hashlib.sha256(item_id.encode()).hexdigest()[:40]}"
