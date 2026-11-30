"""The one contract by which an agent hands the keeper what needs the owner (business-ops#49).

Everything here is plain data in and plain data out: it reads no clock, no file and no
server. The keeper (`run`) and every agent use these same functions, so what an agent
handed in, what the keeper showed and what an answer is later checked against cannot
drift apart.

WHO MAY HAND IN. `agents.toml` names each agent: the name its items are shown under, its
account on the door, the letters its item ids start with, and which of its kinds may
ring the owner's phone. No two agents share an account, and no agent's letters begin another's,
so an id belongs to exactly one agent. The keeper takes an item only from the account
that owns its letters, in that agent's own room.

AN ITEM is data, never text for the keeper to interpret: an id the agent never uses
twice, a kind, who or what it is about, why it needs him, the full text he rules on, the
answers allowed and when an answer stops counting. `item` reads it strictly and NEVER
RAISES, whatever it is handed: one agent's malformed item must be a refusal, not the
end of the keeper's pass for every agent. And no item it accepts is too large for the
door to take as one message.

WHAT HE IS SHOWN is one plain-text message built from the item by `shown`, and nothing
else. No formatted body, so nothing a client renders as a link or a command. An empty
`m.mentions`, so no word inside customer text can ring his phone the way "@room" would
(a client that sees `m.mentions` does not go looking through the body). A kind the agent
may ring him with is sent as a message and names him; every other item is a notice,
which the default rules of every client leave silent.

THE HASH. `sha256` is of the shown text. The agent recomputes it from its own item before
it believes any answer, so a keeper that showed him something else cannot get that
something else approved.

AN ITEM'S LIFE is `MOVES`: seven states, ten moves, each made by the keeper or by the
agent and by nobody else. `done`, `withdrawn` and `expired` are final. The keeper built
first only shows and withdraws; the table is whole from the start so that no later verb
has to change what an earlier one meant.

AN ANSWER IS A TAP: a reaction of the owner's to the item's own message, with the one emoji
`TAPS` gives that answer. A reaction binds to one event and an item is never edited, so
what he tapped is what he was shown. `tapped` reads a reaction, `standing` says what the
taps still on an item come to (one answer, none, or two different ones, which is none),
and `expiry` says when a tap stops counting. An answer `TAPS` has no emoji for cannot be
given yet: each is added when the first verb needs it. The shapes were read from the
live door on 2026-11-23: a reaction carries `m.relates_to` with `rel_type`
`m.annotation`, the event and the key; a removed one reads back with empty content.

THE AGENT BELIEVES NOTHING IT HAS NOT READ. The keeper tells an agent which item was
answered, by which event of the owner's, and which of the agent's own events handed the item
in. The agent then reads all three from the door itself and puts them to `believed`: the
item is one it handed in, in its own room; the tap is the owner's, in the door room, still
standing, and gives that answer; what he tapped is the keeper's message, and the whole of
it is exactly what `message` makes of the agent's own item (not its text alone: a
formatted body beside the right text is what a client would show him instead); it was
never edited, and nothing has been removed from the door room since it was shown but by
the owner himself (an edit shown to him and then removed leaves no edit to find); the agent has
been in the door room since before the item was shown (what was sent while it was out it
is never shown, so an edit made then would be one it could not find: tried against the
live door, 2026-11-23, which also stamps every event itself whatever time its sender
asks for, and lets nobody write another account's membership); no second, different
answer of his stands on it; the tap came within the item's time; and the agent has not
withdrawn the item (a changed draft is a new item, and a tap on the old one approves
nothing). Only then does it write the answer down, as `mx:<the tap's event id>`, and tell
the keeper the item is recorded (`MOVE_EVENT`). So a keeper that is wrong can lose or
delay an answer. It cannot make one.

HE MAY ALSO ANSWER IN WORDS, OR SAY ANYTHING AT ALL. A message of his in the door room is
read by `spoken`: its words, the message it replies to, the earlier message it replaces.
The keeper passes it on to one agent (`said`) and never drops it. A reply to an item goes
to that item's agent, by the id of the message he replied to. Anything else goes to the
agent a chooser names from what the words say, and to the fallback when the chooser names
nobody. An agent handed words that are not its work hands them back (`handed_back`). A
reaction that is no answer's tap is passed on the same way, as what it is. The keeper
marks his message with where it went (`mark`) and shows the agent's answer under it
(`answer_shown`): both are silent, and the keeper removes nothing from the door room.

WHO TAKES WORDS is `agents.toml` again: `words`, with one line of `takes`; one `fallback`;
and one agent that `chooses`, which can do nothing else. `ack_any` makes any response of
his to an agent's item the answer "ack": for a ring, where all there is to learn is that
he saw it.

BEING HANDED WORDS IS NOT LEAVE TO ACT ON THEM. `believed_said` holds words to what a tap
is held to: his, in the door room, standing, and the newest he wrote; the room as it was
since he said them (the agent in it since before, and nothing taken out of it but by
him: a change of his words that somebody else removed is listed nowhere else); and, on an
item, an answer to the keeper's message of the agent's own item, whole and never edited.
That free words are an agent's work nobody can check, so what words may do is each
agent's own rule.

WHO READS THE DOOR ROOM. An agent can check an answer only if it can read the room the
answer was given in. `reads_door` in `agents.toml` lets an agent in, and an agent without
it cannot ask for an answer at all. Before the first agent is let in the keeper sets the
room's levels (`quiet`) so that only the owner and the keeper can say anything there: an agent
reads, and can send nothing, invite nobody and remove nothing (tried against the live
door, 2026-11-23).

Standard library only.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

# The two kinds of event an agent sends in its own room with the keeper.
ITEM_EVENT = "in.gfrm.door.item"
WITHDRAW_EVENT = "in.gfrm.door.withdraw"
# What the keeper sends an agent, in the agent's room, when the owner has answered its item.
ANSWER_EVENT = "in.gfrm.door.answer"
# What an agent sends the keeper when it has moved its own item on: it wrote the answer
# down (recorded), acted on it (done), or found the answer came too late (expired).
MOVE_EVENT = "in.gfrm.door.move"
# The moves an agent reports, and whether each names the answer (the tap) it is about.
AGENT_MOVES: Mapping[str, bool] = {"recorded": True, "expired": True, "done": False}
# What the keeper sends an agent, in the agent's room, when the owner has said something
# that is the agent's to read: words he typed, or a reaction that is no answer's tap. The
# chooser is sent the same, with the agents it may name.
SAID_EVENT = "in.gfrm.door.said"
# What an agent sends the keeper about something he said that it was handed: its answer,
# to be shown under his message, or that the words are not its work.
REPLY_EVENT = "in.gfrm.door.reply"
PASS_EVENT = "in.gfrm.door.pass"
# What the chooser sends the keeper: the agent whose work his words are, or NOBODY.
CHOICE_EVENT = "in.gfrm.door.choice"
NOBODY = "none"
SAID_KINDS = ("words", "reaction")
# How much of what he typed is passed on, and how much of an agent's answer is shown.
SAID_CHARS, SAID_BYTES = 4000, 12000
REPLY_CHARS, REPLY_BYTES = 2000, 6000
TAKES_CHARS = 300  # an agent's one line on whose work his words are
ABOUT_CHARS = 200  # the keeper's one line on what his words were said about
KEY_CHARS = 40  # a reaction's key: an emoji, or a few of them
EYES = "\U0001f440"  # the keeper's mark on a message of his it has passed on
# Where a shown message says which item it is, and the hash of its text.
MARK = "in.gfrm.door"
# The tap each answer is given with. Only these answers can be given yet.
TAPS: Mapping[str, str] = {"ack": "\U0001f44d"}  # thumbs up
# A phone may send the same emoji with a presentation mark or a skin tone after it.
TAP_NOISE_RE = re.compile("[\ufe0e\ufe0f\U0001f3fb-\U0001f3ff]")
EXPIRY_S = 72 * 3600  # how long after it is shown an item can be answered, unless it says
# The level an account needs to say anything in the door room once agents read it. The owner is
# given it; an agent stays at 0. Only the room's maker (the keeper) invites.
SPEAKS, INVITES = 10, 100
EVENT_ID_RE = re.compile(r"\$[A-Za-z0-9_+/=-]{1,254}")

FINAL = frozenset({"done", "withdrawn", "expired"})
# (from, to): who makes the move. Nothing else is a move.
MOVES: Mapping[tuple[str, str], str] = {
    ("raised", "shown"): "keeper",
    ("raised", "withdrawn"): "agent",
    ("raised", "expired"): "keeper",
    ("shown", "answered"): "keeper",
    ("shown", "withdrawn"): "agent",
    ("shown", "expired"): "keeper",
    ("answered", "shown"): "keeper",
    ("answered", "recorded"): "agent",
    ("answered", "expired"): "agent",
    ("recorded", "done"): "agent",
}
STATES = frozenset(state for move in MOVES for state in move)

LOCALPART_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")
# Capital letters, and a dash if the agent's ids read better with one: D, A, T, I-.
LETTERS_RE = re.compile(r"[A-Z]{1,3}-?")
# What follows the letters: a name a file or a txn id can also carry.
REST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}")
WORD_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")
STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
ADDRESS_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
LIMITS = {"about": 120, "why": 300, "text": 16000}
# A message the door will take is 65,536 bytes at most, all told. The text is held well
# under that, in bytes, so that no item can be one the keeper is unable to show.
TEXT_BYTES = 32000
NAMED_UNKNOWN = 5  # how many unknown fields a refusal names before it counts the rest


@dataclass(frozen=True)
class Agent:
    key: str  # its name in agents.toml
    name: str  # what its items are shown under
    account: str  # its account on the door, without the server's name
    letters: str  # what its item ids start with
    urgent: frozenset[str]  # the kinds that may ring him
    reads_door: bool = False  # is it let into the door room, to check his answers itself
    words: bool = False  # does it take what he says in words
    takes: str = ""  # one line: what of his words is this agent's work
    fallback: bool = False  # is it where words go that are no agent's work
    chooses: bool = False  # is it the one that says whose work his words are
    ack_any: bool = False  # is any reply or reaction of his to its item the answer "ack"


# What an agent's table may say, and which of it is a switch: true or false, false unless said.
SWITCHES = ("reads_door", "words", "fallback", "chooses", "ack_any")
SETTINGS = frozenset({"name", "account", "letters", "urgent", "takes", *SWITCHES})


@dataclass(frozen=True)
class Spoken:
    """A text message of his, as `spoken` reads it."""

    text: str
    answers: tuple[str, ...]  # the events it is a reply to, the nearest first
    replaces: str | None  # the earlier message of his that these words replace


@dataclass(frozen=True)
class Said:
    """Something he said, as the keeper passes it on (`said`, `said_read`)."""

    event: str  # his event in the door room
    kind: str  # "words", or "reaction" for a reaction that is no answer's tap
    text: str  # his words, or the reaction's key
    item: str | None = None  # the item it answers, when it answers one of this agent's
    handed: str | None = None  # the agent's own event that handed that item in
    replaces: str | None = None  # the earlier message of his that these words replace
    about: str | None = None  # what he said it about, when that is another agent's item:
    # the keeper's own line, never his words and never checked
    among: tuple[str, ...] = ()  # to the chooser only: the agents it may name
    after: tuple[str, str, str] | None = None  # to the chooser only: (his earlier
    # message these words answer, what it said, the agent it went to)


@dataclass(frozen=True)
class Item:
    id: str
    kind: str
    about: str
    why: str
    text: str
    answers: tuple[str, ...]
    words: bool  # is a reply in words taken as an answer
    expires: str | None  # when an answer stops counting, or None for the keeper's default


def room_name(key: str) -> str:
    """What the keeper calls the room it makes for an agent, and what the agent looks for."""
    return f"hand-in: {key}"


def move(state: str, to: str, who: str) -> str | None:
    """What is wrong with this move, or None when the table has it and `who` may make it."""
    if state not in STATES or to not in STATES:
        return f"no such state: {state if state not in STATES else to}"
    maker = MOVES.get((state, to))
    if maker is None:
        return f"an item that is {state} cannot become {to}"
    if maker != who:
        return f"only the {maker} moves an item from {state} to {to}"
    return None


def agents(raw: Mapping[str, object]) -> tuple[dict[str, Agent], list[str]]:
    """The agents `agents.toml` names: ({key: Agent}, what is wrong). With anything wrong
    there are no agents at all: a keeper that half-knows who may speak takes nothing."""
    table = raw.get("agents")
    if not isinstance(table, Mapping) or not table:
        return {}, ["agents.toml names no agent ([agents.<key>])"]
    problems: list[str] = []
    found: dict[str, Agent] = {}
    for key, entry in table.items():
        if not isinstance(entry, Mapping):
            problems.append(f"agent {key}: not a table")
            continue
        unknown = sorted(set(entry) - SETTINGS)
        name, account = entry.get("name"), entry.get("account")
        letters, urgent = entry.get("letters"), entry.get("urgent", [])
        on = {switch: entry.get(switch, False) for switch in SWITCHES}
        takes = entry.get("takes", "")
        wrong = [
            *(f"does not know the setting {k!r}" for k in unknown),
            *(["has no name"] if not (isinstance(name, str) and _one_line(name, 40)) else []),
            *(
                ["its account is not lower-case letters, digits and '-'"]
                if not (isinstance(account, str) and LOCALPART_RE.fullmatch(account))
                else []
            ),
            *(
                ["its letters are not one to three capitals, with or without a dash"]
                if not (isinstance(letters, str) and LETTERS_RE.fullmatch(letters))
                else []
            ),
            *(
                ["its urgent kinds are not a list of lower-case words"]
                if not (
                    isinstance(urgent, list)
                    and all(isinstance(k, str) and WORD_RE.fullmatch(k) for k in urgent)
                )
                else []
            ),
            *(
                f"'{switch}' is not true or false"
                for switch in SWITCHES
                if type(on[switch]) is not bool
            ),
            *(
                ["its key is not lower-case letters, digits and '-', or is 'none'"]
                if not (isinstance(key, str) and LOCALPART_RE.fullmatch(key) and key != NOBODY)
                else []
            ),
            *(
                [f"'takes' is not one line of up to {TAKES_CHARS} characters, with no address"]
                if not (
                    isinstance(takes, str)
                    and (
                        not takes
                        or (_one_line(takes, TAKES_CHARS) and not ADDRESS_RE.search(takes))
                    )
                )
                else []
            ),
        ]
        # what the settings say together is looked at only once each of them reads
        wrong = wrong or _together(on, takes, urgent)
        if wrong:
            problems += [f"agent {key}: {what}" for what in wrong]
            continue
        found[key] = Agent(key, name, account, letters, frozenset(urgent), takes=takes, **on)
    listed = list(found.values())
    for i, one in enumerate(listed):
        for other in listed[i + 1 :]:
            if one.account == other.account:
                problems.append(f"agents {one.key} and {other.key} share the account {one.account}")
            if one.letters.startswith(other.letters) or other.letters.startswith(one.letters):
                problems.append(
                    f"agents {one.key} and {other.key}: the letters {one.letters} and"
                    f" {other.letters} could begin the same id"
                )
    for what, held in (
        ("fallback", [a.key for a in listed if a.fallback]),
        ("chooser", [a.key for a in listed if a.chooses]),
    ):
        if len(held) > 1:
            problems.append(f"agents {' and '.join(held)} are each the {what}: there is one")
    return ({} if problems else found), problems


def _together(on: Mapping[str, bool], takes: str, urgent: list) -> list[str]:
    """What is wrong with an agent's settings taken together."""
    wrong = []
    if on["words"] and not on["reads_door"]:
        wrong.append("it takes his words but is not let into the door room to check them")
    if on["ack_any"] and not on["reads_door"]:
        wrong.append("'ack_any' needs 'reads_door': the agent checks his answer itself")
    if on["words"] != bool(takes):
        wrong.append("an agent that takes words says what in 'takes', and no other agent does")
    if on["fallback"] and not on["words"]:
        wrong.append("the fallback is an agent that takes words")
    if on["chooses"] and (any(on[s] for s in SWITCHES if s != "chooses") or urgent):
        wrong.append("the chooser only chooses: no words, no door room, nothing urgent")
    return wrong


