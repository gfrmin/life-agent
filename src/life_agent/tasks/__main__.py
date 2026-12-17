"""The task list's commands from a shell: ``python -m life_agent.tasks <command>``.

    import-open <file>   add the file's open tasks as new ones (tasks/import_open.py)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from life_agent.tasks import closed as closed_list
from life_agent.tasks import import_open, store


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tasks", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import-open", help="add the file's open tasks as new ones",
                         description=import_open.__doc__,
                         formatter_class=argparse.RawDescriptionHelpFormatter)
    imp.add_argument("file", type=Path)
    imp.add_argument("--even-if-open", action="store_true",
                     help="import entries whose words and date are an open task's already")
    args = ap.parse_args(argv)

    if closed_list.closed():
        print(closed_list.MOVED, file=sys.stderr)
        return 1
    try:
        tasks = import_open.read_open(args.file)
    except (OSError, import_open.ImportRefusedError) as e:
        print(f"import-open: {e}; nothing added", file=sys.stderr)
        return 2
    store.init_db()
    doubles = [] if args.even_if_open else import_open.open_already(tasks)
    if doubles:
        print("\n".join(["import-open: these would be open twice:", *doubles,
                         "nothing added; --even-if-open to import them all the same"]),
              file=sys.stderr)
        return 2
    replies = import_open.import_open(tasks, store.owner_user_id())
    for reply in replies:
        print(reply)
    lost = import_open.missing(tasks)
    if lost:
        print("\n".join(["import-open: in the ledger but not on the list:", *lost]),
              file=sys.stderr)
        return 3
    added = sum(reply.startswith("Added") for reply in replies)
    print(f"Imported {added} of {len(tasks)} open task(s); {len(tasks) - added} already there."
          " Task numbers may have changed: reload the task page.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
