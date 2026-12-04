"""The door's contract and client as jarvis carries them (src/life_agent/reach/keeper):
the same program as gfrmin/door 0.3.0's door/{contract,client}.py, held to the shape of
each file's syntax tree as that repo's shapes.json records it, so this repo's layout may
differ and nothing else can. The door's keeper and every other agent at the door hold the
same two files to the same record."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest

KEEPER = Path(__file__).resolve().parents[1] / "src" / "life_agent" / "reach" / "keeper"
# gfrmin/door's shapes.json at 0.3.0: sha256 of `shape` of its own two files, the same
# on Python 3.12 and 3.14
SHAPES = {
    "contract.py": "ef2108e50ac1333cb58748ca5b82f91ac61136b74ebe01082569f1497d476db6",
    "client.py": "4caef05910f15d14a131e1758bed78f62029492205bd39c7651e4b6ecc7b467f",
}


def shape(node: object) -> object:
    """A syntax tree as plain data, without its places in the file and without the
    empty fields one Python version lists and another leaves out."""
    if isinstance(node, ast.AST):
        fields = [(f, shape(getattr(node, f, None))) for f in node._fields]
        return [type(node).__name__, [(f, v) for f, v in fields if v not in (None, [])]]
    if isinstance(node, list):
        return [shape(n) for n in node]
    return repr(node)


def digest(source: str) -> str:
    return hashlib.sha256(repr(shape(ast.parse(source))).encode()).hexdigest()


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_the_copy_is_the_keepers_own_program(name: str) -> None:
    assert digest((KEEPER / name).read_text()) == SHAPES[name]


def test_the_shape_sees_a_change_of_meaning_and_not_of_layout() -> None:
    source = (KEEPER / "contract.py").read_text()
    relaid = source.replace("NAMED_UNKNOWN = 5", "NAMED_UNKNOWN = (\n    5\n)")
    assert relaid != source and digest(relaid) == digest(source)
    changed = source.replace("NAMED_UNKNOWN = 5", "NAMED_UNKNOWN = 6")
    assert changed != source and digest(changed) != digest(source)


# Doorman's client as jarvis carries it (src/life_agent/reach/doorman.py): business-ops
# jobs/doorman/agent.py at 8cbfe01, held to its shape the same way. Every agent at doorman
# copies the same file and names the commit it copied.
DOORMAN = KEEPER.parent / "doorman.py"
DOORMAN_SHAPE = "f677a3ddd087c8424736785bcd13944b97627c2111bc56688f4da79082cabe02"


def test_the_doorman_copy_is_doormans_own_client() -> None:
    assert digest(DOORMAN.read_text()) == DOORMAN_SHAPE
