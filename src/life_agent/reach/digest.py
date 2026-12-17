"""Daily digest — the morning line, told to the owner's inbox.

What it says is the photo scans waiting for review, and nothing else: the owner's tasks are
kept on another list now, and this repo no longer holds them. On a day with no scans waiting
it sends nothing. The inbox is where it goes, as one tell a day (reach/inbox.py). Runs from a
``systemd --user`` timer (``packaging/daily-digest.timer`` → ``bin/daily-digest``). Reach,
not truth — outbound only, parses nothing (interaction contract §push).
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, date, datetime, timedelta

from life_agent.reach import inbox

# Photo scans waiting for review: a status file written by ops' scans-review on the box
# that holds the yo drive (gfrmin/ops scansplitter/README.md) -- the same box this digest
# runs on, since both follow the drive. Its path comes from SCANS_REVIEW_STATUS, set by
# the deploying box (ops' daily-digest drop-in); no path is baked in here. Read-only and
# optional: unset, absent, unreadable or stale (scans-review not running) means unknown.
SCANS_STATUS_MAX_AGE = timedelta(hours=48)

SCANS = "PHOTO SCANS: {n} waiting for review at {url}"
# The tell's title says what it is (the owner's task list is kept elsewhere, so a title that
# read as his list would mislead him), and its day: the tell's id is made from its content,
# so without the day the same count on a later day would be the same item, and once he had
# marked it seen every later batch of that size would be put under the seen id, unshown.
TITLE = "Photo scans to review: {n} ({day})"


def scans_status() -> tuple[int, str] | None:
    """(count, review URL) of photo scans waiting for review, from a fresh status file; None
    when it is unknown: no status file, an unreadable one, or a stale one. A fresh zero is
    (0, url), which is known."""
    path = os.environ.get("SCANS_REVIEW_STATUS")
    if not path:
        return None
    try:
        with open(path) as f:
            status = json.load(f)
        waiting, url = int(status["waiting"]), str(status["url"])
        updated = datetime.fromisoformat(status["updated"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    if waiting < 0 or datetime.now(UTC) - updated > SCANS_STATUS_MAX_AGE:
        return None
    return waiting, url


def build_digest(day: date | None = None) -> tuple[str, str] | None:
    """The morning tell as (title, line), or None when there is nothing to say: no scans
    waiting, or not known."""
    scans = scans_status()
    if scans is None or scans[0] == 0:
        return None
    n, url = scans
    d = day or date.today()
    return TITLE.format(n=n, day=f"{d.day} {d:%B}"), SCANS.format(n=n, url=url)


def main() -> None:
    digest = build_digest()
    if digest is None:
        # Nothing to say: send nothing. An old task list still open always goes, so it does
        # not wait on his inbox page; a scans tell goes only on a fresh zero, never because
        # the count is unknown (a stale or missing status file says nothing about the scans).
        # An inbox the box does not name holds nothing of ours to withdraw; one that cannot
        # be reached fails the run, and systemd tries again.
        status = scans_status()
        done, said = inbox.withdraw_lists(scans=status is not None and status[0] == 0)
        print(f"inbox: {said}", file=sys.stdout if done else sys.stderr)
        if not done and said != inbox.NOT_CONFIGURED:
            sys.exit(1)
        return
    title, line = digest
    # The inbox is where the morning line goes, and the only place: a line that did not
    # reach it (an inbox the box does not name included) is a failed run (issue #221), so
    # its dead-man goes red and systemd tries again. The tell's id is made from its content,
    # so a second try the same day with the same count shows nothing twice.
    told, said = inbox.hand_over(line, title)
    print(f"inbox: {said}", file=sys.stdout if told else sys.stderr)
    if not told:
        sys.exit(1)


if __name__ == "__main__":
    main()
