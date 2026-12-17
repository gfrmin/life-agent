"""ask's one-line replacement of the task state, at every path the pkm root declares for it.

The task list this repo kept is gone. pkm had ingested its state document, possibly at more
than one declared path (two aliases of one file among them). Each gets one line saying the
tasks are kept elsewhere and is re-ingested: pkm serves only the path-current version of a
path, so no old task text stays retrievable. Done is what the catalogue says.
"""

from __future__ import annotations

import ast
import re
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ask

OLD_STATE = "# Tasks\n\n- buy oat milk\n- renew the zebra licence\n"  # synthetic task text
OLD_WORDS = ("buy", "oat", "milk", "renew", "zebra", "licence")


# --- a real pkm root ---------------------------------------------------------------------


def _root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: Sequence[Path],
          other: Sequence[Path] = ()) -> Path:
    """A migrated pkm root whose manifest declares ``declared`` under the task tag (and
    ``other`` under another), extracting markdown with the installed pandoc."""
    import pkm.extract
    from pkm.catalogue import run_migrations
    from pkm.producers.pandoc import installed_pandoc_version
    root = tmp_path / "pkm"
    for d in ("cache", "logs", "sources"):
        (root / d).mkdir(parents=True)
    run_migrations(root)
    lines = ["version: 1", "sources:"]
    lines += [f"  - path: {p}\n    tags: [gtd, tasks]" for p in declared]
    lines += [f"  - path: {p}\n    tags: [notes]" for p in other]
    (root / "sources" / "sources.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    cfg = tmp_path / "pkm.yaml"
    cfg.write_text(f'root_dir: {root}\nextractors: {{pandoc: {{version: '
                   f'"{installed_pandoc_version()}", config: {{}}}}}}\n', encoding="utf-8")
    monkeypatch.setattr(ask.C, "PKM_CONFIG", cfg)
    monkeypatch.setattr(ask, "_pkm_root", lambda: root)
    # Markdown routes to pandoc (docling only after pandoc fails), but extract wants every
    # producer that could read it declared; narrowed to pandoc, so CI needs no docling.
    real = pkm.extract.extract
    monkeypatch.setattr(pkm.extract, "extract",
                        lambda root, cfg, **kw: real(root, cfg, producer_name="pandoc", **kw))
    return root


def _ingest_old(root: Path, paths: Sequence[Path]) -> None:
    """The corpus as the old task list left it: the old text ingested at each path in turn,
    a different version each time (as its stamp made it), so each is path-current at its
    path; two aliases of one file hold one version each, written in turn."""
    for n, p in enumerate(paths):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{OLD_STATE}- version {n}\n", encoding="utf-8")
        ask._reingest_state(root, p)


def _found(root: Path, query: str) -> set[str]:
    from pkm.catalogue import open_catalogue
    from pkm.retrieval import search
    with open_catalogue(root) as conn:
        return {h.source_path for h in search(conn, query, k=50)}


def _three_paths(tmp_path: Path) -> list[Path]:
    """Two aliases of one file (a symlinked directory) and a path in another data root,
    none of them under a KB."""
    real = tmp_path / "drive" / "kb" / "tasks" / "state.md"
    real.parent.mkdir(parents=True)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "drive").symlink_to(tmp_path / "drive")
    alias = tmp_path / "home" / "drive" / "kb" / "tasks" / "state.md"
    elsewhere = tmp_path / "data" / "life" / "tasks" / "state.md"
    return [real, alias, elsewhere]


# --- the declared paths --------------------------------------------------------------


def test_the_task_states_are_the_paths_declared_under_the_tag_spelled_as_ingest_spells_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _three_paths(tmp_path)
    notes = tmp_path / "notes.md"
    root = _root(tmp_path, monkeypatch, paths, other=[notes])
    assert ask.declared_task_states(root) == paths  # the alias is not resolved


def test_a_root_declaring_no_task_state_is_a_quiet_no_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = _root(tmp_path, monkeypatch, [], other=[tmp_path / "notes.md"])
    calls: list[Path] = []
    monkeypatch.setattr(ask, "_reingest_state", lambda root, p: calls.append(p))
    ask.ensure_tasks_moved()
    assert calls == [] and capsys.readouterr().out == ""
    (root / "sources" / "sources.yaml").unlink()
    ask.ensure_tasks_moved()
    assert calls == [] and capsys.readouterr().out == ""


