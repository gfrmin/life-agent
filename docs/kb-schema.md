# The knowledge base (`$LIFE_AGENT_KB`) schema

`life-agent` is **the system**; your knowledge lives **on your disk**, not in this repo
(PRINCIPLES §12). The tooling reads a configurable path:

```
LIFE_AGENT_KB   # default: $HOME/.life-agent/kb
```

Point it wherever you keep your stuff (`export LIFE_AGENT_KB=~/.life-agent/kb`). Everything
below lives **under `$LIFE_AGENT_KB`**. None of it is committed here — it is personal and may
be large. (The pkm content-addressed cache + DuckDB catalogue are separate, at the paths named
in your `PKM_CONFIG` yaml.)

## Layout

- **`config/`** — the machine's declared truth:
  - `data-sources.yaml` — which roots to ingest (the real registry; fake schema in
    `config/data-sources.example.yaml` in-repo). Read by `scripts/data_source_registry.py` /
    `scripts/ingest_sources.py`.
  - `mail-corpus.yaml`, `comparison-corpus.yaml` — corpus declarations for mail ingestion and
    the frozen comparison.
- **`pii-patterns.txt`** — the private denylist for the fail-closed PII guard
  (copy from `config/pii-patterns.txt.example`; see README "Contributing").
- **`FAILURES.md`** — the dogfood failure log: one entry per question the system couldn't
  answer well. **This list is the spec**
  (dogfood misses, not speculation, drive what gets built).
- **`eval/`** — the answer-grounded eval sets and logs (`questions.yaml`,
  `scripts/run_eval.py` output, dogfood session notes) and `eval/comparison/` — a frozen
  historical comparison record (snapshot, grades, report).
- **`tasks/`** — the task list this repo kept until 2026-12-17, when the owner's tasks moved
  to another list and its code was deleted: `events.jsonl` (the append-only event ledger,
  his history, kept and read by nothing here), `gtd.db` (its SQLite read-model, a fold of
  that ledger) and `state.md` (now one line saying the tasks are kept elsewhere: ask writes and
  ingests it at every path the pkm root declares for the old task state).
- **`jarvis/jarvis.db`** — the legacy pre-event-sourcing task store, kept **read-only** as a
  natural pre-cutover snapshot.
- **`ocr-cache/`** — on-demand OCR results from `scripts/needle.sh` (cached, re-used).
- **`owner.md`** — the owner profile (`bin/ask-live "/tell …"`): the identity lens that pins
  who "I" is in answers.
- **`docs/data-seams.md`** — the verified, machine-specific data map (which data lives where on
  this machine). Out-of-tree because it names personal paths.
- **`raw/`, `wiki/`, `notes/`** — **legacy Phase-0 artifacts.** The compiled-wiki approach was
  measured and retired (see git history). These stay
  only as archives; no tooling writes them.

## Conventions

- Citations are mandatory on every answer path; provenance is structural (CLAUDE.md rule 3).
- Dates absolute (YYYY-MM-DD). Names as the owner uses them.
- Everything here is sensitive personal data — it stays under `$LIFE_AGENT_KB`, never in the
  repo, never pushed anywhere.