def owner(item_id: object, known: Mapping[str, Agent]) -> Agent | None:
    """The one agent whose letters begin this id, when what follows them is a name."""
    if not isinstance(item_id, str):
        return None
    for agent in known.values():
        if item_id.startswith(agent.letters) and REST_RE.fullmatch(item_id[len(agent.letters) :]):
            return agent
    return None


def item(content: object, agent: Agent) -> tuple[Item | None, list[str]]:
    """The item an agent handed in, read strictly: (Item, []) or (None, what is wrong).
    Nothing is repaired: an item that is nearly right is not shown as something else."""
    if not isinstance(content, Mapping):
        return None, ["the item is not a table of fields"]
    known = {"id", "kind", "about", "why", "text", "answers", "words", "expires"}
    unknown = sorted(str(key) for key in set(content) - known)
    problems = [f"unknown field {key[:40]!r}" for key in unknown[:NAMED_UNKNOWN]]
    if len(unknown) > NAMED_UNKNOWN:
        problems.append(f"and {len(unknown) - NAMED_UNKNOWN} more unknown fields")
    item_id, kind = content.get("id"), content.get("kind")
    answers, words, expires = (
        content.get("answers", []),
        content.get("words", False),
        content.get("expires"),
    )
    rest = item_id[len(agent.letters) :] if isinstance(item_id, str) else ""
    if not (
        isinstance(item_id, str) and item_id.startswith(agent.letters) and REST_RE.fullmatch(rest)
    ):
        problems.append(f"the id is not {agent.letters} and then a name")
    if not (isinstance(kind, str) and WORD_RE.fullmatch(kind)):
        problems.append("the kind is not one lower-case word")
    for field in ("about", "why"):
        value = content.get(field)
        if not (isinstance(value, str) and _one_line(value, LIMITS[field])):
            problems.append(f"'{field}' is not one line of 1 to {LIMITS[field]} characters")
    about = content.get("about")
    if isinstance(about, str) and ADDRESS_RE.search(about):
        problems.append("'about' holds an address: say who or what in words")
    text = content.get("text")
    if not (
        isinstance(text, str)
        and text.strip()
        and len(text) <= LIMITS["text"]
        and len(text.encode(errors="replace")) <= TEXT_BYTES
        and _printable(text)
    ):
        problems.append(
            f"'text' is not 1 to {LIMITS['text']} printable characters ({TEXT_BYTES} bytes at most)"
        )
    # each answer is seen to be a word BEFORE they are compared: a list or a table among
    # them cannot be compared at all, and must be refused, not crash the keeper
    if not (
        isinstance(answers, list)
        and all(isinstance(a, str) and WORD_RE.fullmatch(a) for a in answers)
        and len(answers) == len(set(answers)) <= 6
    ):
        problems.append("'answers' is not a list of up to six different lower-case words")
    if not isinstance(words, bool):
        problems.append("'words' is not true or false")
    if not (expires is None or (isinstance(expires, str) and _seconds(expires) is not None)):
        problems.append("'expires' is not a time like 2026-11-25T07:00:00Z")
    if problems:
        return None, problems
    return Item(item_id, kind, about, content["why"], text, tuple(answers), words, expires), []