def test_each_path_gets_its_own_bytes_so_each_can_be_path_current() -> None:
    a, b = Path("/path/to/a/tasks/state.md"), Path("/path/to/b/tasks/state.md")
    assert ask.moved_text(a) != ask.moved_text(b)
    assert ask.moved_text(a).startswith(ask.TASKS_MOVED)


# --- end to end: after the replacement no old task text is retrievable -------------------


def test_after_the_replacement_no_old_task_text_is_retrievable_at_any_declared_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Real pandoc, ingest, extract and index, over a root whose task state is declared at
    three paths, two of them aliases of one file, none under the KB of the running shell."""
    paths = _three_paths(tmp_path)
    root = _root(tmp_path, monkeypatch, paths)
    _ingest_old(root, paths)
    assert _found(root, "zebra licence") == {str(p) for p in paths}  # retrievable everywhere

    ask.ensure_tasks_moved()

    for word in OLD_WORDS:
        assert _found(root, word) == set(), word
    assert _found(root, "owner tasks another list") == {str(p) for p in paths}
    assert ask.tasks_not_replaced(root) == []
    out = capsys.readouterr().out
    assert all(ask.REFRESH_NOTES["replaced"].format(path=p) in out for p in paths)
    ask.ensure_tasks_moved()  # done: a quiet no-op
    assert capsys.readouterr().out == ""


def test_the_line_is_the_only_text_a_question_about_tasks_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pkm.catalogue import open_catalogue
    from pkm.retrieval import search
    path = tmp_path / "kb" / "tasks" / "state.md"
    root = _root(tmp_path, monkeypatch, [path])
    _ingest_old(root, [path])
    ask.ensure_tasks_moved()
    with open_catalogue(root) as conn:
        hits = search(conn, "owner tasks list")
    # pandoc curls the apostrophe and drops the comment; the text is the line, and only it
    assert [h.chunk_text.replace("\u2019", "'") for h in hits] == [ask.TASKS_MOVED]


# --- done is what the catalogue says ---------------------------------------------------


def test_a_ctrl_c_during_the_reingest_leaves_the_path_not_replaced_and_the_next_ask_does_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pkm.extract
    path = tmp_path / "kb" / "tasks" / "state.md"
    root = _root(tmp_path, monkeypatch, [path])
    _ingest_old(root, [path])
    working = pkm.extract.extract

    def interrupted(*a: object, **kw: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(pkm.extract, "extract", interrupted)
    with pytest.raises(KeyboardInterrupt):
        ask.ensure_tasks_moved()
    assert path.read_text(encoding="utf-8") == ask.moved_text(path)  # the line is on disk …
    assert ask.tasks_not_replaced(root) == [path]                    # … and is not done

    monkeypatch.setattr(pkm.extract, "extract", working)
    ask.ensure_tasks_moved()
    assert ask.tasks_not_replaced(root) == []
    assert _found(root, "zebra") == set()


def test_a_failed_reingest_is_named_never_raised_and_the_path_stays_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "kb" / "tasks" / "state.md"
    root = _root(tmp_path, monkeypatch, [path])
    _ingest_old(root, [path])

    def boom(root: Path, p: Path) -> None:
        raise RuntimeError("catalogue locked")

    monkeypatch.setattr(ask, "_reingest_state", boom)
    ask.ensure_tasks_moved()  # must not raise
    ask.ensure_tasks_moved()  # and the next ask tries again
    out = capsys.readouterr().out
    assert out.count("catalogue locked") == 2
    assert ask.REFRESH_NOTES["failed"].split("{")[0] in out
    assert ask.tasks_not_replaced(root) == [path]


def test_a_catalogue_that_cannot_be_read_is_named_and_answered_as_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _root(tmp_path, monkeypatch, [tmp_path / "kb" / "tasks" / "state.md"])

    def locked(root: Path) -> list[Path]:
        raise OSError("held by an extraction")

    monkeypatch.setattr(ask, "tasks_not_replaced", locked)
    ask.ensure_tasks_moved()  # must not raise
    assert "held by an extraction" in capsys.readouterr().out


# --- a directory that is not there ---------------------------------------------------------


def test_a_missing_directory_inside_an_empty_one_is_never_made_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """An unmounted drive's mount point is an empty directory: making the task directory
    inside it would make a shadow of the drive."""
    mount = tmp_path / "mnt" / "drive"
    path = mount / "kb" / "tasks" / "state.md"
    root = _root(tmp_path, monkeypatch, [path])
    _ingest_old(root, [path])
    shutil.rmtree(mount / "kb")  # the drive goes; its mount point stays, empty

    ask.ensure_tasks_moved()

    assert list(mount.iterdir()) == []
    assert ask.REFRESH_NOTES["absent"].format(path=path) in capsys.readouterr().out
    assert ask.tasks_not_replaced(root) == [path]


def test_a_missing_directory_inside_a_used_one_is_made_and_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tmp_path / "data"
    path = data / "life" / "tasks" / "state.md"
    root = _root(tmp_path, monkeypatch, [path])
    _ingest_old(root, [path])
    shutil.rmtree(data / "life")
    (data / "other").mkdir()  # the parent holds other things: a real directory, not a mount

    ask.ensure_tasks_moved()

    assert ask.tasks_not_replaced(root) == []
    assert _found(root, "zebra") == set()


# --- reconcile-or-refuse: the re-ingest never extracts over an unregistered artefact -- #


def test_the_replacement_reconciles_before_it_extracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from life_agent.core import derivations as D
    from pkm.catalogue import open_catalogue
    path = tmp_path / "kb" / "tasks" / "state.md"
    root = _root(tmp_path, monkeypatch, [path])
    key = D.expand_key("q", model="m-2026", prompt_template="P", temperature=0.0, max_tokens=9)
    D.record(root, key, b"terms", lineage=[])          # recorded file-first, row lagging

    ask.ensure_tasks_moved()

    with open_catalogue(root) as conn:                   # registered FIRST, then extracted
        assert conn.execute("SELECT count(*) FROM artifacts WHERE cache_key = ?",
                            [key.cache_key]).fetchone()[0] == 1
    assert ask.tasks_not_replaced(root) == []


def test_the_replacement_refuses_to_extract_while_a_registerable_key_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from life_agent.core import derivations as D
    path = tmp_path / "kb" / "tasks" / "state.md"
    root = _root(tmp_path, monkeypatch, [path])
    key = D.expand_key("q", model="m-2026", prompt_template="P", temperature=0.0, max_tokens=9)
    D.record(root, key, b"terms", lineage=[])
    monkeypatch.setattr(ask.D, "reconcile", lambda root: D.ReconcileCounts())
    extracts: list[object] = []
    monkeypatch.setattr("pkm.extract.extract", lambda *a, **kw: extracts.append(kw))

    ask.ensure_tasks_moved()

    assert extracts == []                                # never reached the sweep
    out = capsys.readouterr().out
    assert ask.REFRESH_NOTES["blocked"].format(n=1) in out
    assert ask.tasks_not_replaced(root) == [path]        # the next ask retries


# --- the deleted code stays deleted ----------------------------------------------------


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


_GONE = re.compile(
    r"life_agent\.tasks|\btasks\.(?:events|store|commands|knowledge|closed|read|project)\b"
    r"|reach[./](?:web|trips|telegram)\b|gtd-web|trips-web|mail-to-tasks|mail_to_tasks"
    r"|TASKS_CLOSED|TELEGRAM_REACH|JARVIS_USER_ID|import[-_]open")


def test_no_code_names_what_is_gone() -> None:
    """Code, wrappers and units describe what is there; the history is in git (CLAUDE.md).
    A retirement note in a README may name what went; code may not."""
    repo = Path(__file__).resolve().parent.parent
    files = [p for d in ("src", "scripts", "bin", "eval", "config", "packaging")
             for p in sorted((repo / d).rglob("*"))
             if p.is_file() and p.suffix not in {".md", ".pyc", ".duckdb"}]
    named = [f"{p.relative_to(repo)}:{n}" for p in files
             for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace")
                                      .splitlines(), 1) if _GONE.search(line)]
    assert named == []


# --- drift gate: the note table is rendered, never ad-hoc ----------------------------------


def test_refresh_notes_render() -> None:
    assert set(ask.REFRESH_NOTES) == {"replaced", "absent", "unchecked", "failed", "blocked"}
    assert "/p" in ask.REFRESH_NOTES["replaced"].format(path="/p")
    assert "/p" in ask.REFRESH_NOTES["absent"].format(path="/p")
    assert "oops" in ask.REFRESH_NOTES["unchecked"].format(error="oops")
    assert "oops" in ask.REFRESH_NOTES["failed"].format(path="/p", error="oops")
    assert "7" in ask.REFRESH_NOTES["blocked"].format(n=7)
