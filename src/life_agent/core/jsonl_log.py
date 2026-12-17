"""The shared append-only JSONL-log mechanics — durable append, order-defined read.

Three calibration logs share this: the outcomes log (:mod:`life_agent.core.outcomes`),
the decision log (:mod:`life_agent.core.decisions`), and the reaction log
(:mod:`life_agent.core.reactions`). Each keeps its own typed event + (de)serialisation;
only the file mechanics live here — extracted when the third log arrived (the
"two logs is duplication, the third extracts the helper" note in ``decisions.py``).

The discipline these enforce: **append-only** (the file is
opened ``"a"`` and never rewritten — an event not logged when it happened is evidence
destroyed), **order-defined** (file order is the canonical replay order; nothing sorts),
and **durable** (flush + fsync — this is an evidence log).
"""
from __future__ import annotations

import os
from pathlib import Path


def _ends_open(path: Path) -> bool:
    """Whether the file's last line lacks its ``\n``: a write cut short (a kill, a full disk)."""
    try:
        with path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)  # an empty or missing file raises: nothing is open
            return fh.read(1) != b"\n"
    except OSError:
        return False


def append_line(path: Path, line: str) -> None:
    """Append one already-serialised line, durably (flush + fsync). Creates the parent.
    After a torn last line the new one starts on a line of its own, so the torn one stays
    garbage alone and never takes the new entry with it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    start = "\n" if _ends_open(path) else ""
    with path.open("a", encoding="utf-8") as fh:
        fh.write(start + line + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def read_lines(path: Path) -> list[str]:
    """Every non-empty line in file order — the canonical replay order. A missing file
    means no evidence yet (empty list); blank lines are skipped, never sorted.

    Lines end at ``\n`` alone, the only ending ``append_line`` writes: a line written with
    ``ensure_ascii=False`` may hold U+2028, U+0085 and the other characters ``splitlines``
    would also break at, and breaking there would drop the entry as garbage."""
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").split("\n") if line]