def shown(it: Item, agent: Agent) -> str:
    """The text the owner is shown for this item: the whole of it, and the only thing hashed."""
    head = f"{it.id} · {agent.name} · {it.kind}"
    taps = [f"{a} (tap {TAPS[a]})" if a in TAPS else a for a in it.answers]
    answer = ", ".join(taps) + (" or a reply in words" if it.words else "")
    foot = f"\n\nAnswers: {answer}" if it.answers else ("\n\nAnswer in words." if it.words else "")
    return f"{head}\n{it.about}\nWhy: {it.why}\n\n{it.text.strip()}{foot}"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def rings(it: Item, agent: Agent) -> bool:
    return it.kind in agent.urgent


def message(it: Item, agent: Agent, guy: str) -> dict[str, object]:
    """The door-room message for an item: plain text, marked with its id and hash. A kind
    the agent may ring him with is a message that names him; anything else is a notice
    with no mention at all."""
    return _message(it, agent, guy, rings(it, agent))


def _message(it: Item, agent: Agent, guy: str, loud: bool) -> dict[str, object]:
    text = shown(it, agent)
    return {
        "msgtype": "m.text" if loud else "m.notice",
        "body": text,
        "m.mentions": {"user_ids": [guy]} if loud else {},
        MARK: {"item": it.id, "sha256": sha256(text)},
    }


