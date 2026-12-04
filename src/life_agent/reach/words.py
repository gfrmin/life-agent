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
passed over. A task made from his words carries an identity made from his event.

NEW WORDS FOR AN EARLIER MESSAGE (an edit) are his correction of it. They are answered as
new words, and jarvis is told the identities his earlier wordings were answered under: the
message they replace, and every other change to it the door lists. Those are read from the
door each time and not remembered, so a lost file changes nothing. A task made from the new
words takes the place of whichever of them is still an open task, and is put where he had
put that one: "pay him 200", corrected to "2000", leaves one task, and it says 2000. Only a
task takes a task's place: a correction that is no task ("done 3") leaves the earlier one.

WHAT IT ANSWERED BEFORE IT KEPT A RECORD IS HISTORY. With no record of reading its hand-in
room (its first coming in, or a file that was lost), it asks the door for the last answer
jarvis handed the keeper there, and writes down which message of his that answered
(``answered_to``) and when the door took it (``words_since``, the door's own clock; 0
when it has never answered). The room is then read in its order: everything up to and
including what the keeper passed on of that message is settled unread and unanswered. It
was dealt with once already, and "done 3" must not be done again. Everything after it is
new, however long it has waited, and so is anything the keeper passed on after that answer
went. The door's record of jarvis's own answers is what is trusted: no clock of this
box's, and nothing it has to have seen itself, so a pass that broke as it first came in
changes nothing. What it cannot know: words it acted on whose answer never reached the
door, just before the file was lost, are acted on again.

Until the keeper has made jarvis its room and let it into the door room, nothing is read
and nothing is wrong: it looks again once a minute. A room it knew and can no longer ask
about (the door says 403 or 404) is looked for afresh, as one it never knew.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from life_agent.reach import door, matrix
from life_agent.reach.keeper import client, contract

log = logging.getLogger("jarvis.door.words")

PAGE = 50  # how many of the keeper's events are asked for at once
KEPT = 500  # how many settled events, and how many things he said, are remembered
ANSWERS = 20  # how many of its latest answers are asked for, to find the last
LOOK_EVERY_S = 60.0  # how often a room the keeper has not made yet is looked for
UNCHECKED = "Not taken: I could not check that these words were yours. Say it again?"


class HandBackError(Exception):
    """Raised by `respond` for words in the door room that are not jarvis's work: they are
    handed back to the keeper (``in.gfrm.door.pass``), which passes them on to whoever is
    next, and jarvis says nothing. Only while jarvis is not the door's fallback: the keeper
    refuses a fallback's hand-back, so jarvis.py raises it only when JARVIS_DOOR_PASSES is on."""
CUT = "\n[cut]"
# respond(his words, the task's identity, the keeper's line on what they were about, the
# identities his earlier wordings of the same message were answered under: none when these
# words replace nothing; whether he wrote it in answer to a message of the room's)
Respond = Callable[[str, str, "str | None", "tuple[str, ...]", bool], str]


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

    def room(known_as: str | None, name: str) -> str | None:
        try:
            return client.my_room(ask, token, me, keeper, known_as, name)
        except client.DoorError as error:
            if known_as is None or error.status not in (403, 404):
                raise
            # a room it knew and may no longer ask about: looked for as one never known,
            # or an invitation back into it would never be taken
            return client.my_room(ask, token, me, keeper, None, name)

    own = room(known[0], contract.room_name(there["account"]))
    hall = room(known[1], client.DOOR_ROOM)
    kept.update({"hand_in": own, "hall": hall, "looked": now})
    return own, hall


def last_answer(ask: client.Ask, token: str, own: str, me: str) -> tuple[str, int]:
    """The last answer jarvis handed the keeper in its hand-in room: (the message of his
    it answered, when the door took it, by the door's clock, in milliseconds); ("", 0)
    when it never has. Only its own events count. A door that cannot say raises: "could
    not look" is never "it has answered nothing"."""
    query = urlencode({
        "dir": "b", "limit": str(ANSWERS), "filter": json.dumps({"types": [contract.REPLY_EVENT]}),
    })
    path = f"{matrix.API}/rooms/{quote(own, safe='')}/messages"  # PII-OK: a URL path on the door
    status, answer = ask("GET", f"{path}?{query}", None, token)
    chunk = answer.get("chunk") if status == 200 and isinstance(answer, Mapping) else None
    if not isinstance(chunk, list):
        raise client.DoorError(f"the door did not list jarvis's answers (status {status})", status)
    mine = [
        event
        for event in chunk
        if isinstance(event, Mapping)
        and event.get("type") == contract.REPLY_EVENT
        and event.get("sender") == me
    ]
    if not mine:
        return "", 0
    last = max(mine, key=lambda event: _ms(event.get("origin_server_ts")))
    answer_read = contract.replied(last.get("content"))[0]
    # an answer of its own that cannot be read still says when: "?" is no message of his
    return (answer_read[0] if answer_read else "?"), _ms(last.get("origin_server_ts"))


def earlier_wordings(heard: contract.Said, read: Mapping[str, object]) -> tuple[str, ...]:
    """The identities his earlier wordings of the same message were answered under: that
    of the message these words replace, and of every other change to it the door lists.
    None when these words replace nothing. What the door lists is only ever looked up as a
    task's identity, so an event that is no wording of his finds nothing."""
    if not heard.replaces:
        return ()
    newer = read.get("newer")
    others = [
        one.get("event_id") for one in (newer if isinstance(newer, list) else [])
        if isinstance(one, Mapping)
    ]
    events = dict.fromkeys(
        e for e in (heard.replaces, *others) if isinstance(e, str) and e != heard.event
    )
    return tuple(matrix.identity_of(event) for event in events)


