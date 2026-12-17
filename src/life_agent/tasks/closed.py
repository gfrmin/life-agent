"""Whether this task list is closed: ``TASKS_CLOSED=1``, set by the deploying box.

The owner's tasks can move to another list. When they have, this one takes nothing more:

- every command that writes a task (``tasks.commands``, ``import-open``) refuses with
  ``MOVED`` and appends nothing to the ledger;
- ``mail-to-tasks`` refuses before it does anything;
- the morning digest never opens the task database, and says only what is not a task;
- the ledger's knowledge projection (``tasks.knowledge``) says the list has moved where its
  lists were, so a question about tasks is answered with that and not with "no tasks".

Unset, empty or ``0``, and all is as before. Any other value is refused loudly
(``TasksClosedValueError``), never read as open: a box that meant to close the list with
``true`` must not find it still taking tasks. Read on every call, never cached, so the
switch is whatever the environment says now.
"""

from __future__ import annotations

import os

ENV = "TASKS_CLOSED"
MOVED = "This task list has moved: it is closed and takes no tasks."


OPEN = frozenset({"", "0"})
CLOSED = frozenset({"1"})


class TasksClosedValueError(ValueError):
    """``TASKS_CLOSED`` holds a value that is neither open nor closed."""


def closed() -> bool:
    """Whether the list is closed: ``1``; open: unset, empty or ``0``; else refused."""
    value = os.environ.get(ENV, "").strip()
    if value in CLOSED:
        return True
    if value in OPEN:
        return False
    raise TasksClosedValueError(
        f"{ENV}={value!r}: set it to 1 to close the task list, or 0 or nothing to keep it open")