def withdrawn(item_id: str, agent: Agent) -> dict[str, object]:
    """The line that says an item no longer needs him. Always a notice."""
    return {
        "msgtype": "m.notice",
        "body": f"{item_id} · {agent.name} · no longer needs you",
        "m.mentions": {},
        MARK: {"withdrawn": item_id},
    }


def tap_word(key: object) -> str | None:
    """The answer this reaction key gives, or None when it is no answer's tap."""
    if not isinstance(key, str):
        return None
    plain = TAP_NOISE_RE.sub("", key)
    return next((word for word, tap in TAPS.items() if tap == plain), None)


def tapped(content: object) -> tuple[str, str] | None:
    """(the event reacted to, the answer its key gives) for a reaction's content, or None:
    for anything that is not a reaction, a removed one (its content is empty), and a key
    that is no answer's tap."""
    relates = content.get("m.relates_to") if isinstance(content, Mapping) else None
    if not (isinstance(relates, Mapping) and relates.get("rel_type") == "m.annotation"):
        return None
    target, word = relates.get("event_id"), tap_word(relates.get("key"))
    return (target, word) if isinstance(target, str) and target and word else None


def reacted(content: object) -> tuple[str, str] | None:
    """(the event reacted to, the key) for any reaction's content, or None: for anything
    that is not a reaction, and a removed one (its content is empty)."""
    relates = content.get("m.relates_to") if isinstance(content, Mapping) else None
    if not (isinstance(relates, Mapping) and relates.get("rel_type") == "m.annotation"):
        return None
    target, key = relates.get("event_id"), relates.get("key")
    if not (isinstance(target, str) and EVENT_ID_RE.fullmatch(target)):
        return None
    return (target, key) if isinstance(key, str) and 0 < len(key) <= KEY_CHARS else None


def spoken(content: object) -> Spoken | None:
    """What a message's content says in plain text, what it is a reply to, and what it
    replaces; or None for anything that is not text he typed: a picture, a file, a voice
    note, a removed message (its content is empty), or no words at all.

    A REPLY names the message it answers. In a thread it names the thread's first message
    too, and a client that only fills the reply in for clients without threads says so
    ("is_falling_back"): that one is no reply of his, and only the thread's first message
    counts. AN EDIT is a message of its own that replaces an earlier one: its words are
    its new content's, and what it answers is what the earlier message answered, which
    this function cannot know."""
    if not isinstance(content, Mapping):
        return None
    relates = content.get("m.relates_to")
    relates = relates if isinstance(relates, Mapping) else {}
    replaces = None
    if relates.get("rel_type") == "m.replace":
        replaces, content, relates = relates.get("event_id"), content.get("m.new_content"), {}
        if not (
            isinstance(content, Mapping)
            and isinstance(replaces, str)
            and EVENT_ID_RE.fullmatch(replaces)
        ):
            return None
    body = content.get("body")
    if content.get("msgtype") != "m.text" or not isinstance(body, str):
        return None
    to = relates.get("m.in_reply_to")
    to = to.get("event_id") if isinstance(to, Mapping) else None
    first = relates.get("event_id") if relates.get("rel_type") == "m.thread" else None
    if first is not None and relates.get("is_falling_back") is True:
        to = None
    answers = tuple(
        dict.fromkeys(e for e in (to, first) if isinstance(e, str) and EVENT_ID_RE.fullmatch(e))
    )
    text = (_unquoted(body) if to in answers else body).strip()
    return Spoken(text, answers, replaces) if text else None


def _unquoted(body: str) -> str:
    """A reply's own words: without the lines an older client puts first to quote what
    is answered ("> " lines, then an empty one)."""
    lines = body.split("\n")
    quoted = 0
    while quoted < len(lines) and lines[quoted].startswith(">"):
        quoted += 1
    if quoted and quoted < len(lines) and not lines[quoted].strip():
        return "\n".join(lines[quoted + 1 :])
    return body


def passable(text: str) -> bool:
    """Is this little enough of what he said to pass on whole. More is never cut: half of
    what he said is something he did not say."""
    return len(text) <= SAID_CHARS and len(text.encode(errors="replace")) <= SAID_BYTES


def said(
    event: str,
    kind: str,
    text: str,
    *,
    item: str | None = None,
    handed: str | None = None,
    replaces: str | None = None,
    about: str | None = None,
    among: tuple[str, ...] | list[str] = (),
    after: tuple[str, str, str] | None = None,
) -> dict[str, object]:
    """What the keeper tells an agent the owner said: his event, whether it is words or a
    reaction, and the words or the key; the agent's item it answers, with the agent's own
    event that handed it in; and the earlier message of his it replaces. The agent
    believes none of it until it has read those events itself (`believed_said`).

    `about` is for words he said on an item that is NOT this agent's (its own agent takes
    no words, or handed them back): one line of the keeper's naming that item, so that
    "buy it" is not passed on as two words about nothing. It is the keeper's say and is
    never checked: an agent may file it beside his words, and may never act on it.

    To the chooser the same, with `among` (the agents it may name) and, when these words
    answer an earlier message of his, `after`: that message, what it said, where it went."""
    return (
        {"event": event, "kind": kind, "text": text}
        | ({"item": item, "handed": handed} if item else {})
        | ({"replaces": replaces} if replaces else {})
        | ({"about": about} if about else {})
        | ({"among": list(among)} if among else {})
        | ({"after": dict(zip(("event", "text", "went"), after, strict=True))} if after else {})
    )


def said_read(content: object) -> Said | None:
    """What the keeper passed on, read strictly, or None."""
    if not isinstance(content, Mapping) or not (
        {"event", "kind", "text"}
        <= set(content)
        <= {"event", "kind", "text", "item", "handed", "replaces", "about", "among", "after"}
    ):
        return None
    event, kind, text = content["event"], content["kind"], content["text"]
    item_id, handed, replaces = (content.get(k) for k in ("item", "handed", "replaces"))
    among, after, about = content.get("among", []), content.get("after"), content.get("about")
    if not (
        _event(event)
        and kind in SAID_KINDS
        and isinstance(text, str)
        and text
        and passable(text)
        and (kind == "words" or len(text) <= KEY_CHARS)
        and ("item" in content) == ("handed" in content)
        and ("item" not in content or (isinstance(item_id, str) and item_id and _event(handed)))
        and ("replaces" not in content or (_event(replaces) and kind == "words"))
        and (
            "about" not in content
            or (isinstance(about, str) and _one_line(about, ABOUT_CHARS) and "item" not in content)
        )
        and isinstance(among, list)
        and all(isinstance(key, str) and LOCALPART_RE.fullmatch(key) for key in among)
        and len(among) == len(set(among))
        and ("among" not in content or among)
    ):
        return None
    if "after" in content:
        if not (isinstance(after, Mapping) and set(after) == {"event", "text", "went"}):
            return None
        earlier, words, went = after["event"], after["text"], after["went"]
        if not (
            _event(earlier)
            and isinstance(words, str)
            and passable(words)
            and isinstance(went, str)
            and (went == NOBODY or LOCALPART_RE.fullmatch(went))
        ):
            return None
        after = (earlier, words, went)
    return Said(event, kind, text, item_id, handed, replaces, about, tuple(among), after)