def is_reply(heard: contract.Said, read: Mapping[str, object]) -> bool:
    """Whether he wrote these words in answer to a message, as the door itself shows his
    event: never by the keeper's line on what they were about (`about`), which may be filed
    and never acted on (contract.said). A change of wording is what the message it changes
    was: an edit names no message it answers. An event that cannot be read is taken for a
    reply: it is told so, where taken for free words it would be filed as a task."""
    event = read.get("first" if heard.replaces else "said")
    words = contract.spoken(event.get("content")) if isinstance(event, Mapping) else None
    return words is None or bool(words.answers)


def passed_on(events: list[Mapping[str, Any]], keeper: str) -> list[tuple[str, Any, int]]:
    """(the keeper's event, what it says he said, when the door took it, in milliseconds)
    for each thing the keeper passed on, in order. Only the keeper passes his words on:
    anybody else's event is not one."""
    return [
        (event["event_id"], event.get("content"), _ms(event.get("origin_server_ts")))
        for event in events
        if event.get("type") == contract.SAID_EVENT
        and event.get("sender") == keeper
        and isinstance(event.get("event_id"), str)
    ]


def _ms(stamp: object) -> int:
    return stamp if type(stamp) is int else 0


def judge(
    ask: client.Ask, token: str, there: Mapping[str, str], own: str, hall: str,
    told: object, recorded: Mapping[str, Mapping[str, object]],
) -> tuple[str, str, dict[str, object], Mapping[str, object]]:
    """(verdict, why, what to write down, what was read) for one thing the keeper passed
    on, after reading the door room. What the door will not show jarvis (403) cannot be
    checked, and is "no". A door that is unwell raises, and the pass is made again."""
    try:
        read = client.read_said(
            ask, token, contract, told, own_room=own, door_room=hall, me=there["me"]
        )
    except client.DoorError as error:
        if error.status != 403:
            raise
        return "no", "the door will not show it to jarvis", {}, {}
    verdict, why, facts = contract.believed_said(
        told, read, agent(there["account"]), me=there["me"], guy=there["owner"],
        keeper=there["keeper"], own_room=own, door_room=hall, recorded=recorded,
    )
    return verdict, why, facts, read


def answer_to(
    verdict: str, heard: contract.Said, facts: Mapping[str, object], respond: Respond,
    earlier: tuple[str, ...] = (), reply: bool = False,
) -> str | None:
    """What he is told about one thing he said, or None when nothing is said: words that
    hold are answered as jarvis answers; words that cannot be checked are said to be so;
    a reaction, and words he took back, changed, or was answered for before, get no line.
    `earlier` is what his earlier wordings of the same message were answered under, `reply`
    whether he wrote it in answer to a message."""
    if verdict in ("no", "late"):
        return UNCHECKED if heard.kind == "words" else None
    if verdict != "record" or heard.kind != "words":
        return None
    about = facts.get("keeper_says_about")
    identity = matrix.identity_of(heard.event)
    return respond(
        heard.text, identity, about if isinstance(about, str) else None, earlier, reply
    )


def _deliver(
    ask: client.Ask, token: str, own: str, kept: dict[str, Any], path: Path
) -> None:
    """Hand the keeper the answer that is written down as owed, and write down that it
    went. One the door will never take is let go, and said in the log: the keeper tells
    him after a day that jarvis has not answered. A door that is down raises, and the
    next pass sends the same words."""
    owed = kept["owed_said"]
    try:
        if owed.get("pass"):
            client.hand(
                ask, token, own, contract.PASS_EVENT, client.name_for("pass", owed["to"]),
                contract.handed_back(owed["to"]),
            )
        else:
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
        if told is not None:
            log.warning("The keeper passed on something that cannot be read (%s)", name)
        answer = None
    else:
        verdict, why, facts, read = judge(
            ask, token, there, own, hall, told, kept.get("heard", {})
        )
        log.info("Door words %s: %s%s", heard.event, verdict, f" ({why})" if why else "")
        try:
            answer = answer_to(
                verdict, heard, facts, respond, earlier_wordings(heard, read),
                is_reply(heard, read),
            )
        except HandBackError:
            log.info("Door words %s: not jarvis's work, handed back", heard.event)
            answer, kept["owed_said"] = None, {"to": heard.event, "pass": True}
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
    if "words_since" not in kept:
        # no record of reading this room: what was passed on up to the message jarvis last
        # answered in it was dealt with once already (none, when it first comes in)
        answered, went = last_answer(ask, token, own, there["me"])
        kept.update({"words_since": went} | ({"answered_to": answered} if answered else {}))
        matrix.keep(path, kept)
    if kept.get("owed_said"):  # an answer made and not yet sent: send it, ask nothing again
        _deliver(ask, token, own, kept, path)
    done = 0
    since = kept.get("passed_on")
    for _ in range(client.PAGES):
        events, end = client.messages(ask, token, own, since, [contract.SAID_EVENT], PAGE)
        for name, told, at in passed_on(events, there["keeper"]):
            if name in kept.get("settled", []):
                continue
            if "answered_to" in kept and at > int(kept["words_since"]):
                del kept["answered_to"]  # passed on after its last answer went: new from here
            if "answered_to" in kept:
                log.info("Passed on up to what jarvis last answered (%s): history", name)
                if isinstance(told, Mapping) and told.get("event") == kept["answered_to"]:
                    del kept["answered_to"]  # the one it last answered: what follows is new
                told = None  # settled unread: it was dealt with once already
            done += _settle(ask, token, there, own, hall, kept, path, name, told, respond)
        if not end or end == since:
            return done
        since = kept["passed_on"] = end
        matrix.keep(path, kept)
    raise client.DoorError(f"the hand-in room has no end after {client.PAGES} pages")
