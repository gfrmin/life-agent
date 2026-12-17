#!/usr/bin/env python3
"""ask — the dogfood "ask anything" REPL over the LIVE pkm catalogue, with citations.

One command -> an `ask> ` loop that, per question, answers through the one executor
(:func:`life_agent.core.ask_client.answer`: the bridge's decider over the live corpus),
renders the reply with its citations, then captures a one-key good/bad verdict into a dated
session log under $LIFE_AGENT_KB. The captured misses are the spec for what to build next.

Run (from the repo root, for pkm.retrieval + duckdb). One-shot argv is the SAME line
grammar as the REPL:
    bin/ask-live                                   # interactive REPL
    bin/ask-live "what is my ID?"                  # answer once, prompt for a verdict
    bin/ask-live "/tell My name is …"              # record an authoritative owner fact
    bin/ask-live --k 12 "what is my ID?"           # wider retrieval context
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import readline  # noqa: F401  -- enables line editing / history at the input() prompts
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import citation_guard as guard  # sibling script: deterministic citation-faithfulness gate
import duckdb
import yaml

# Shared infra (metered LLM call, secret lookup, source rendering, the resolved KB /
# PKM_CONFIG paths) lives in the installed life_agent package (see life-agent's pyproject).
import life_agent.core as C
import life_agent.core.ask_client as AC
import life_agent.core.decisions as DEC
import life_agent.core.derivations as D
import life_agent.core.outcomes as O
import life_agent.core.reactions as R
import life_agent.owner as owner
from life_agent.core import config as CFG
from life_agent.core.retrieval import connect


def _pkm_root() -> Path | None:
    """The pkm knowledge root, or None when unresolvable (derivation caching and the
    startup reconcile are skipped; answering itself fails in ``connect``)."""
    return CFG.pkm_root()


def _is_lock_error(msg: str) -> bool:
    """True if a DuckDB error message means the catalogue is held by another process (a
    running extraction). Pure, so it's unit-tested in place of an un-reproducible live lock."""
    m = msg.lower()
    return "lock" in m or "conflict" in m or "being used" in m


def _cards_from_set(hits: list[dict[str, Any]]) -> list[tuple[C.SourceCard, float]]:
    """Pure: render a retrieval set as numbered cards."""
    return [(C.SourceCard(n=i + 1, text=h["chunk_text"].strip(), origin=h["origin"],
                          as_of=None), h["score"]) for i, h in enumerate(hits)]


DEFAULT_K = 8  # matches phase1_answer.py's synthesis-context default

# The ONE line grammar: identical in the REPL and in
# one-shot argv. Each entry is (form, meaning, example); the example is parsed by the
# drift-gate test, so an entry the parser stops accepting fails CI, not the owner.
GRAMMAR: tuple[tuple[str, str, str], ...] = (
    ("QUESTION", "cited answer over the live corpus",
     "what is my ID?"),
    ("/tell FACT", "record an authoritative owner fact",
     "/tell My name is Ada Lovelace"),
    ("/react ID g|b", "verdict a past answer by its decision-id — a deferred "
                      "dogfood verdict (only abstain verdicts move the fold)",
     "/react 8af95b2f bad"),
    ("/q", "quit (also /quit, /exit, Ctrl-D)",
     "/q"),
)


def grammar_text() -> str:
    """Pure: the grammar table rendered for humans — the REPL banner, every usage
    error, and the --help epilog all print THIS, so they cannot disagree."""
    width = max(len(form) for form, _, _ in GRAMMAR)
    return "\n".join(f"  {form.ljust(width)}  {meaning}" for form, meaning, _ in GRAMMAR)


@dataclass(frozen=True)
class Parsed:
    """One parsed input line. ``kind`` dispatches; the rest is that kind's payload."""
    kind: str  # "ask" | "tell" | "react" | "quit" | "empty" | "error"
    question: str = ""
    fact: str = ""
    did: str = ""       # /react: the decision-id prefix to verdict
    valence: str = ""   # /react: the canonical verdict ("good" | "bad")
    error: str = ""


