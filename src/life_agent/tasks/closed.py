"""Whether this task list is closed: ``TASKS_CLOSED=1``, set by the deploying box.

The owner's tasks can move to another list. When they have, this one takes nothing more:

- every command that writes a task (``tasks.commands``, ``import-open``) refuses with
  ``MOVED`` and appends nothing to the ledger;
- ``mail-to-tasks`` refuses before it does anything;
- the morning digest never opens the task database, and says only what is not a task;
- the ledger's knowledge projection (``tasks.knowledge``) says the list has moved where its
  lists were, so a question about tasks is answered with that and not with "no tasks".

Unset, or any value but ``1``, and all is as before. Read on every call, never cached, so
the switch is whatever the environment says now.
"""

from __future__ import annotations

import os

ENV = "TASKS_CLOSED"
MOVED = "This task list has moved: it is closed and takes no tasks."


def closed() -> bool:
    """Whether the list is closed: only with ``TASKS_CLOSED=1``."""
    return os.environ.get(ENV, "").strip() == "1"
