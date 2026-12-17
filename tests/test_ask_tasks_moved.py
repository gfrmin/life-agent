"""ask's one-line replacement of the task state document.

The task list this repo kept is gone. Its state document, once ingested into pkm, is replaced
by one line saying the tasks are kept elsewhere, at the same declared path, and re-ingested:
pkm serves only the path-current version of a path, so no old task text stays retrievable.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ask

OLD_STATE = "# Tasks\n\n- buy oat milk\n- renew the zebra licence\n"  # synthetic task text


@pytest.fixture()
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "kb" / "tasks" / "state.md"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(ask.C, "TASKS_STATE", path)
    return path


# --- tasks_moved_pending: the cheap check ---------------------------------- #


def test_where_no_task_list_was_kept_there_is_nothing_to_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(ask.C, "TASKS_STATE", tmp_path / "no-tasks" / "state.md")
    calls: list[Path] = []
    monkeypatch.setattr(ask, "_reingest_state", lambda root, p: calls.append(p))
    assert ask.tasks_moved_pending() is False
    ask.ensure_tasks_moved()
    assert calls == []
    assert not (tmp_path / "no-tasks").exists()
    assert capsys.readouterr().out == ""


def test_an_old_state_document_is_pending(state: Path) -> None:
    state.write_text(OLD_STATE, encoding="utf-8")
    assert ask.tasks_moved_pending() is True


def test_a_task_directory_without_a_state_document_is_pending(state: Path) -> None:
    assert ask.tasks_moved_pending() is True


def test_an_unreadable_state_document_is_pending_and_never_raises(state: Path) -> None:
    state.write_bytes(b"\xff\xfe not utf-8 \xff")
    assert ask.tasks_moved_pending() is True


def test_the_one_line_is_not_pending(state: Path) -> None:
    state.write_text(ask.TASKS_MOVED, encoding="utf-8")
    assert ask.tasks_moved_pending() is False


# --- ensure_tasks_moved: replace + re-ingest + say so ---------------------- #


def test_the_replacement_writes_the_line_reingests_once_and_says_so(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    state.write_text(OLD_STATE, encoding="utf-8")
    calls: list[Path] = []
    monkeypatch.setattr(ask, "_reingest_state", lambda root, p: calls.append(p))
    monkeypatch.setattr(ask, "_pkm_root", lambda: Path("/fake/root"))

    ask.ensure_tasks_moved()

    assert calls == [state]
    assert state.read_text(encoding="utf-8") == ask.TASKS_MOVED
    assert ask.REFRESH_NOTES["replaced"] in capsys.readouterr().out
    ask.ensure_tasks_moved()  # done: a quiet no-op
    assert calls == [state]
    assert capsys.readouterr().out == ""


def test_the_line_is_one_line() -> None:
    assert ask.TASKS_MOVED.count("\n") == 1 and ask.TASKS_MOVED.endswith("\n")


def test_a_failed_reingest_is_named_takes_the_line_away_and_retries(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The line on disk is what says "done": left after a failed re-ingest it would read as
    done while the old task text stayed retrievable."""
    state.write_text(OLD_STATE, encoding="utf-8")
    calls: list[Path] = []

    def boom(root: Path, p: Path) -> None:
        calls.append(p)
        raise RuntimeError("catalogue locked")

    monkeypatch.setattr(ask, "_reingest_state", boom)
    monkeypatch.setattr(ask, "_pkm_root", lambda: Path("/fake/root"))

    ask.ensure_tasks_moved()  # must not raise
    assert not state.exists()
    assert ask.tasks_moved_pending() is True
    ask.ensure_tasks_moved()
    assert len(calls) == 2
    out = capsys.readouterr().out
    assert out.count("catalogue locked") == 2
    assert ask.REFRESH_NOTES["failed"].split("{")[0] in out


def test_no_pkm_root_is_fail_open_and_named(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    state.write_text(OLD_STATE, encoding="utf-8")
    monkeypatch.setattr(ask, "_pkm_root", lambda: None)
    ask.ensure_tasks_moved()  # must not raise
    assert ask.REFRESH_NOTES["failed"].split("{")[0] in capsys.readouterr().out
    assert ask.tasks_moved_pending() is True


# --- reconcile-or-refuse: the re-ingest never extracts over an unregistered artefact -- #


def _pkm_tmp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                  extractors: str = "{}") -> Path:
    from pkm.catalogue import run_migrations
    root = tmp_path / "pkm"
    for d in ("cache", "logs", "sources"):
        (root / d).mkdir(parents=True)
    run_migrations(root)
    cfg = tmp_path / "pkm.yaml"
    cfg.write_text(f"root_dir: {root}\nextractors: {extractors}\n", encoding="utf-8")
    monkeypatch.setattr(ask.C, "PKM_CONFIG", cfg)
    monkeypatch.setattr(ask, "_pkm_root", lambda: root)
    return root


