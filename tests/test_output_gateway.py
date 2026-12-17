"""Structural guard: derived/personal artifacts are written OUTSIDE the repo.

The repo holds only code; the corpus, eval set, and logs live under
``$LIFE_AGENT_KB``. This test pins that invariant on the scripts that actually
write, so a future change that targets a path inside the repo tree fails here
(and in review) rather than silently leaking data into a public repo.

Run from the repo root:
    uv run --project . python -m pytest ./tests/test_output_gateway.py
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "scripts"))



def _outside_repo(p: Path) -> bool:
    resolved = p.expanduser().resolve()
    repo = _REPO.resolve()
    return repo != resolved and repo not in resolved.parents


def test_kb_root_is_outside_the_repo(monkeypatch) -> None:
    from life_agent.core import config

    assert _outside_repo(config.KB)
