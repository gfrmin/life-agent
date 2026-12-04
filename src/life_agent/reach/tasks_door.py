"""The task list at doorman: what doorman gives this agent of what he writes at the door.

Doorman is the door's one program (business-ops ``jobs/doorman/README.md``): it rings him
with an agent's alerts, and gives each agent what he writes back to it. This agent is the
task list, the one agent that takes the tasks: what he writes at the door that answers no
message is given to it. ``reach/doorman.py`` is the client, copied (tests/test_keeper_copy.py).

Configured by the deploying box; nothing about any particular door is baked in:

- ``JARVIS_DOORMAN=on``      read it; anything else and doorman is not asked
- ``DOORMAN_URL``            doorman's address (``https://``, its name and port)
- the key                    ``DOORMAN_TASKS_KEY`` in the env or the keyring
- ``JARVIS_DOORMAN_STATE``   where what was done is kept (default beside the task ledger)

WHAT IS DONE with each entry, and no model reads his words (his rulings of 2026-12-03 and
2026-12-04, gfrmin/ops#274: the door is a switchboard, and dealing with tasks is not its
business):

- a task (new text, or new wording of a task): one new task, his words on one line, under
  an identity made from his message, and a tick under it. New wording takes the place of
  the task the earlier wordings made, wherever he had put it. A task the task list will not
  file (no words in it) gets the task list's line instead of a tick.
- words (a reply to the morning list, or to a message of his that was no task): "done 3"
  or "later 3", answered under his message; anything else is told what a reply takes.
- an emoji: nothing is done, and it is taken with a tick (on his emoji), never a line.

NOTHING IS DONE TWICE. Each entry is read again just before it is acted on (gone, when he
took it back or reworded it), what was done is written down, and then it is taken: an entry
doorman gives again after that is only taken. A task carries the identity of his message,
the same identity ``reach/words.py`` gives it, so a message both doors deliver makes one
task. What he takes back in the instant between reading and acting is acted on.

What is not exact: which later wordings of a message made tasks is kept in the file. With
the file lost, a third wording takes the place of the first's task and not the second's.

An entry that cannot be acted on now (the task list raised) is left untaken: doorman gives
it again, and tells him after two minutes that it is waiting for the task list.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from life_agent.core import secret
from life_agent.core.config import KB
from life_agent.reach import doorman, matrix

log = logging.getLogger("jarvis.doorman")

SWITCH_ENV = "JARVIS_DOORMAN"
KEY_NAME = "DOORMAN_TASKS_KEY"
WAIT_S = 50  # how long one look at the inbox waits for something to come
AGAIN_S = 30.0  # how long a door that did not answer is left before it is asked again
KEPT = 500  # how many entries done, and how many messages' wordings, are remembered
FILED = ("Added [", "Already added [")  # how the task list says a task is in (tasks.commands.add)

# answer(his words, the task's identity, what his earlier wordings were answered under,
# whether it is a reply): what he is told; for a task, what the task list said of it
Answer = Callable[[str, str, "tuple[str, ...]", bool], str]


def configured() -> dict[str, str] | None:
    """Doorman as this box names it, or None when the box does not switch it on."""
    if os.environ.get(SWITCH_ENV, "").strip().lower() != "on":
        return None
    url = os.environ.get("DOORMAN_URL", "").strip()
    if not url.startswith("https://"):
        raise SystemExit(f"{SWITCH_ENV}=on and DOORMAN_URL is no https:// address")
    state = os.environ.get("JARVIS_DOORMAN_STATE", str(KB / "reach" / "jarvis-doorman.json"))
    return {"url": url, "state": state}


def earlier(entry: Mapping[str, Any], kept: Mapping[str, Any]) -> tuple[str, ...]:
    """What his earlier wordings of this message were answered under: the message it
    rewords, and every later wording of it that made a task here. None for new text."""
    first = entry.get("replaces")
    if not isinstance(first, str) or not first:
        return ()
    later = kept.get("wordings", {}).get(first, [])
    return tuple(
        matrix.identity_of(one) for one in dict.fromkeys([first, *later]) if one != entry["id"]
    )


def act(entry: Mapping[str, Any], kept: dict[str, Any], answer: Answer) -> str | None:
    """What is done with one entry: the answer shown under his message, or None for a tick
    (a task filed, an emoji). Anything raised leaves the entry untaken."""
    kind, text = entry.get("kind"), str(entry.get("text") or "")
    if kind == "task":
        said = answer(text, matrix.identity_of(entry["id"]), earlier(entry, kept), False)
        if not said.startswith(FILED):
            return said  # not filed: he is told why, and no tick says it was
        first = entry.get("replaces")
        if isinstance(first, str) and first:
            wordings = kept.setdefault("wordings", {})
            wordings[first] = [*wordings.pop(first, []), entry["id"]]
            kept["wordings"] = dict(list(wordings.items())[-KEPT:])
        return None
    if kind == "words":
        return answer(text, matrix.identity_of(entry["id"]), (), True)
    return None  # an emoji: nothing is done with it


def one_pass(door: doorman.Door, kept: dict[str, Any], path: Path, answer: Answer,
             wait: int = WAIT_S) -> int:
    """Act once on each entry doorman gives, and take it; how many were taken. A door that
    is unwell, or will not be asked (a key it refuses), raises and the pass stops; an
    entry the task list cannot act on now is left, and the others go on."""
    taken = 0
    for entry in door.inbox(wait):
        name = entry.get("id")
        if not isinstance(name, str):
            log.warning("Doorman gave an entry with no id: passed over")
            continue
        done = kept.setdefault("done", {})
        if name not in done:
            now = door.entry(name)
            if now is None:  # he took it back or reworded it, or it was taken already
                continue
            try:
                said = act(now, kept, answer)
            except Exception:
                log.exception("An entry from the door was not acted on (%s): it comes again", name)
                continue
            done[name] = said
            kept["done"] = dict(list(done.items())[-KEPT:])
            matrix.keep(path, kept)  # before it is taken: acted on once
        door.take(name, kept["done"].get(name))
        taken += 1
    return taken


def loop(answer: Answer, *, forever: bool = True,
         door: doorman.Door | None = None) -> None:
    """Read doorman for as long as the process runs. A door that does not answer is waited
    for; a fault is said in the log and never stops jarvis, nor this reading: a key the
    keyring will not give now (SystemExit, core.llm.secret) is asked for again, for a
    thread drops a SystemExit without a word. A stop (exit 0) goes on up, as in
    jarvis.door_reply."""
    there = configured()
    if there is None:
        return
    path = Path(there["state"])
    log.info("Reading doorman at %s", there["url"])
    while True:
        try:
            door = door or doorman.Door(there["url"], secret(KEY_NAME), timeout=20.0)
            kept = matrix.load(path)
            one_pass(door, kept, path, answer)
        except doorman.Unwell as unwell:
            log.warning("Doorman did not answer (%s): asked again in %.0fs", unwell, AGAIN_S)
            if not forever:
                raise
            time.sleep(AGAIN_S)
        except (Exception, SystemExit) as fault:
            if isinstance(fault, SystemExit) and fault.code in (None, 0):
                raise  # a stop (SIGTERM's handler, in the main thread) is no fault
            log.error("Doorman: stopped (%s: %s); trying again in %.0fs",
                      type(fault).__name__, str(fault)[:300], AGAIN_S, exc_info=True)
            if not forever:
                raise
            time.sleep(AGAIN_S)
        else:
            if not forever:
                return


# THE MORNING LIST. The digest (reach/digest.py) is this agent's one alert a day, under the
# day's id; a reply to it comes back here as words ("done 3"). Switched by the deploying
# box apart from the reading (``DIGEST_DOORMAN=on``), as the digest runs on its own timer.
LIST_SWITCH_ENV = "DIGEST_DOORMAN"
LIST_LETTERS = "T-"
LIST_LOOK_BACK_DAYS = 7  # how many days of earlier lists are taken down, if still up
LIST_HINT = 'Reply to this message: "done 3" or "later 3".'


def list_switched() -> bool:
    return os.environ.get(LIST_SWITCH_ENV, "").strip().lower() == "on"


def list_name(day: date) -> str:
    return f"{LIST_LETTERS}{day.isoformat()}"


def post_list(digest: str, day: date, door: doorman.Door | None = None) -> tuple[bool, str]:
    """Today's list at doorman: whether it is up, and what happened, in one line. Doorman
    takes an id once, so a second run the same day shows nothing twice. Then, never before,
    the lists of the days before are taken down. Never raises."""
    url = os.environ.get("DOORMAN_URL", "").strip()
    if not url:
        return False, f"not posted: {LIST_SWITCH_ENV}=on and DOORMAN_URL is not set"
    name = list_name(day)
    try:
        door = door or doorman.Door(url, secret(KEY_NAME))
        try:
            state = door.alert(name, f"{digest}\n\n{LIST_HINT}")
        except doorman.Refused as no:
            if no.status != 409:
                raise
            state = "up already"  # a second run the same day, with other words
    except (Exception, SystemExit) as error:  # never into the caller
        return False, f"not posted: {type(error).__name__}: {str(error)[:200]}"
    if state == "refused":
        return False, f"doorman will never show {name}: it was refused"
    gone: list[str] = []
    try:
        for back in range(1, LIST_LOOK_BACK_DAYS + 1):
            old = list_name(day - timedelta(days=back))
            door.withdraw(old)
            gone.append(old)
    except (Exception, SystemExit) as error:  # never into today's list
        return True, (f"posted to doorman as {name} ({state}); earlier lists not all taken "
                      f"down: {type(error).__name__}: {str(error)[:120]}")
    return True, f"posted to doorman as {name} ({state}); earlier lists taken down"