def _fake_extract(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("pkm.extract.extract", lambda root, cfg, **kw: calls.append(kw))
    return calls


def test_the_replacement_reconciles_before_it_extracts(
    state: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from life_agent.core import derivations as D
    from pkm.catalogue import open_catalogue
    root = _pkm_tmp_root(tmp_path, monkeypatch)
    key = D.expand_key("q", model="m-2026", prompt_template="P", temperature=0.0, max_tokens=9)
    D.record(root, key, b"terms", lineage=[])          # recorded file-first, row lagging
    extracts = _fake_extract(monkeypatch)

    ask.ensure_tasks_moved()

    assert len(extracts) == 1                            # nothing registerable was pending …
    with open_catalogue(root) as conn:                   # … because it was registered FIRST
        assert conn.execute("SELECT count(*) FROM artifacts WHERE cache_key = ?",
                            [key.cache_key]).fetchone()[0] == 1
    assert ask.REFRESH_NOTES["replaced"] in capsys.readouterr().out


def test_the_replacement_refuses_to_extract_while_a_registerable_key_is_pending(
    state: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from life_agent.core import derivations as D
    root = _pkm_tmp_root(tmp_path, monkeypatch)
    key = D.expand_key("q", model="m-2026", prompt_template="P", temperature=0.0, max_tokens=9)
    D.record(root, key, b"terms", lineage=[])
    monkeypatch.setattr(ask.D, "reconcile", lambda root: D.ReconcileCounts())
    extracts = _fake_extract(monkeypatch)

    ask.ensure_tasks_moved()

    assert extracts == []                                # never reached the sweep
    out = capsys.readouterr().out
    assert ask.REFRESH_NOTES["blocked"].format(n=1) in out
    assert ask.REFRESH_NOTES["failed"].split("{")[0] not in out
    assert ask.tasks_moved_pending() is True             # taken away: the next ask retries


# --- end to end: after the replacement no old task text is retrievable --------------- #


def test_after_the_replacement_no_old_task_text_is_retrievable(
    state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real pandoc, real ingest, extract and index: the old state document is ingested the
    way ask used to ingest it, then replaced. Every word of the old text then finds nothing,
    and a question about the tasks finds the one line."""
    import pkm.extract
    from pkm.catalogue import open_catalogue
    from pkm.producers.pandoc import installed_pandoc_version
    from pkm.retrieval import search
    root = _pkm_tmp_root(tmp_path, monkeypatch, extractors=(
        f'{{pandoc: {{version: "{installed_pandoc_version()}", config: {{}}}}}}'))
    # Markdown routes to pandoc (docling only after pandoc fails), but extract wants every
    # producer that could read it declared; narrowed to pandoc, so CI needs no docling.
    real = pkm.extract.extract
    monkeypatch.setattr(pkm.extract, "extract",
                        lambda root, cfg, **kw: real(root, cfg, producer_name="pandoc", **kw))
    state.write_text(OLD_STATE, encoding="utf-8")
    ask._reingest_state(root, state)                     # the corpus as the old list left it
    with open_catalogue(root) as conn:
        assert search(conn, "zebra licence")             # the old text was retrievable

    ask.ensure_tasks_moved()

    with open_catalogue(root) as conn:
        for word in ("buy", "oat", "milk", "renew", "zebra", "licence"):
            assert search(conn, word) == [], word
        hits = search(conn, "owner tasks list")
        # pandoc curls the apostrophe; the text is otherwise the line, and only the line
        assert [h.chunk_text.replace("\u2019", "'") for h in hits] == [ask.TASKS_MOVED]


# --- the deleted code stays deleted ----------------------------------------- #


def test_ask_imports_nothing_of_the_task_list() -> None:
    tree = ast.parse(Path(ask.__file__).read_text(encoding="utf-8"))
    names = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    names += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [n for n in names if n.startswith("life_agent.tasks")]


def test_the_task_package_is_gone() -> None:
    src = Path(__file__).resolve().parent.parent / "src" / "life_agent"
    assert not (src / "tasks").exists()
    assert not (src / "reach" / "web").exists()
    assert not (src / "reach" / "telegram.py").exists()


# --- drift gate: the note table is rendered, never ad-hoc ------------------ #


def test_refresh_notes_render() -> None:
    assert set(ask.REFRESH_NOTES) == {"replaced", "failed", "blocked"}
    assert "oops" in ask.REFRESH_NOTES["failed"].format(error="oops")
    assert "7" in ask.REFRESH_NOTES["blocked"].format(n=7)
