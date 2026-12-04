"""Jarvis — the agent's GTD face: the loop, the NLU, the persona.

This is *reach*, not truth: it parses a human message into an intent (one small
model call), routes
the intent to ``life_agent.tasks`` (the event-sourced commands + read-model), and sends the
reply back over the transport that carried the message. "Jarvis" is the persona/voice; the
GTD lives in the brain. Run as the systemd service: ``python -m life_agent.reach.jarvis``.

Where it listens: the door's Jarvis room (``reach/matrix.py``), and the door room itself
for what he says there that is no other agent's work (``reach/words.py``: jarvis is the
door's fallback, so what nobody takes lands in his tasks). Telegram is read too only
while the deploying box switches it on (``TELEGRAM_REACH=on``, reach/telegram.py): the
owner moved his agents to the door (gfrmin/ops#274, win B3). A box with neither has
nowhere to listen, and jarvis says so and stops.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from life_agent.core import ask_client, secret
from life_agent.reach import matrix, tasks_door, telegram, words
from life_agent.tasks import commands, store

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("jarvis")

# The NLU model (local Ollama deprecated 2026-08-17 — owner directive): one small
# cloud call per message, keyring-authed via core.llm. Env-overridable for
# an A/B, defaulting to the repo's dated haiku pin.
NLU_MODEL = os.environ.get("JARVIS_NLU_MODEL", "claude-haiku-4-5-20251001")
# "on": in the door room, words that are no task (small talk, several requests, none) are
# handed back to the door's keeper instead of answered. Only once jarvis is no longer the
# door's fallback: the keeper refuses a fallback's hand-back (business-ops, the front desk).
PASSES_ENV = "JARVIS_DOOR_PASSES"
HANDED_BACK = frozenset({"chat"})  # the intents handed back from the door room


def passes() -> bool:
    return os.environ.get(PASSES_ENV, "").strip().lower() == "on"


# "on": in the door room no model reads his words. What he writes there that is no reply is
# one new task, word for word ("delete 5" is a task of that name); a reply that reaches
# jarvis (to the morning list, to an answer of jarvis's) is "done N" or "later N" and
# nothing else. His rulings of 2026-12-03 and 2026-12-04 (gfrmin/ops#274): the door is a
# switchboard, and dealing with tasks is not its business.
VERBATIM_ENV = "JARVIS_DOOR_VERBATIM"
ONLY_THESE = (
    "As a reply I only take \"done 3\" or \"later 3\". To add a task, write it on its own."
)


def verbatim() -> bool:
    return os.environ.get(VERBATIM_ENV, "").strip().lower() == "on"


POLL_TIMEOUT = 30

# The canonical intent vocabulary: one table, three
# renderings — the NLU prompt's "Available actions" block, and the help reply. Each
# entry is (action, JSON schema line for the model, help line for the human). The
# drift gates in tests/test_reach.py assert every action dispatches and appears in
# both renderings, so the table cannot quietly diverge from the behaviour.
INTENTS: tuple[tuple[str, str, str], ...] = (
    ("add",
     '{"action": "add", "text": "task description", "list": "inbox|next|scheduled|someday", "due_date": "YYYY-MM-DD or null"}',
     'Add: "buy milk", "call dentist @health", "schedule report for 2026-05-01"'),
    ("complete",
     '{"action": "complete", "task_id": number_or_null, "text_match": "partial text or null"}',
     'Complete: "done 3" or "done buy milk"'),
    ("delete",
     '{"action": "delete", "task_id": number}',
     'Delete: "delete 5"'),
    ("move",
     '{"action": "move", "task_id": number, "list": "inbox|next|scheduled|someday", "due_date": "YYYY-MM-DD or null"}',
     'Move: "move 5 to next"'),
    ("later",
     '{"action": "later", "task_id": number}',
     'Later: "later 3" (off today\'s focus, kept where it is)'),
    ("mark_today",
     '{"action": "mark_today", "task_id": number, "is_today": true|false}',
     'Focus: "today 3" or "focus on 3"; "untoday 3" to unmark'),
    ("clear_today",
     '{"action": "clear_today"}',
     'Clear focus: "clear today"'),
    ("list",
     '{"action": "list", "list": "inbox|next|scheduled|someday|all|today|overdue|null", "tag": "tag_name or null"}',
     'Lists: "show inbox", "show all", "today", "overdue", "show @work"'),
    ("counts",
     '{"action": "counts"}',
     'Counts: "counts" or "stats"'),
    ("completed",
     '{"action": "completed"}',
     'Done this week: "completed"'),
    ("question",
     '{"action": "question", "question": "the user\'s question, verbatim"}',
     'Ask: "what is my Israeli tax ID?" — answered from your documents with citations; '
     "reply g/b to grade it"),
    ("help",
     '{"action": "help"}',
     'Help: "help" or "?"'),
    ("chat",
     '{"action": "chat", "response": "your conversational reply"}',
     "Anything else: I'll just chat"),
)

# The last know-mode decision the owner can grade — one binding, most recent answer only
# (session state on the transport, not truth: the decision + verdict live behind the bridge;
# ask-live's /react covers deferred grading of anything older).
LAST_DECISION_ID: str | None = None

# The one-bit verdict vocabulary (reaction-loop economics: g/b, never prose).
_VERDICTS = {"g": "good", "good": "good", "👍": "good",
             "b": "bad", "bad": "bad", "👎": "bad"}

# In the door room other agents read what is said: an answer from his documents is not
# shown there.
NOT_HERE = "Ask me that in the Jarvis room: answers from your documents are not shown here."


def verdict_valence(text: str) -> str | None:
    """Map a bare one-bit verdict message to its valence, or None if the message is
    anything else (then the normal NLU parses it). Deterministic — a verdict never
    round-trips through the model."""
    return _VERDICTS.get(text.strip().lower())


# "done 12", "later #12": a task by its number, read by rule. A tap must never depend on a
# model (issue #221): these are the commands a door's tap stands in for, so they are
# parsed before any model is asked, and anything else goes on to the NLU as before.
_QUICK = re.compile(r"(done|later)\s*#?(\d{1,9})", re.IGNORECASE)


def quick_command(text: str) -> dict[str, Any] | None:
    """The intent of a bare "done N" or "later N", or None for anything else."""
    found = _QUICK.fullmatch(text.strip())
    if not found:
        return None
    verb, number = found.group(1).lower(), int(found.group(2))
    return {"action": "complete" if verb == "done" else "later", "task_id": number}

_ACTIONS_BLOCK = "\n".join(f"- {schema}" for _, schema, _ in INTENTS)

# {today} is substituted by render_prompt's .replace (NOT .format — the schema lines
# carry literal JSON braces). Rules stay hand-written prose: small local models follow
# a few concrete examples better than abstraction.
SYSTEM_PROMPT = f"""You are Jarvis, a GTD (Getting Things Done) task manager assistant. Parse the user's message and return a JSON object with the action to take.