def reply(to: str, text: str) -> dict[str, object]:
    """What an agent tells the keeper to show under a message of his: its answer."""
    return {"to": to, "text": text}


def replied(content: object) -> tuple[tuple[str, str] | None, str | None]:
    """((his message, the answer), None) for an agent's answer, read strictly, or (None,
    what is wrong). The answer is shown to him, so it is held as an item's text is."""
    if not (isinstance(content, Mapping) and set(content) == {"to", "text"}):
        return None, "an answer names the message of his it answers, and says the answer"
    to, text = content["to"], content["text"]
    if not _event(to):
        return None, "an answer names the message of his it answers"
    if not (
        isinstance(text, str)
        and text.strip()
        and len(text) <= REPLY_CHARS
        and len(text.encode(errors="replace")) <= REPLY_BYTES
        and _printable(text)
    ):
        return None, (
            f"an answer is 1 to {REPLY_CHARS} printable characters ({REPLY_BYTES} bytes at most)"
        )
    return (to, text), None


def handed_back(event: str) -> dict[str, object]:
    """What an agent tells the keeper when something he said is not its work."""
    return {"event": event}


def passed(content: object) -> tuple[str | None, str | None]:
    """(his event, None) for words an agent hands back, read strictly, or (None, what is
    wrong)."""
    if not (
        isinstance(content, Mapping) and set(content) == {"event"} and _event(content["event"])
    ):
        return None, "words are handed back by naming his event and nothing else"
    return content["event"], None


def choice(event: str, key: str) -> dict[str, object]:
    """What the chooser tells the keeper: whose work his words are, or NOBODY."""
    return {"event": event, "agent": key}


def chosen(content: object) -> tuple[tuple[str, str] | None, str | None]:
    """((his event, the agent's key or NOBODY), None) for a choice, read strictly, or
    (None, what is wrong). Whether the key is one the chooser was offered is the
    keeper's to check: it knows what it asked."""
    if not (isinstance(content, Mapping) and set(content) == {"event", "agent"}):
        return None, "a choice names his event and an agent, and nothing else"
    event, key = content["event"], content["agent"]
    if not (_event(event) and isinstance(key, str) and LOCALPART_RE.fullmatch(key)):
        return None, "a choice names his event and an agent's key, or 'none'"
    return (event, key), None


def mark(event: str, where: str) -> dict[str, object]:
    """The keeper's mark on a message of his: where it went. A reaction, so it stands on
    the message itself, rings nobody, and is never taken for an answer (an answer is
    his)."""
    return {
        "m.relates_to": {
            "rel_type": "m.annotation",
            "event_id": event,
            "key": f"{EYES} {where}"[:KEY_CHARS],
        }
    }


def under(event: str, body: str, mark: Mapping[str, str]) -> dict[str, object]:
    """One silent line under a message of his: a reply to it, a notice, with no mention."""
    return {
        "msgtype": "m.notice",
        "body": body,
        "m.mentions": {},
        "m.relates_to": {"m.in_reply_to": {"event_id": event}},
        MARK: dict(mark),
    }


def answer_shown(event: str, agent: Agent, text: str) -> dict[str, object]:
    """An agent's answer as he is shown it, under his message and under the agent's name."""
    return under(event, f"{agent.name}: {text.strip()}", {"reply": event, "agent": agent.key})


def _event(value: object) -> bool:
    return isinstance(value, str) and bool(EVENT_ID_RE.fullmatch(value))


def standing(taps: Mapping[str, object]) -> tuple[str | None, str | None, bool]:
    """What the taps still on an item come to: (the answer, the tap that gave it, False),
    (None, None, False) with no tap, and (None, None, True) with two different answers,
    which is no answer until he takes one back. `taps` is {event: [answer, when]}. Of
    several taps of the one answer the earliest gave it."""
    read = sorted(
        (int(value[1]), event, str(value[0]))
        for event, value in taps.items()
        if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[1], int)
    )
    words = {word for _, _, word in read}
    if len(words) != 1:
        return None, None, len(words) > 1
    return read[0][2], read[0][1], False


def expiry(expires: str | None, shown_at: float) -> float:
    """The moment, in seconds, after which a tap on an item no longer counts: the time
    the item names, or EXPIRY_S after it was shown. A time that cannot be read (`item`
    takes none) has already passed: in doubt an answer does not count."""
    if expires is None:
        return shown_at + EXPIRY_S
    return _seconds(expires) or 0.0


def answer(item_id: str, word: str, event: str, handed: str) -> dict[str, object]:
    """What the keeper tells an agent: this item, this answer, the event of the owner's that
    gave it, and the agent's own event that handed the item in. The agent believes none
    of it until it has read those events itself (`believed`)."""
    return {"id": item_id, "answer": word, "event": event, "handed": handed}


def answered(content: object) -> tuple[str, str, str, str] | None:
    """(item id, answer, the tap, the event that handed the item in) of what the keeper
    passed on, read strictly, or None."""
    if not (isinstance(content, Mapping) and set(content) == {"id", "answer", "event", "handed"}):
        return None
    item_id, word, tap, handed = (content[key] for key in ("id", "answer", "event", "handed"))
    if not (
        isinstance(item_id, str)
        and isinstance(word, str)
        and WORD_RE.fullmatch(word)
        and all(isinstance(e, str) and EVENT_ID_RE.fullmatch(e) for e in (tap, handed))
    ):
        return None
    return item_id, word, tap, handed


def moved(content: object) -> tuple[tuple[str, str, str | None] | None, str | None]:
    """((item id, the state it moved to, the tap it is about or None), None) for a move
    an agent reports, read strictly, or (None, what is wrong)."""
    named = set(content) if isinstance(content, Mapping) else set()
    if not {"id", "to"} <= named <= {"id", "to", "event"}:
        return None, "a move names an id, a state, and the answer it is about if it has one"
    item_id, to, event = content["id"], content["to"], content.get("event")
    if not isinstance(item_id, str) or not isinstance(to, str) or to not in AGENT_MOVES:
        return None, f"an agent moves an item to one of: {', '.join(AGENT_MOVES)}"
    if AGENT_MOVES[to] != (isinstance(event, str) and bool(EVENT_ID_RE.fullmatch(event))):
        if AGENT_MOVES[to]:
            return None, f"a move to {to} names the answer it is about"
        return None, f"a move to {to} names no answer"
    return (item_id, to, event), None