# /react takes a single bit — the same one-key verdict as the inline prompt, or its
# spelled-out form, normalised to the reactions.VALENCES vocabulary. No free text: the only
# expensive resource in the loop is the owner's prose, so we elicit only the bit.
_VALENCE_ALIASES: dict[str, str] = {"g": "good", "good": "good", "b": "bad", "bad": "bad"}


def _error(message: str) -> Parsed:
    return Parsed(kind="error", error=f"{message}\nthe grammar:\n{grammar_text()}")


def parse_line(line: str) -> Parsed:
    """Pure: parse one input line under the contract's grammar. Anything ambiguous or
    unknown is a loud ``error`` naming the rule — never silently reinterpreted
    (invariant 3)."""
    line = line.strip()
    if not line:
        return Parsed(kind="empty")
    if line in ("/q", "/quit", "/exit"):
        return Parsed(kind="quit")
    if line == "/tell" or line.startswith("/tell "):
        fact = line[len("/tell"):].strip()
        return Parsed(kind="tell", fact=fact) if fact else _error("usage: /tell FACT")
    if line == "/react" or line.startswith("/react "):
        parts = line[len("/react"):].strip().split()
        if len(parts) != 2:
            return _error("usage: /react DECISION_ID g|b")
        valence = _VALENCE_ALIASES.get(parts[1].lower())
        if valence is None:
            return _error(f"usage: /react DECISION_ID g|b "
                          f"(verdict must be g/b, got {parts[1]!r})")
        return Parsed(kind="react", did=parts[0], valence=valence)
    if line.startswith("/"):
        return _error(f"unknown command {line.split()[0]!r}")
    return Parsed(kind="ask", question=line)


# --- the executor read-path (--executor): the bridge decides, the body enacts --------- #
# Drive the question through the bridge's decider (core.executor) over the capability bridge,
# render the decision in the SAME credence grammar the in-process lookup family uses, and
# log the terminal lookup decision to the calibration log so the owner's g/b verdict folds into
# u(wrong) through the EXISTING reaction loop (the bridge's /log_decision owns the write, shaping
# it as the lookup family's own; the in-session verdict binds to its content-addressed id).
# Flag-gated; the default path is untouched.
# The stack URLs are read ONCE (ask_client); these are bindings, not reads.
EXECUTOR_BRIDGE = AC.BRIDGE
EXECUTOR_DOWN = AC.DOWN
# the last executor decision's id (the bridge's content-addressed "ab-…") — the in-session g/b
# verdict binds to it (the executor analogue of LOOKUP_LAST.answer_cache_key); None when the last
# answer was a miss / narrative / bridge-down (nothing foldable to bind).
EXECUTOR_LAST: str | None = None
# the last executor decision's own structured View (life_agent.core.executor.View) — held so a
# downstream consumer can build a real decision_view instead of re-parsing the rendered free
# text: the rendered string alone does not let a consumer recognise the credence grammar's own
# withholding renderings, so a free-text decline detector reads every withholding as an
# assertion. Reset at the top of answer_via_executor like every other "*_LAST" seam; None when
# the last call never reached a decision (bridge down) — never a stale prior question's view.
EXECUTOR_VIEW_LAST: dict[str, Any] | None = None
# when set (the gate's executor arm), logged decisions carry this run_id so in-gate rows are
# distinguishable from live traffic in decisions.jsonl; None (live) posts no run_id and the
# bridge's default ("answer-brain") rules.
EXECUTOR_RUN_ID: str | None = None
# when set (the gate's --gate-loo executor arm), _edge_curves holds this question's own
# graded rows out of the fold — the held-out reading's discipline: a question's decide
# never conditions on evidence derived from itself (in-sample curves = §17.4's leakage
# re-enacted). None (live and run-3-shaped gates) folds the whole log.
EXECUTOR_HOLD_OUT_QUESTION_ID: str | None = None


