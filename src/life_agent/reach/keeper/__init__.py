"""The door's contract and client, as every agent at the door carries them: a copy of
gfrmin/door's ``door/contract.py`` and ``door/client.py`` at the version
``tests/test_keeper_copy.py`` names, held there to that repo's record of each file's
shape. Change nothing here: a change is made in that repo, and copied again.

The one difference from that repo's files is a ``PII-OK`` mark on each line that names a
URL path on the door, which this repo's PII check would otherwise take for a path on a
machine. A comment is no part of a file's shape.

The keeper (the door's own program) and each other agent hold the same two files to the
same record, so what the keeper sends and what an agent checks cannot drift apart.
"""