def move_told(item_id: str, to: str, event: str | None = None) -> dict[str, object]:
    """What an agent tells the keeper when it has moved its item on."""
    return {"id": item_id, "to": to} | ({"event": event} if event else {})


def evidence(event: str) -> str:
    """The name an agent records an answer under: the event of the owner's that gave it."""
    return f"mx:{event}"


def quiet(levels: Mapping[str, object], speakers: Mapping[str, int] | list[str]) -> dict:
    """The door room's levels once agents are let in to read it: nobody at the default
    level says anything, each of `speakers` may, and only the room's maker invites.
    Everything else is as it was. (A version 12 room does not list its maker: the maker
    stands above every level.)"""
    users = levels.get("users")
    events = levels.get("events")
    users = dict(users) if isinstance(users, Mapping) else {}
    events = dict(events) if isinstance(events, Mapping) else {}
    return {
        **levels,
        "users_default": 0,
        "events_default": max(_level(levels.get("events_default")), SPEAKS),
        "state_default": max(_level(levels.get("state_default")), SPEAKS),
        "invite": INVITES,
        "events": {kind: max(_level(level), SPEAKS) for kind, level in events.items()},
        "users": users | {who: max(_level(users.get(who)), SPEAKS) for who in speakers},
    }


def believed(
    told: object,
    read: Mapping[str, object],
    agent: Agent,
    *,
    me: str,
    guy: str,
    keeper: str,
    own_room: str,
    door_room: str,
    recorded: Mapping[str, Mapping[str, object]],
    withdrawn: frozenset[str] | set[str] = frozenset(),
) -> tuple[str, str, dict[str, object]]:
    """What an agent makes of an answer the keeper passed on: (verdict, why, what to
    write down). `told` is what the keeper said. `read` is what the AGENT then read from
    the door, each as the door gave it and None when the door has no such event:

      "handed"    its own event the keeper says handed the item in
      "tap"       the event the keeper says is the owner's tap
      "message"   the event that tap is on
      "edits"     how many edits the door lists for that message
      "taps"      every reaction the door lists on that message
      "removals"  every removal in the door room since that message
      "joined"    this agent's own membership of the door room

    `recorded` is what it has written down before, by evidence, and `withdrawn` the ids
    of the items it has withdrawn, both from its own record. It reads no clock: a tap is
    in time by the door's own stamps on the message and on the tap.

    WHAT IS WRITTEN DOWN IS THE AGENT'S. An answer found in `recorded` for this item is
    "again" whatever the door says now: it held when it was written, and a tap taken back
    after that changes nothing (there is no move back from recorded). So a pass that died
    between the writing and the telling is finished by the next one (the review of #76).

    The verdicts:
      "record"  everything holds: write it down, then tell the keeper
      "again"   it was written down before, for this item: tell the keeper again
      "gone"    nothing to record, and nobody at fault: he took the tap back, or the
                agent withdrew the item
      "wait"    two different answers of his stand on the item: neither counts until he
                takes one back, so it is looked at again
      "late"    it is his answer to this item, and it came after the item's time
      "no"      it is not his answer to this item as he was shown it: believe none of it
    It never raises, whatever it is handed."""
    try:
        return _believed(
            told, read, agent, me, guy, keeper, own_room, door_room, recorded, withdrawn
        )
    except Exception as error:  # nothing an event holds may end an agent's pass
        return "no", f"it could not be checked ({type(error).__name__})", {}


def _believed(
    told, read, agent, me, guy, keeper, own_room, door_room, recorded, withdrawn
) -> tuple[str, str, dict[str, object]]:
    answer_read = answered(told)
    if answer_read is None:
        return "no", "what the keeper passed on is not an answer", {}
    item_id, word, tap_id, handed_id = answer_read
    before = recorded.get(evidence(tap_id))
    if isinstance(before, Mapping) and (before.get("item"), before.get("answer")) == (
        item_id,
        word,
    ):
        return "again", "", dict(before)
    handed, tap, tapped_on = read.get("handed"), read.get("tap"), read.get("message")
    # the item: one this agent handed in, in its own room, and still as it was
    if not _is(handed, handed_id, ITEM_EVENT, me, own_room):
        return "no", f"{item_id}: the event named is not an item this agent handed in", {}
    it = item(handed.get("content"), agent)[0]
    if it is None or it.id != item_id:
        return "no", f"{item_id}: the event named does not hand in that item", {}
    if word not in it.answers or word not in TAPS:
        return "no", f"{item_id} does not take the answer {word!r}", {}
    if item_id in withdrawn:
        # he may well have tapped before it was withdrawn: no fault, and no answer
        return "gone", f"{item_id}: this agent withdrew it, so it takes no answer", {}
    # the tap: his, in the door room, standing, and giving that answer. For an agent whose
    # items take any response of his as "ack", a reply in words is a tap too.
    any_ack = agent.ack_any and word == "ack"
    if not (
        isinstance(tap, Mapping)
        and tap.get("event_id") == tap_id
        and tap.get("type") in (("m.reaction", "m.room.message") if any_ack else ("m.reaction",))
        and tap.get("sender") == guy
        and tap.get("room_id") == door_room
    ):
        return "no", f"{item_id}: the event named is not a tap of the owner's in the door room", {}
    taken_back = f"{item_id}: he took the tap back before it was written down"
    if _gone(tap):
        # by whom: a tap the keeper removed is not one he took back (the review of #76)
        because = tap["unsigned"]["redacted_because"]
        if isinstance(because, Mapping) and because.get("sender") == guy:
            return "gone", taken_back, {}
        return "no", f"{item_id}: his tap was removed, and not by him", {}
    on = _gives(tap, word, any_ack)
    if not on:
        return "no", f"{item_id}: the tap does not give the answer {word!r}", {}
    tapped_at = _ms(tap.get("origin_server_ts"))
    shown_at, wrong = _as_shown(
        read, it, agent, me, guy, keeper, door_room, on, tapped_at, "tapped"
    )
    if wrong:
        return "no", f"{item_id}: {wrong}", {}
    removals = read["removals"]
    if any(_redacts(removal) == tap_id for removal in removals):
        return "gone", taken_back, {}  # taken back between this agent's two readings
    # one answer of his stands on it, not two different ones
    taps = read.get("taps")
    if not isinstance(taps, list):
        return "no", f"{item_id}: the taps on it could not be listed", {}
    his = {
        found[1]
        for found in (
            tapped(one.get("content"))
            for one in taps
            if isinstance(one, Mapping)
            and one.get("type") == "m.reaction"
            and one.get("sender") == guy
            and not _gone(one)
        )
        if found and found[0] == tapped_on.get("event_id") and found[1] in it.answers
    }
    # (where any response of his is "ack", no second answer can stand beside it)
    if his - {word} and not any_ack:
        return "wait", f"{item_id}: two different answers of his stand on it: neither counts", {}
    facts = {
        "item": item_id,
        "kind": it.kind,
        "answer": word,
        "evidence": evidence(tap_id),
        "shown_at_ms": shown_at,
        "tapped_at_ms": tapped_at,
    }
    # in time, by the door's own stamps
    if tapped_at / 1000 > expiry(it.expires, shown_at / 1000):
        return "late", f"{item_id}: the answer came after its time had passed", facts
    return "record", "", facts