def _http_post(url: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    # delegates to the ONE transport (ask_client.post_json), which carries the
    # bridge's error body in the raised HTTPError instead of discarding it
    return AC.post_json(url, payload)


def _executor_ready() -> bool:
    """The bridge must answer /ready with a decider configured. The body never falls back —
    a down stack is NAMED (interaction contract), never substituted with another answer."""
    return AC._ready()


def answer_via_executor(question: str, k: int
                        ) -> tuple[str, list[C.SourceCard], dict[int, float]]:
    """Ask's EXECUTOR-LANE SURFACE over the one driver
    (:func:`life_agent.core.ask_client.answer`): route → retrieve → probe → extract →
    /decide, then render in the shared credence grammar. The driver posts the one
    /log_decision body and, on a down stack, commits the declared gate +
    appends the unavailability record; this surface owns ask's concerns — the
    EXECUTOR_* globals, cards/scores, and the interaction contract's EXECUTOR_DOWN string —
    and is what run_eval's typed arm calls DIRECTLY (the full dispatch's in-process
    fallback must never silently switch a gate's arm)."""
    global EXECUTOR_LAST, EXECUTOR_VIEW_LAST
    EXECUTOR_LAST = None
    EXECUTOR_VIEW_LAST = None
    r = AC.answer(question, k, bridge=EXECUTOR_BRIDGE,
                  post=_http_post, run_id=EXECUTOR_RUN_ID,
                  ready=_executor_ready,
                  hold_out_question_id=EXECUTOR_HOLD_OUT_QUESTION_ID)
    if r.view is None:
        return (EXECUTOR_DOWN, [], {})
    EXECUTOR_VIEW_LAST = r.view
    EXECUTOR_LAST = r.decision_id
    pairs = _cards_from_set(r.view["hits"])
    cards = [c for c, _ in pairs]
    scores = {c.n: s for c, s in pairs}
    return (r.text, cards, scores)


# --- presentation --------------------------------------------------------- #
def _sources_inline(cards: list[C.SourceCard], scores: dict[int, float]) -> str:
    return ", ".join(f"{Path(c.origin).name}({scores.get(c.n, 0.0):.2f})" for c in cards)


def render(text: str, cards: list[C.SourceCard], scores: dict[int, float],
           audit: guard.CitationAudit | None = None) -> None:
    print(f"\n{text}\n")
    if cards:
        print("sources:")
        for c in cards:
            print(f"  [{c.n}] {Path(c.origin).name}  ({scores.get(c.n, 0.0):.2f})")
    if audit is not None and not audit.ok:
        print(audit.footer())  # ⚠ unverified: a cited fact wasn't found in its source
    print()


# --- feedback capture (the dogfood signal) -------------------------------- #
def log_entry(question: str, text: str, cards: list[C.SourceCard],
              scores: dict[int, float], verdict: str, *, when: str,
              unverified: str = "") -> str:
    """Render one dogfood log block. Pure (no I/O, no clock) so it is unit-tested."""
    lines = [
        f"## {when}  {verdict}",
        f"Q: {question}",
        f"A: {text}",
    ]
    if cards:
        lines.append(f"sources: {_sources_inline(cards, scores)}")
    if unverified:  # citation-guard flagged a cited fact not present in its source
        lines.append(f"unverified: {unverified}")
    return "\n".join(lines) + "\n"


def append_log(entry: str) -> Path:
    """Append a block to today's dated dogfood log under $LIFE_AGENT_KB (never the repo).
    Writes the session header once when the file is first created."""
    log = C.KB / "eval" / f"dogfood-{datetime.now():%Y-%m-%d}.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    new = not log.exists()
    with log.open("a", encoding="utf-8") as fh:
        if new:
            fh.write(f"# Dogfood session {datetime.now():%Y-%m-%d}\n\n")
        fh.write(entry + "\n")
    return log


def _unverified_summary(audit: guard.CitationAudit | None) -> str:
    """Compact one-line summary of a citation audit for the dogfood log ('' when clean)."""
    if audit is None or audit.ok:
        return ""
    parts = [f"[{n}] {claim}" for claim, n in audit.unsupported]
    if audit.dangling:
        parts.append("dangling " + ",".join(f"[{n}]" for n in audit.dangling))
    return "; ".join(parts)


def capture(question: str, text: str, cards: list[C.SourceCard], scores: dict[int, float],
            audit: guard.CitationAudit | None = None) -> None:
    """One-key good/bad verdict — a single bit, no free text (the only expensive resource in
    the loop is the owner's prose). Frictionless: `g`/`b` logs immediately; Enter skips. A
    citation-guard flag is logged regardless of verdict."""
    try:
        choice = input("[g]ood / [b]ad / Enter=next > ").strip().lower()
    except EOFError:
        print()
        return
    verdict = {"g": "GOOD", "b": "BAD"}.get(choice)
    if not verdict:
        return
    log = append_log(log_entry(question, text, cards, scores, verdict,
                               when=f"{datetime.now():%H:%M}",
                               unverified=_unverified_summary(audit)))
    print(f"→ logged {verdict} to {log}\n")
    _record_reaction(question, verdict)


def submit_reaction(event: R.ReactionEvent, *, reactions_path: Path,
                    post: Any = None) -> str:
    """Record ONE owner verdict — through the bridge's ``/log_reaction`` when it is reachable,
    by appending straight to the reaction log when it is not. Returns which path took it
    (``"bridge"`` / ``"direct"``), and never writes BOTH (the bridge owns the append on its
    own path).

    Why route it at all: ``bridge/server.py``'s ``/log_reaction`` is the ONLY place a verdict
    folds into the decider live, so a verdict appended directly here reaches it only when
    the log is next read — late, not lost. ask-live's verdicts
    go through the bridge (`core/ask_client.react`).

    Fail-open, deliberately: the reaction log is the source of truth for the utility fold —
    a verdict must never be LOST because the bridge is down, misconfigured, or 404s on a
    decision it cannot see. Any bridge failure falls back to the direct append this function
    replaced. The bridge is skipped outright (no pointless round-trip) for an unbound verdict
    (empty ``decision_id`` — nothing for it to look up) and whenever the caller named a
    reaction log OTHER than the production one, since the bridge writes only its own."""
    post = post if post is not None else _http_post
    if event.decision_id and reactions_path == C.REACTIONS_LOG:
        try:
            post(f"{EXECUTOR_BRIDGE}/log_reaction",
                 {"decision_id": event.decision_id, "valence": event.valence})
            return "bridge"
        except Exception:
            pass  # fail-open: fall through to the direct append — never lose a verdict
    R.append(reactions_path, event)
    return "direct"


def _record_reaction(question: str, verdict: str) -> None:
    """§4.4 reaction loop: record the verdict (one bit) as a structured reaction, joined to
    the decision it grades by ``decision_id`` (the answer's cache key). The producer
    (`reactions.load_reactions`) decides what folds — v0 conditions u(wrong) only on clean
    lookup abstain-verdicts; everything else is recorded, not folded. Written through
    :func:`submit_reaction` (bridge-first, so the decider folds it live). Fail-open
    and named: a calibration-log write must never break the dogfood loop."""
    decision_id = EXECUTOR_LAST or ""
    try:
        submit_reaction(R.ReactionEvent(
            tx_time=O.now_iso(), question_id=DEC.question_id(question),
            decision_id=decision_id, kind="verdict",
            valence={"GOOD": "good", "BAD": "bad"}[verdict]),
            reactions_path=C.REACTIONS_LOG)
    except Exception as e:  # fail-open by contract, reason printed
        print(f"  (reaction not recorded: {e})")


def react(did_prefix: str, valence: str,
          *, decisions_path: Path = C.DECISIONS_LOG,
          reactions_path: Path = C.REACTIONS_LOG) -> int:
    """Deferred dogfood verdict (interaction-contract `know` mode): bind a verdict the owner
    authors *now* to a decision recorded *earlier*, by content-addressed ``decision_id``
    prefix — no model recompute, so it grades the answer exactly as it stood. The prefix
    resolves git-style: a unique match is required; zero or several is a loud error naming the
    options (invariant 3), never a silent pick. On a match it appends the §4.4 ``ReactionEvent``
    the fold joins, copying the decision's own ``question_id`` for linkage. The verdict is one
    bit — good/bad, no free text (the owner's prose is the loop's only expensive resource).
    Returns 0 on success, 2 on a resolve error. The fold (`reactions.load_reactions`) still
    decides what *moves*: this only records the owner's verdict — a report decision is
    recorded-not-folded, named so here. (The owner authors the bit; this is transcription.)"""
    try:
        decisions = DEC.read(decisions_path)
    except Exception as e:
        print(f"cannot read the decisions log: {e}", file=sys.stderr)
        return 2
    ids = sorted({d.decision_id for d in decisions
                  if d.decision_id and d.decision_id.startswith(did_prefix)})
    if not ids:
        print(f"no decision matches id prefix {did_prefix!r} "
              f"({len(decisions)} decisions on file)", file=sys.stderr)
        return 2
    if len(ids) > 1:
        shown = ", ".join(i[:12] for i in ids[:8])
        print(f"ambiguous id prefix {did_prefix!r} matches {len(ids)} decisions: "
              f"{shown}{' …' if len(ids) > 8 else ''} — give more characters", file=sys.stderr)
        return 2
    did = ids[0]
    d = [dd for dd in decisions if dd.decision_id == did][-1]  # latest row; context shared
    try:
        submit_reaction(R.ReactionEvent(
            tx_time=O.now_iso(), question_id=d.question_id, decision_id=did,
            kind="verdict", valence=valence), reactions_path=reactions_path)
    except Exception as e:
        print(f"verdict not recorded: {e}", file=sys.stderr)
        return 2
    folds = R.can_fold(d) and valence in ("good", "bad")
    fate = ("folds into the utility posterior on the next gate run" if folds
            else "recorded — not folded (only abstain verdicts move the fold)")
    print(f"→ {valence.upper()} on {d.family}/{d.chosen_action} {did[:12]} — {fate}")
    return 0


# --- one question, end to end --------------------------------------------- #
def ask_once(question: str, k: int) -> None:
    """Answer + render + capture. The executor answers; a down stack is NAMED, never
    substituted."""
    global EXECUTOR_LAST
    EXECUTOR_LAST = None  # clean per-question state; the dispatched path sets its own id
    text, cards, scores = answer_via_executor(question, k)
    audit = guard.audit(text, cards)  # pure and cheap — recomputed, never cached
    render(text, cards, scores, audit)
    capture(question, text, cards, scores, audit)


# --- the owner's tasks: kept elsewhere now ---------------------------------- #
# The task list this repo kept is gone; the owner's tasks are on another list. pkm had
# ingested its state document, declared in the pkm root's manifest under the tag below
# (only ask ever declared that tag), possibly at more than one path. Each such path gets one
# line saying the tasks are kept elsewhere, and is re-ingested: pkm serves only the
# path-current version of a path (SPEC §15.4), so after the replacement no task text is
# retrievable and a question about tasks finds this line. No keyword check: the line is a
# document like any other, ranked by the one argmax.
#
# Done is what the catalogue says, never what is on disk: a path is replaced when a search
# for the line finds it at that path (the line is path-current there and indexed). An ask
# killed mid-way (Ctrl-C included) leaves the path not replaced, and the next ask does it.
# Nothing silent: every outcome is printed from REFRESH_NOTES (drift-gated in
# tests/test_ask_tasks_moved.py).
TASKS_TAG = "gtd"
TASKS_MOVED = "The owner's tasks are no longer kept here: they are on another list now.\n"
REFRESH_NOTES: dict[str, str] = {
    "replaced": "task state replaced at {path}: the tasks are kept elsewhere now",
    "absent": ("task state at {path} not replaced: its directory is absent and its parent "
               "is empty (a drive not mounted?); old task text stays retrievable there "
               "until it is"),
    "unchecked": "task state not checked ({error}) — answering over the corpus as-is",
    "failed": "task state replacement failed at {path} ({error}) — answering over the corpus as-is",
    "blocked": ("task state replacement blocked: {n} recorded derivation(s) still awaiting "
                "catalogue reconciliation — not extracting (an extract sweeps unregistered "
                "artefacts); answering over the corpus as-is"),
}


class _RefreshBlockedError(Exception):
    """The re-ingest refused to extract: registerable derivations are still pending
    reconciliation (SPEC §18.9) and pkm's extract would sweep them (§6.2)."""

    def __init__(self, n: int) -> None:
        super().__init__(n)
        self.n = n


def declared_task_states(root: Path) -> list[Path]:
    """Every path the pkm root's manifest declares under TASKS_TAG, as ingest spells it
    (absolute, symlinks not resolved: two aliases of one file are two paths to pkm)."""
    from pkm.ingest import sources_yaml_path

    manifest = sources_yaml_path(root)
    if not manifest.exists():
        return []
    data: Any = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    entries = data.get("sources", []) if isinstance(data, dict) else []
    return [Path(os.path.abspath(Path(str(e["path"])).expanduser())) for e in entries
            if isinstance(e, dict) and "path" in e and TASKS_TAG in (e.get("tags") or [])]


def moved_text(path: Path) -> str:
    """The line, made unique to ``path`` by an HTML comment pandoc drops: pkm keeps one
    source per content, so the same bytes at two paths would be path-current at only one,
    and the old text would stay path-current at the other."""
    return f"{TASKS_MOVED}\n<!-- {hashlib.sha256(str(path).encode()).hexdigest()[:16]} -->\n"


def tasks_not_replaced(root: Path) -> list[Path]:
    """The declared task-state paths at which the catalogue does not yet serve the line.
    Opens the catalogue read-only; raises what opening it raises (a held lock)."""
    from pkm.retrieval import search

    declared = declared_task_states(root)
    if not declared:
        return []
    with duckdb.connect(str(root / "catalogue.duckdb"), read_only=True) as conn:
        conn.execute("INSTALL fts; LOAD fts;")
        hits = search(conn, TASKS_MOVED, k=len(declared) + 20)
    served = {h.source_path for h in hits if h.chunk_text.strip() == _plain(TASKS_MOVED)}
    return [p for p in declared if str(p) not in served]


def _plain(text: str) -> str:
    """The line as pandoc's plain output gives it (it curls the apostrophe)."""
    return text.strip().replace("'", "\u2019")


def _may_create(directory: Path) -> bool:
    """Whether a missing directory may be made: never inside an empty one, which is what an
    unmounted drive's mount point is (writing there would make a shadow of the drive)."""
    parent = directory
    while not parent.exists():
        parent = parent.parent
    return parent.is_dir() and any(parent.iterdir())


def _reingest_state(root: Path, state: Path) -> None:
    """ingest → extract → rebuild-index for the one state document.
    The porcelain order is load-bearing (interaction contract invariant 3:
    a chunk pass whose index is stale silently misses new content)."""
    from pkm.catalogue import open_catalogue
    from pkm.config import load_config as pkm_load_config
    from pkm.extract import extract as pkm_extract
    from pkm.ingest import ingest_sources
    from pkm.retrieval import build_fts_index

    ingest_sources(root, only_paths=[state])
    cfg = pkm_load_config(C.PKM_CONFIG)
    prefix = hashlib.sha256(state.read_bytes()).hexdigest()[:16]
    # Reconcile-or-refuse (SPEC §18.9 meets §6.2): the extract's orphan sweep removes every
    # file-complete artefact whose catalogue row lags. Register what is
    # registerable NOW, and if any registerable key is still pending, do not extract: the
    # caller names it, and the next ask retries.
    D.reconcile(root)
    n_pending = D.pending_registerable(root)
    if n_pending:
        raise _RefreshBlockedError(n_pending)
    pkm_extract(root, cfg, source_prefix=prefix)
    with open_catalogue(root) as wconn:
        build_fts_index(wconn)


def ensure_tasks_moved() -> None:
    """Replace the task state with the line at every declared path the catalogue does not
    yet serve it at, one path at a time (two aliases of one file are written and ingested in
    turn). A quiet no-op once every path is replaced. The CALLER must hold no catalogue
    connection. Fail-open: never raises an Exception (a KeyboardInterrupt goes through, and
    the next ask finds the path not replaced); every outcome is printed (REFRESH_NOTES)."""
    root = _pkm_root()
    if root is None:
        return
    try:
        pending = tasks_not_replaced(root)
    except Exception as e:  # a held lock, a missing catalogue: say so, answer as-is
        print(REFRESH_NOTES["unchecked"].format(error=e))
        return
    for path in pending:
        try:
            if not path.parent.is_dir():
                if not _may_create(path.parent):
                    print(REFRESH_NOTES["absent"].format(path=path))
                    continue
                path.parent.mkdir(parents=True)
            path.write_text(moved_text(path), encoding="utf-8")
            _reingest_state(root, path)
            print(REFRESH_NOTES["replaced"].format(path=path))
        except _RefreshBlockedError as e:
            print(REFRESH_NOTES["blocked"].format(n=e.n))
            return
        except Exception as e:  # fail-open by contract; the catalogue still says not done
            print(REFRESH_NOTES["failed"].format(path=path, error=e))


# --- teaching: opportunistically record an authoritative owner fact ------- #
def remember(fact: str) -> None:
    """Append an owner-told fact ('My name is …') to the owner profile. This is identity
    ground truth, not corpus evidence — it is injected into every future answer, never ingested
    into pkm. Empty facts are ignored."""
    fact = fact.strip()
    if not fact:
        return
    path = owner.append_fact(fact, when=f"{datetime.now():%Y-%m-%d %H:%M}")
    print(f"→ remembered (owner profile: {path})\n")


# --- REPL ----------------------------------------------------------------- #
def repl(conn: duckdb.DuckDBPyConnection, k: int) -> None:
    print(f"ask anything about your life — the grammar:\n{grammar_text()}\n")
    while True:
        try:
            line = input("ask> ")
        except EOFError:
            print()
            return
        p = parse_line(line)
        if p.kind == "empty":
            continue
        if p.kind == "quit":
            return
        if p.kind == "error":
            print(f"{p.error}\n")
            continue
        if p.kind == "tell":
            remember(p.fact)
            continue
        if p.kind == "react":
            react(p.did, p.valence)
            continue
        assert p.kind == "ask", p.kind  # parse_line's kind space is closed
        ask_once(p.question, k)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=f"the line grammar (REPL and one-shot):\n"
                                        f"{grammar_text()}")
    ap.add_argument("question", nargs="*",
                    help="one line in the grammar below; omit for the REPL")
    ap.add_argument("--k", type=int, default=DEFAULT_K,
                    help=f"top-k retrieval context (default {DEFAULT_K})")
    args = ap.parse_args(argv)

    # One-shot argv is the SAME grammar as a REPL line (invariant 1). The corpus-free
    # kinds are handled BEFORE any catalogue I/O: /tell works even while an extraction
    # holds the lock; a grammar error never costs a connection.
    p = parse_line(" ".join(args.question)) if args.question else None
    if p is not None and p.kind == "empty":
        p = None  # a blank argv question means the REPL, same as no question
    if p is not None:
        if p.kind == "error":
            print(p.error, file=sys.stderr)
            return 2
        if p.kind == "tell":
            remember(p.fact)
            return 0
        if p.kind == "react":
            return react(p.did, p.valence)
        if p.kind == "quit":
            return 0

    # Opportunistic catalogue reconciliation (SPEC §18.9): insert the rows for any
    # file-first derivations recorded by earlier sessions, BEFORE our read-only connection
    # opens (a writer and a reader cannot coexist). A held lock just means next time.
    root = _pkm_root()
    if root is not None:
        # best-effort by contract; on any failure the files stay authoritative — but a failure
        # of the pass itself is never silent (reconcile counts and WARNs per key)
        try:
            D.reconcile(root)
        except Exception as e:
            logging.getLogger("ask").warning(
                "startup reconcile pass failed (%s) — files stay authoritative; retried next ask",
                type(e).__name__)

    # The task state's one-line replacement, BEFORE the read-only connection opens (a
    # writer and a reader cannot coexist); once done, a quiet no-op.
    ensure_tasks_moved()

    try:
        conn = connect()
    except duckdb.Error as e:
        if _is_lock_error(str(e)):
            print("corpus locked by extraction, retry in a moment", file=sys.stderr)
            return 2
        raise

    if p is not None:
        ask_once(p.question, args.k)
    else:
        repl(conn, args.k)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