Today's date is {{today}}.

Available actions:
{_ACTIONS_BLOCK}

Rules:
- Default list for new tasks is "inbox" unless the user specifies otherwise.
- If the user says "done", "finished", "completed" followed by a task description, use "complete" with text_match.
- If the user says "done 3" or "complete #3", use "complete" with task_id.
- If the user says "delete 5" or "remove 5", use "delete" with task_id.
- If the user says "show inbox" or "list next", use "list" with the appropriate list name.
- If the user says "show all" or "tasks" or "show tasks", use "list" with list null.
- If the user says "today" or "what's for today", use "list" with list "today".
- If the user says "show @work" or "list @health", use "list" with tag "work" / "health" (the tag without @).
- If the user says "focus on 3" or "today 3", use "mark_today" with is_today true.
- If the user says "untoday 3" or "unmark 3", use "mark_today" with is_today false.
- If the user says "schedule X for next tuesday", convert to a date and use "add" with list "scheduled".
- If the user says "move 5 to next", use "move" with the task_id and list.
- If the user says "later 3" or "not today 3" with no date, use "later" with the task_id: it only takes the task off today's focus.
- If the user says "postpone 3 to friday", "push 3 to next week" or "3 for someday", that is a date or a list: use "move" with the task_id, the list ("scheduled" with the due_date, or "someday"), never "later".
- If the user asks a question about their life, documents, dates, people, or facts — e.g. "what is my passport number?", "when does my lease end?" — use "question" with the question verbatim. Task commands always take precedence over "question".
- For greetings and small talk, use "chat" with a brief friendly response.
- Parse relative dates: "tomorrow" = next day, "next monday" = the coming Monday, etc.
- If ambiguous, prefer "add" to inbox — better to capture than to lose."""


def render_prompt(today: str) -> str:
    """The system prompt with the date substituted. .replace, not .format: the
    schema lines contain literal {} that .format would mangle."""
    return SYSTEM_PROMPT.replace("{today}", today)


def _user_id() -> int:
    """Whose messages the bot accepts — a personal id from env/keyring, never hard-coded."""
    return int(secret("JARVIS_USER_ID"))


class NotOneRequestError(ValueError):
    """The model read his words as something other than one request: several at once, or
    none at all. Named, never guessed (invariant 3): `respond` tells him which."""

    def __init__(self, several: bool) -> None:
        super().__init__("several requests in one message" if several else "no request")
        self.several = several


SEVERAL_AT_ONCE = "That reads as more than one request. Could you send them one at a time?"
NOT_A_REQUEST = "I couldn't read that as a request. Could you put it another way?"


def parse_intent(message: str) -> dict[str, Any]:
    """One NLU call: the message against the INTENTS prompt → the intent JSON.
    A non-JSON reply raises (the caller's error path names it — invariant 3,
    never a silently guessed intent). Code-fence wrappers are stripped: prompt
    steering asks for bare JSON, but a fenced reply is still an unambiguous one, and so is
    one object in a list. Anything else that is not one object raises NotOneRequestError: on
    2026-12-02 two questions in one line came back as a list of two intents. So does a reply
    that is no JSON at all (prose), the commonest way a message holds no request."""
    from life_agent.core.llm import anthropic_complete

    prompt = render_prompt(date.today().isoformat())
    reply = anthropic_complete(
        prompt + "\nReply with the JSON object only — no prose, no code fences.",
        message, model=NLU_MODEL, max_tokens=300, temperature=0.0)
    content = reply.text.strip()
    if content.startswith("```"):
        content = content.strip("`").removeprefix("json").strip()
    try:
        parsed = json.loads(content)
    except ValueError as prose:
        raise NotOneRequestError(several=False) from prose
    if isinstance(parsed, list) and len(parsed) == 1:
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        requests = [one for one in parsed if isinstance(one, dict)] if isinstance(parsed, list) else []
        raise NotOneRequestError(several=len(requests) > 1)
    return parsed


def handle_action(
    parsed: dict[str, Any], user_id: int, identity: str | None = None, *,
    about: str | None = None, shared: bool = False, earlier: Sequence[str] = (),
) -> str:
    """Route a parsed intent to the event-sourced GTD; return the human reply.

    Writes go through ``tasks.commands`` (which append events + fold the read-model); reads
    go through ``tasks.store`` (the projection). Returns the reply string verbatim.
    ``identity``, when the transport gives one, is the task an "add" makes: a message
    answered twice adds one task (reach/matrix.py). ``about`` is the door keeper's line on
    what he said it about (another agent's item): it is filed beside a new task's text,
    and changes nothing else. ``shared`` is the door room, which other agents read: a
    question about his documents is not answered there (reach/words.py). ``earlier`` is
    what his earlier wordings of the same message were answered under: a task made from
    the new wording takes the place of the task they made.
    """
    action = parsed.get("action", "chat")

    if action == "add":
        text = parsed.get("text", "").strip()
        if not text:
            return "I didn't catch what to add. Could you say that again?"
        text = f"{text} ({about})" if about else text
        return commands.add(
            user_id, text, parsed.get("list", "inbox"), parsed.get("due_date"),
            identity=identity, replaces=earlier,
        )

    if action == "complete":
        return commands.complete(user_id, parsed.get("task_id"), parsed.get("text_match"))

    if action == "delete":
        task_id = parsed.get("task_id")
        if task_id is None:
            return "Which task should I delete? Give me the task number."
        return commands.delete(user_id, task_id)

    if action == "move":
        task_id = parsed.get("task_id")
        if task_id is None:
            return "Which task should I move? Give me the task number."
        return commands.move(user_id, task_id, parsed.get("list", "next"), parsed.get("due_date"))

    if action == "later":
        task_id = parsed.get("task_id")
        if task_id is None:
            return "Which task should come off today's focus? Give me the task number."
        return commands.later(user_id, task_id)

    if action == "mark_today":
        task_id = parsed.get("task_id")
        if task_id is None:
            return "Which task should I mark for today?"
        return commands.mark_today(user_id, task_id, parsed.get("is_today", True))

    if action == "clear_today":
        return commands.clear_today(user_id)

    if action == "list":
        list_name = parsed.get("list")
        tag = parsed.get("tag")
        if tag:
            return store.get_tasks_by_tag(user_id, tag)
        if list_name == "today":
            return store.get_today_tasks(user_id)
        if list_name == "overdue":
            return store.get_overdue_tasks(user_id)
        if list_name in store.VALID_LISTS:
            return store.get_tasks(user_id, list_name)
        return store.get_tasks(user_id)

    if action == "counts":
        return store.get_task_counts(user_id)

    if action == "completed":
        return store.get_completed_this_week(user_id)

    if action == "help":
        # Rendered from INTENTS — the same table the NLU prompt is built from
        # (invariant 4: help and capability cannot drift apart).
        examples = "\n".join(f"• {help_line}" for _, _, help_line in INTENTS)
        return f"I'm Jarvis, your GTD assistant. You can:\n{examples}"

    if action == "question":
        # The know mode, from the act surface (interaction contract: asking about your
        # life is *know*, whatever transport carried it): the executor read-path answers
        # with citations; the returned decision_id is what the next bare g/b binds to.
        global LAST_DECISION_ID
        if shared:
            return NOT_HERE
        q = str(parsed.get("question") or "").strip()
        if not q:
            return "What would you like to know?"
        r = ask_client.answer(q)
        reply = r.text
        decision_id = r.decision_id
        LAST_DECISION_ID = decision_id
        if decision_id:
            reply += "\n\nReply g (good) or b (bad) to grade this answer."
        return reply

    if action == "chat":
        return str(parsed.get("response", "I'm here to help with your tasks."))

    return "I'm not sure what to do with that. Try 'help' for options."


# Dead-man heartbeat: "active (running)" cannot distinguish a polling jarvis from a hung
# one, so after each completed cycle of the channel it listens on first (the door's room,
# or Telegram while that is on) we ping a monitor URL whose silence pages.
# Env-gated (absence = disabled); attempts are rate-limited; a
# monitoring outage must never take reach down with it.
HEARTBEAT_ENV = "JARVIS_HEARTBEAT_URL"
_HEARTBEAT_MIN_INTERVAL_S = 60.0
_last_beat: float | None = None


def _heartbeat() -> None:
    url = os.environ.get(HEARTBEAT_ENV)
    if not url:
        return
    global _last_beat
    now = time.monotonic()
    if _last_beat is not None and now - _last_beat < _HEARTBEAT_MIN_INTERVAL_S:
        return
    _last_beat = now
    try:
        with urlopen(url, timeout=5):
            pass
    except Exception as e:  # deliberately broad: monitoring can never be fatal to reach
        log.warning("Heartbeat ping failed: %s", e)


# One message at a time, whichever transport carried it: they share the task store and the
# one pending grade (LAST_DECISION_ID).
_ONE_AT_A_TIME = threading.Lock()


def verbatim_answer(
    text: str, user_id: int, identity: str | None, *, earlier: Sequence[str] = (),
    reply: bool = False,
) -> str:
    """His words at the door, read by rule and by no model: what is no reply is one new
    task, word for word, on one line; a reply is "done N" or "later N", or he is told
    that is all a reply takes. Called holding `_ONE_AT_A_TIME`."""
    if not reply:
        one_line = " ".join(text.split())  # his words, on the one line a task has
        return handle_action({"action": "add", "text": one_line}, user_id, identity,
                             shared=True, earlier=earlier)
    numbered = quick_command(text)
    return handle_action(numbered, user_id, identity, shared=True) if numbered else ONLY_THESE


def doorman_answer(
    text: str, identity: str, earlier: tuple[str, ...], reply: bool, *, user_id: int
) -> str:
    """`verbatim_answer` for what doorman gives the task list (reach/tasks_door.py). A
    fault is raised, never said: the entry is left, and doorman gives it again."""
    with _ONE_AT_A_TIME:
        return verbatim_answer(text, user_id, identity, earlier=earlier, reply=reply)


def respond(
    text: str, user_id: int, typing: Callable[[], None] = lambda: None,
    identity: str | None = None, *, about: str | None = None, shared: bool = False,
    earlier: Sequence[str] = (), reply: bool = False,
) -> str:
    """The reply to one message of the owner's, whichever transport carried it. The model
    is asked about his words alone: `about` (the door keeper's line) never reaches it.
    In the door room (`shared`) a bare verdict grades nothing: the answer it would grade
    was given somewhere else; and with `verbatim()` no model is asked at all. `reply`: he
    wrote it in answer to a message there, as the door itself shows it (reach/words.py)."""
    global LAST_DECISION_ID
    with _ONE_AT_A_TIME:
        if shared and verbatim():
            return verbatim_answer(text, user_id, identity, earlier=earlier, reply=reply)
        # A bare one-bit verdict binds to the last know-mode answer without a model
        # round-trip (deterministic, reaction-loop economics). With no pending answer it
        # falls through to the ordinary NLU.
        valence = verdict_valence(text)
        if valence and LAST_DECISION_ID and not shared:
            answer = ask_client.react(LAST_DECISION_ID, valence)
            LAST_DECISION_ID = None
            return answer
        quick = quick_command(text)
        if quick:  # a task by its number: no model is asked
            return handle_action(quick, user_id, identity, about=about, shared=shared)
        typing()
        try:
            parsed = parse_intent(text)
        except NotOneRequestError as odd:
            log.warning("Not parsed as one request: %s", odd)
            if shared and passes():
                raise words.HandBackError from odd
            return SEVERAL_AT_ONCE if odd.several else NOT_A_REQUEST
        log.info("Parsed: %s", parsed.get("action", "unknown"))
        if shared and passes() and parsed.get("action", "chat") in HANDED_BACK:
            raise words.HandBackError
        return handle_action(
            parsed, user_id, identity, about=about, shared=shared, earlier=earlier
        )


def door_reply(
    text: str, identity: str, user_id: int, about: str | None = None, shared: bool = False,
    earlier: Sequence[str] = (), reply: bool = False,
) -> str:
    """`respond` for the door's room: a fault is said in the room, and the room goes on.

    A fault raised as SystemExit is a fault too (core.llm turns a refusal of the model's
    API into one, as does a secret that cannot be found): let through, it would stop
    jarvis, and a refusal that lasts would stop it again on every restart, a deaf room.
    A stop is not a fault: SIGTERM's handler exits 0, and that goes on up."""
    try:
        return respond(
            text, user_id, identity=identity, about=about, shared=shared, earlier=earlier,
            reply=reply,
        )
    except words.HandBackError:
        raise  # not jarvis's work: words.py hands it back to the keeper
    except SystemExit as stop:
        if stop.code in (None, 0):
            raise
        log.error("A door message stopped short: %s", str(stop.code)[:300])
        return "Something went wrong. Try again?"
    except Exception:
        log.exception("Error processing a door message")
        return "Something went wrong. Try again?"


def door_room(
    ask: matrix.Ask, token: str, there: Mapping[str, str], kept: dict[str, Any], *,
    user_id: int, clock: Callable[[], float] = time.time,
) -> None:
    """One pass over what he said in the door room that the keeper passed on to jarvis
    (reach/words.py), answered as `door_reply` answers, for a room other agents read."""
    def said(
        text: str, identity: str, about: str | None, earlier: tuple[str, ...], reply: bool
    ) -> str:
        return door_reply(
            text, identity, user_id, about, shared=True, earlier=earlier, reply=reply
        )

    words.one_pass(ask, token, there, kept, said, clock())


def poll_loop() -> None:
    store.init_db()
    user_id = _user_id()
    offset = 0
    log.info("Polling Telegram for messages")

    while True:
        try:
            for update in telegram.poll_updates(offset, POLL_TIMEOUT):
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                from_id = msg.get("from", {}).get("id")
                chat_id = msg.get("chat", {}).get("id")
                text = (msg.get("text") or "").strip()

                if not text or from_id != user_id:
                    continue

                log.info("Message from %s: %s", from_id, text[:80])
                try:
                    reply = respond(text, user_id, functools.partial(
                        telegram.send_chat_action, chat_id, "typing"))
                    telegram.send_message(chat_id, reply)
                except Exception:
                    log.exception("Error processing message")
                    telegram.send_message(chat_id, "Something went wrong. Try again?")
            _heartbeat()

        except (HTTPError, URLError, TimeoutError) as e:
            log.warning("Poll error: %s — retrying in 5s", e)
            time.sleep(5)
        except Exception:
            log.exception("Unexpected error — retrying in 10s")
            time.sleep(10)


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log.info("Jarvis GTD bot starting (model=%s)", NLU_MODEL)
    at_door, on_telegram = matrix.configured() is not None, telegram.enabled()
    at_doorman = tasks_door.configured() is not None
    if not (at_door or on_telegram or at_doorman):
        log.error("No door is configured and Telegram is off (%s): nowhere to listen",
                  telegram.REACH_ENV)
        sys.exit(1)
    store.init_db()
    user_id = _user_id()
    tasks = functools.partial(doorman_answer, user_id=user_id)
    if at_doorman and not (at_door or on_telegram):
        tasks_door.loop(tasks)  # doorman alone, in the foreground
        return
    if at_doorman:
        # the task list at doorman, beside the rooms: one store, one lock
        threading.Thread(target=tasks_door.loop, args=(tasks,), name="doorman",
                         daemon=True).start()
    answer = functools.partial(door_reply, user_id=user_id)
    beside = functools.partial(door_room, user_id=user_id)
    if not on_telegram:
        # the door alone, in the foreground: its passes are what the dead-man hears
        matrix.loop(answer, after_pass=_heartbeat, beside=beside)
        return
    if at_door:
        # the door's room beside Telegram, in the same process: one store, one lock
        threading.Thread(target=matrix.loop, args=(answer,), kwargs={"beside": beside},
                         name="door", daemon=True).start()
    poll_loop()


if __name__ == "__main__":
    main()