def _gives(tap: Mapping, word: str, any_ack: bool) -> tuple[str, ...]:
    """The events this tap may be on, when it gives that answer; none when it does not.
    A reaction is on one event. A reply in words (taken only where any response of his
    is "ack") names what it answers itself."""
    if tap.get("type") == "m.room.message":
        words = spoken(tap.get("content")) if any_ack else None
        return words.answers if words else ()  # an edit names nothing it answers
    hit = tapped(tap.get("content"))
    if hit and hit[1] == word:
        return (hit[0],)
    any_key = reacted(tap.get("content")) if any_ack else None
    return (any_key[0],) if any_key else ()


def _as_shown(
    read: Mapping[str, object],
    it: Item,
    agent: Agent,
    me: str,
    guy: str,
    keeper: str,
    door_room: str,
    on: tuple[str, ...],
    answered_at: int,
    how: str,
) -> tuple[int, str | None]:
    """(when it was shown, None) when what he answered is this item as he was shown it,
    or (0, what is wrong). `on` is the events his answer may be on, `how` the word for
    how he answered ("tapped", "answered").

    The keeper's message, and the WHOLE of it exactly what `message` makes of this
    agent's own item. The text alone is not enough: a formatted body beside the right
    text, or another kind of message, is what a client shows instead (the review of
    #76). It may ring or not: which kinds ring can change between the showing and the
    answer."""
    shown_as = read.get("message")
    if not (
        isinstance(shown_as, Mapping)
        and shown_as.get("event_id") in on
        and _is(shown_as, shown_as.get("event_id"), "m.room.message", keeper, door_room)
        and shown_as.get("content")
        in (_message(it, agent, guy, True), _message(it, agent, guy, False))
    ):
        return 0, f"what he {how} is not this item as it was handed in"
    shown_at = _ms(shown_as.get("origin_server_ts"))
    if not shown_at or not answered_at:
        return 0, f"the door did not say when it was shown or {how}"
    # this agent has been in the door room since before it was shown: what was sent while
    # it was out, it is never shown
    joined = read.get("joined")
    if not (
        isinstance(joined, Mapping)
        and joined.get("type") == "m.room.member"
        and joined.get("state_key") == me
        and joined.get("room_id") == door_room
        and isinstance(joined.get("content"), Mapping)
        and joined["content"].get("membership") == "join"
        and 0 < _ms(joined.get("origin_server_ts")) < shown_at
    ):
        return 0, "this agent has not been in the door room since before it was shown"
    edits = read.get("edits")
    if not (type(edits) is int and edits == 0):
        return 0, f"what he {how} has been edited"
    # nothing was taken out of the door room since, but by him: an edit that was shown to
    # him and then removed leaves no edit to list (tried against the live door,
    # 2026-11-23), and the keeper removes nothing
    removals = read.get("removals")
    if not isinstance(removals, list) or not all(
        isinstance(removal, Mapping) and removal.get("sender") == guy for removal in removals
    ):
        return 0, "something was removed in the door room after it was shown, not by the owner"
    return shown_at, None


def believed_said(
    told: object,
    read: Mapping[str, object],
    agent: Agent,
    *,
    me: str,
    guy: str,
    keeper: str,
    own_room: str,
    door_room: str,
    recorded: Mapping[str, Mapping[str, object]],
) -> tuple[str, str, dict[str, object]]:
    """What an agent makes of something the keeper says the owner said to it: (verdict,
    why, what to write down). `told` is what the keeper passed on (`said`). `read` is
    what the AGENT then read from the door, each as the door gave it and None when the
    door has no such event:

      "said"      the event the keeper says is his: a message, or a reaction
      "newer"     every event the door lists as replacing that message, or the message
                  it replaces (words only)
      "first"     the message these words replace, when they replace one
      "removals"  every removal in the door room since the message he answered or, when
                  his words answer no item, since he first said them
      "joined"    this agent's own membership of the door room

    and, when they answer one of this agent's items, what `believed` reads for a tap:

      "handed"    its own event the keeper says handed the item in
      "message"   the event his words answer
      "edits"     how many edits the door lists for that message

    `recorded` is what it has written down before, by evidence. It reads no clock.

    WHY AN AGENT WAS HANDED WORDS IS NOT CHECKED HERE, and cannot be: that they answer
    its item is read from the door, but that free words are its work is the chooser's
    guess and the keeper's say. So being handed words is never leave to act on them. What
    they may do is the agent's own rule, and a "yes" counts only where this says which
    item, and so which exact text, it answers.

    The verdicts:
      "record"  they are his words, standing, and (with an item) an answer to this item
                as he was shown it: write them down, then act
      "again"   they were written down before: act on what was written
      "gone"    nothing to act on, and nobody at fault: he took them back, or has
                changed them since, and the newer words come on their own
      "late"    his words on this item, after the item's time
      "no"      not his words, or not on this item as he was shown it: believe none of it
    It never raises, whatever it is handed."""
    try:
        return _believed_said(told, read, agent, me, guy, keeper, own_room, door_room, recorded)
    except Exception as error:  # nothing an event holds may end an agent's pass
        return "no", f"it could not be checked ({type(error).__name__})", {}


