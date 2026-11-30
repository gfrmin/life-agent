"""Jarvis in the door room: what the owner says in the one room he reads, when it is no
other agent's work.

The door has one room the owner types in (reach/door.py says what the door is). Its
keeper passes each thing he says there to the agent whose work it is, and what is nobody's
work to the one agent it knows as the fallback. Jarvis is that agent: what no agent takes
lands in his tasks, and nothing he says is lost (gfrmin/ops#274, the owner's word of
2026-11-30).

HOW IT REACHES JARVIS. The keeper sends it as data (``in.gfrm.door.said``) in the room it
made for jarvis ("hand-in: <account>"): his event in the door room, his words, and, when
he said them about another agent's item, the keeper's one line naming that item.

NOTHING IS BELIEVED UNREAD. Jarvis reads his event in the door room itself and holds the
keeper's say to it with its own copy of the door's contract (reach/keeper,
``believed_said``): the words are his, they still stand, and jarvis was in the room
before he said them. What fails that is not acted on, and he is told to say it again.

WHAT IS DONE with words that hold is what jarvis does with a message in its own room,
with three differences, because other agents read the door room too:

- a question about his documents is not answered there: he is pointed to jarvis's room;
- a bare "g" or "b" grades nothing there;
- the keeper's line about an item is filed beside a new task's text, and is never read
  by a model or acted on (the contract's rule for it).

A reaction of his that reaches jarvis is written down and nothing is done with it.

WHAT HE IS TOLD is one answer under his message, shown there by the keeper
(``in.gfrm.door.reply``), cut to what the keeper takes. It is written down before it is
sent, so a door that is down is sent the same words later and no model is asked twice.

NOTHING IS DONE TWICE. Where it has read to in its hand-in room, what it has settled, and
what it has written down of his words are kept in jarvis's one file on the drive
(reach/matrix.py). The door may give the last page of a room again: what was settled is
passed over. A task made from his words carries an identity made from his event, and new
words for an earlier message (an edit) carry the earlier one's, so they never add a second
task.

Until the keeper has made jarvis its room and let it into the door room, nothing is read
and nothing is wrong: it looks again once a minute.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from life_agent.reach import door, matrix
from life_agent.reach.keeper import client, contract

log = logging.getLogger("jarvis.door.words")

PAGE = 50  # how many of the keeper's events are asked for at once
KEPT = 200  # how many settled events, and how many things he said, are remembered
LOOK_EVERY_S = 60.0  # how often a room the keeper has not made yet is looked for
UNCHECKED = "Not taken: I could not check that these words were yours. Say it again?"
CUT = "\n[cut]"
# respond(his words, the task's identity, the keeper's line on what they were about)
Respond = Callable[[str, str, "str | None"], str]


def agent(account: str) -> contract.Agent:
    """Jarvis as the keeper knows it. It hands in no item, so only its name is read."""
    return contract.Agent(account, "Jarvis", account, "J-", frozenset(), reads_door=True)


def cut(text: str) -> str:
    """An answer as the keeper will show it: printable, and within its limits."""
    kept = door.clean(text).strip() or "Done."
    if len(kept) <= contract.REPLY_CHARS and len(kept.encode()) <= contract.REPLY_BYTES:
        return kept
    kept = kept[: contract.REPLY_CHARS - len(CUT)]
    while len(kept.encode()) > contract.REPLY_BYTES - len(CUT):
        kept = kept[: len(kept) - 100]
    return kept + CUT


def rooms(
    ask: client.Ask, token: str, there: Mapping[str, str], kept: dict[str, Any], now: float
) -> tuple[str | None, str | None]:
    """(jarvis's hand-in room, the door room), each None while the keeper has not let
    jarvis into it. A room it knows is asked about every pass (is jarvis still in it);
    one it does not know is looked for once a minute."""
    known = (kept.get("hand_in"), kept.get("hall"))
    if None in known and now - float(kept.get("looked", 0)) < LOOK_EVERY_S:
        return known
    me, keeper = there["me"], there["keeper"]
    own = client.my_room(ask, token, me, keeper, known[0], contract.room_name(there["account"]))
    hall = client.my_room(ask, token, me, keeper, known[1], client.DOOR_ROOM)
    kept.update({"hand_in": own, "hall": hall, "looked": now})
    return own, hall


def passed_on(events: list[Mapping[str, Any]], keeper: str) -> list[tuple[str, Any]]:
    """(the keeper's event, what it says he said) for each thing the keeper passed on, in
    order. Only the keeper passes his words on: anybody else's event is not one."""
    return [
        (event["event_id"], event.get("content"))
        for event in events
        if event.get("type") == contract.SAID_EVENT
        and event.get("sender") == keeper
        and isinstance(event.get("event_id"), str)
    ]


def judge(
    ask: client.Ask, token: str, there: Mapping[str, str], own: str, hall: str,
    told: object, recorded: Mapping[str, Mapping[str, object]],
) -> tuple[str, str, dict[str, object]]:
    """(verdict, why, what to write down) for one thing the keeper passed on, after
    reading the door room. What the door will not show jarvis (403) cannot be checked,
    and is "no". A door that is unwell raises, and the pass is made again."""
    try:
        read = client.read_said(
            ask, token, contract, told, own_room=own, door_room=hall, me=there["me"]
        )
    except client.DoorError as error:
        if error.status != 403:
            raise
        return "no", "the door will not show it to jarvis", {}
    return contract.believed_said(
        told, read, agent(there["account"]), me=there["me"], guy=there["owner"],
        keeper=there["keeper"], own_room=own, door_room=hall, recorded=recorded,
    )


def answer_to(
    verdict: str, heard: contract.Said, facts: Mapping[str, object], respond: Respond
) -> str | None:
    """What he is told about one thing he said, or None when nothing is said: words that
    hold are answered as jarvis answers; words that cannot be checked are said to be so;
    a reaction, and words he took back, changed, or was answered for before, get no line."""
    if verdict in ("no", "late"):
        return UNCHECKED if heard.kind == "words" else None
    if verdict != "record" or heard.kind != "words":
        return None
    about = facts.get("keeper_says_about")
    identity = matrix.identity_of(heard.replaces or heard.event)
    return respond(heard.text, identity, about if isinstance(about, str) else None)


def _deliver(
    ask: client.Ask, token: str, own: str, kept: dict[str, Any], path: Path
) -> None:
    """Hand the keeper the answer that is written down as owed, and write down that it
    went. One the door will never take is let go, and said in the log: the keeper tells
    him after a day that jarvis has not answered. A door that is down raises, and the
    next pass sends the same words."""
    owed = kept["owed_said"]
    try:
        client.hand(
            ask, token, own, contract.REPLY_EVENT, client.name_for("reply", owed["to"]),
            contract.reply(owed["to"], owed["text"]),
        )
    except client.DoorError as error:
        if not matrix.never_taken(error.status):
            raise
        log.warning("The door refused an answer under his message (%s): let go", error.status)
    del kept["owed_said"]
    matrix.keep(path, kept)


def _settle(
    ask: client.Ask, token: str, there: Mapping[str, str], own: str, hall: str,
    kept: dict[str, Any], path: Path, name: str, told: object, respond: Respond,
) -> bool:
    """Deal with one thing the keeper passed on, once: was he answered."""
    heard = contract.said_read(told)
    if heard is None:
        log.warning("The keeper passed on something that cannot be read (%s)", name)
        answer = None
    else:
        verdict, why, facts = judge(ask, token, there, own, hall, told, kept.get("heard", {}))
        log.info("Door words %s: %s%s", heard.event, verdict, f" ({why})" if why else "")
        answer = answer_to(verdict, heard, facts, respond)
        if verdict == "record":
            written = {**kept.get("heard", {}), str(facts["evidence"]): facts}
            kept["heard"] = dict(list(written.items())[-KEPT:])
        if answer is not None:
            kept["owed_said"] = {"to": heard.event, "text": cut(answer)}
    kept["settled"] = [*kept.get("settled", []), name][-KEPT:]
    matrix.keep(path, kept)  # before it is sent: no model is asked twice for it
    if kept.get("owed_said"):
        _deliver(ask, token, own, kept, path)
    return answer is not None


def one_pass(
    ask: client.Ask, token: str, there: Mapping[str, str], kept: dict[str, Any],
    respond: Respond, now: float,
) -> int:
    """Read what the keeper has passed on since the last pass and settle each thing once;
    how many of them he was answered for. `kept` is changed in place and written after
    each one."""
    path = Path(there["state"])
    before = (kept.get("hand_in"), kept.get("hall"))
    own, hall = rooms(ask, token, there, kept, now)
    if (own, hall) != before:
        log.info("The door: hand-in room %s, door room %s", own, hall)
        matrix.keep(path, kept)
    if own is None or hall is None:
        return 0
    if kept.get("owed_said"):  # an answer made and not yet sent: send it, ask nothing again
        _deliver(ask, token, own, kept, path)
    done = 0
    since = kept.get("passed_on")
    for _ in range(client.PAGES):
        events, end = client.messages(ask, token, own, since, [contract.SAID_EVENT], PAGE)
        for name, told in passed_on(events, there["keeper"]):
            if name not in kept.get("settled", []):
                done += _settle(ask, token, there, own, hall, kept, path, name, told, respond)
        if not end or end == since:
            return done
        since = kept["passed_on"] = end
        matrix.keep(path, kept)
    raise client.DoorError(f"the hand-in room has no end after {client.PAGES} pages")