def _believed_said(
    told, read, agent, me, guy, keeper, own_room, door_room, recorded
) -> tuple[str, str, dict[str, object]]:
    heard = said_read(told)
    if heard is None or heard.among or heard.after:
        return "no", "what the keeper passed on is not something he said to an agent", {}
    what = heard.item or "what he said"
    before = recorded.get(evidence(heard.event))
    # the same event, the same words, and said on the same item (or on none): words
    # written down as free, passed on again as an answer to an item, are not "again"
    if isinstance(before, Mapping) and (
        before.get("said"),
        before.get("sha256"),
        before.get("item"),
    ) == (heard.event, sha256(heard.text), heard.item):
        return "again", "", dict(before)
    his = read.get("said")
    kind = "m.room.message" if heard.kind == "words" else "m.reaction"
    if not (
        isinstance(his, Mapping)
        and his.get("event_id") == heard.event
        and his.get("type") == kind
        and his.get("sender") == guy
        and his.get("room_id") == door_room
    ):
        return "no", f"{what}: the event named is not his, in the door room", {}
    if _gone(his):
        because = his["unsigned"]["redacted_because"]
        if isinstance(because, Mapping) and because.get("sender") == guy:
            return "gone", f"{what}: he took it back", {}
        return "no", f"{what}: it was removed, and not by him", {}
    said_at = _ms(his.get("origin_server_ts"))
    if heard.kind == "reaction":
        hit = reacted(his.get("content"))
        if hit is None or hit[1] != heard.text or heard.replaces:
            return "no", f"{what}: the keeper passed on another reaction than his", {}
        on: tuple[str, ...] = (hit[0],)
    else:
        words = spoken(his.get("content"))
        if words is None or (words.text, words.replaces) != (heard.text, heard.replaces):
            return "no", f"{what}: the keeper passed on other words than he typed", {}
        on = words.answers
        # words of his that replace these, or replace what these replace, and came later
        first_id = heard.replaces or heard.event
        newer = read.get("newer")
        if not isinstance(newer, list):
            return "no", f"{what}: whether he has changed his words could not be listed", {}
        for one in newer:
            if not isinstance(one, Mapping):
                return "no", f"{what}: whether he has changed his words could not be listed", {}
            relates = one.get("content")
            relates = relates.get("m.relates_to") if isinstance(relates, Mapping) else None
            # ANY replacement of his that is not seen to be older takes these words back:
            # one whose new words cannot be read is still him changing what he said, and
            # in doubt about which came first these do not count
            if (
                isinstance(relates, Mapping)
                and relates.get("rel_type") == "m.replace"
                and relates.get("event_id") == first_id
                and one.get("event_id") != heard.event
                and one.get("sender") == guy
                and one.get("room_id") == door_room
                and not _gone(one)
                and not 0 < _ms(one.get("origin_server_ts")) < said_at
            ):
                return "gone", f"{what}: he has changed his words since, and the newer count", {}
        if heard.replaces:
            # an edit answers what the message it replaces answered
            first = read.get("first")
            if not _is(first, heard.replaces, "m.room.message", guy, door_room):
                return "no", f"{what}: the message these words replace is not his", {}
            earlier = spoken(first.get("content"))
            on = earlier.answers if earlier else ()
    facts: dict[str, object] = {
        "said": heard.event,
        "kind": heard.kind,
        "sha256": sha256(heard.text),
        "evidence": evidence(heard.event),
        "said_at_ms": said_at,
    }
    if heard.item is None:
        if not said_at:
            return "no", f"{what}: the door did not say when he said it", {}
        # the room has stood as it was since he first said it: this agent in it since
        # before, and nothing taken out of it but by him. A later change of his words that
        # somebody else removed is no longer listed, and would leave these standing.
        first_at = _ms(read["first"].get("origin_server_ts")) if heard.replaces else said_at
        joined = read.get("joined")
        if not (
            isinstance(joined, Mapping)
            and joined.get("type") == "m.room.member"
            and joined.get("state_key") == me
            and joined.get("room_id") == door_room
            and isinstance(joined.get("content"), Mapping)
            and joined["content"].get("membership") == "join"
            and 0 < _ms(joined.get("origin_server_ts")) < first_at
        ):
            return "no", f"{what}: this agent has not been in the door room since before it", {}
        removals = read.get("removals")
        if not isinstance(removals, list) or not all(
            isinstance(removal, Mapping) and removal.get("sender") == guy for removal in removals
        ):
            return "no", f"{what}: something was removed in the door room since, not by him", {}
        # the keeper's line on what it was said about goes along, marked as the keeper's
        return "record", "", facts | ({"keeper_says_about": heard.about} if heard.about else {})
    # on an item: one this agent handed in, in its own room, and what he answered is the
    # keeper's message of it, whole
    handed = read.get("handed")
    if not (heard.handed and _is(handed, heard.handed, ITEM_EVENT, me, own_room)):
        return "no", f"{what}: the event named is not an item this agent handed in", {}
    it = item(handed.get("content"), agent)[0]
    if it is None or it.id != heard.item:
        return "no", f"{what}: the event named does not hand in that item", {}
    shown_at, wrong = _as_shown(
        read, it, agent, me, guy, keeper, door_room, on, said_at, "answered"
    )
    if wrong:
        return "no", f"{what}: {wrong}", {}
    facts |= {"item": it.id, "item_kind": it.kind, "shown_at_ms": shown_at}
    if said_at / 1000 > expiry(it.expires, shown_at / 1000):
        return "late", f"{what}: he said it after the item's time had passed", facts
    return "record", "", facts


def _is(event: object, event_id: str, kind: str, sender: str, room: str) -> bool:
    """Is this the event of that id, kind, sender and room, with nothing removed."""
    return (
        isinstance(event, Mapping)
        and event.get("event_id") == event_id
        and event.get("type") == kind
        and event.get("sender") == sender
        and event.get("room_id") == room
        and not _gone(event)
    )


def _gone(event: Mapping) -> bool:
    """Was this event removed: the door then gives it with its content emptied and says
    what removed it (read from the live door, 2026-11-23)."""
    unsigned = event.get("unsigned")
    return isinstance(unsigned, Mapping) and "redacted_because" in unsigned


def _redacts(removal: Mapping) -> object:
    """The event a removal removes: the door names it beside the content and inside it."""
    inside = removal.get("content")
    return removal.get("redacts") or (
        inside.get("redacts") if isinstance(inside, Mapping) else None
    )


def _ms(stamp: object) -> int:
    """A stamp of the door's in milliseconds, or 0 when it cannot be a time."""
    return stamp if type(stamp) is int and 0 < stamp < 10**14 else 0


def _level(value: object) -> int:
    return value if type(value) is int else 0


def line(item_id: str, agent: Agent, what: str, mark: Mapping[str, str]) -> dict[str, object]:
    """One silent line about an item in the door room: that an answer was taken, taken
    back, or did not count. Always a notice with no mention."""
    return {
        "msgtype": "m.notice",
        "body": f"{item_id} \u00b7 {agent.name} \u00b7 {what}",
        "m.mentions": {},
        MARK: dict(mark),
    }


def _seconds(stamp: str) -> float | None:
    """A stamp like 2026-11-25T07:00:00Z in seconds, or None when it names no real time."""
    if not STAMP_RE.fullmatch(stamp):
        return None
    try:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def _printable(text: str) -> bool:
    """Line ends, tabs, and every kind of space a letter is typed with; nothing that moves
    the cursor, rings, colours, or turns the direction of the text around."""
    return all(ch in "\n\t" or ch.isprintable() or unicodedata.category(ch) == "Zs" for ch in text)


def _one_line(text: str, limit: int) -> bool:
    return bool(text.strip()) and len(text) <= limit and text.isprintable()
