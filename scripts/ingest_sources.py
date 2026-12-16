#!/usr/bin/env python3
"""ingest_sources.py — promote the declarative data-source registry into pkm.

Reads ``data-sources.yaml`` (see data_source_registry.py), and for each *enabled*
root materialises it into pkm's ``sources.yaml`` and runs ``pkm ingest``. This is
the step that replaces the manual "copy the printed snippet, then run pkm ingest"
dance that ``mail_bridge.py`` ends with.

Two adapters, dispatched on ``kind``:

  - **filetree** — enumerate the included files (current on-disk state, not the
    nightly plocate index) and emit one per-file ``sources.yaml`` entry each, with
    the root's tags. Matches the existing per-file corpus convention and records the
    real declared path (no symlink indirection — real files already carry their
    extension, which is all pkm's router needs).
  - **jmap** — Fastmail mailboxes, staged by ``mail_bridge.py`` over JMAP as ``.eml``
    files in the root's staging dir (incrementally, from the stored Email state), then a
    single ``recursive`` directory entry pointing at it. The local Maildir is never read.

New entries are **merged** into pkm's existing ``sources.yaml`` (deduped by path,
tags unioned) — never clobbering the curated corpus. ``--dry-run`` prints the merged
manifest and skips both the write and ``pkm ingest``.

With ``--extract``, the run is **preflighted**: every producer the config declares is
checked against what is installed, and all of the drifted ones are named before any work
begins. pkm's own guard is per-producer and lazy, so it reports one drifted producer per
full pass over the corpus; this reports them together. ``--no-preflight`` opts out.

Run from the repo root:
    uv run --project . python scripts/ingest_sources.py --dry-run
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from life_agent.core import config
from life_agent.core.jmap import JmapError, open_session

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mail_bridge
from data_source_registry import (
    AVAILABILITY_OPTIONAL,
    Registry,
    RegistryError,
    Root,
    _matches,
    _pat_match,
    assert_roots_ingestable,
    default_registry_path,
    load_registry,
)

# pkm now lives in this monorepo (src/pkm); the `pkm` console script runs under this project.
PKM_DIR = Path(os.environ.get("PKM_DIR") or Path(__file__).resolve().parents[1])
DEFAULT_PKM_CONFIG = Path(
    os.environ.get("PKM_CONFIG", "~/.config/life-agent/pkm.yaml")
).expanduser()
SOURCES_MANIFEST_VERSION = 1


# --------------------------------------------------------------------------- #
# Adapters: registry root -> sources.yaml entries
# --------------------------------------------------------------------------- #


def _prune_patterns(exclude: tuple[str, ...]) -> tuple[str, ...]:
    """Directory-prune patterns derived from excludes that end in ``/**`` (which
    exclude a whole subtree): ``**/.git/**`` -> ``**/.git``, ``git/**`` -> ``git``.
    A non-subtree exclude (e.g. ``**/._*``, a per-file glob) yields nothing."""
    return tuple(p[:-3] for p in exclude if p.endswith("/**"))


def enumerate_filetree(root: Root) -> list[Path]:
    """Included regular files under ``root.path`` (current state, via os.walk).
    Symlinked subdirectories are not descended (pkm doesn't traverse them either).

    Excluded subtrees are *pruned* from the walk rather than filtered after the
    fact, so a root like ``archive/`` does not pay to crawl every ``.git`` object
    tree or cloned-repo it then discards (the result is identical either way)."""
    base = root.path
    if not base.is_dir():
        raise RegistryError(f"{root.id}: path is not a directory: {base}")
    prune = _prune_patterns(root.exclude)
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        if prune:
            dirnames[:] = [
                d
                for d in dirnames
                if not any(
                    _pat_match(Path(os.path.relpath(Path(dirpath) / d, base)).as_posix(), pp)
                    for pp in prune
                )
            ]
        for name in filenames:
            p = Path(dirpath) / name
            rel = Path(os.path.relpath(p, base)).as_posix()
            if _matches(rel, root.include, root.exclude) and p.is_file():
                out.append(p)
    return sorted(out)


def _staging_dir(root: Root) -> Path:
    return root.staging_dir or (config.KB / "staging" / root.id)


def held_message_ids(pkm_root: Path) -> frozenset[str]:
    """The Message-IDs (normalised as mail_bridge compares them) of the mail the pkm store
    already holds, from whatever corpus it came: a message already there is not staged again,
    because its JMAP bytes would make it a second source (pkm.mail_index)."""
    return mail_bridge.held_ids(pkm_root)


def build_jmap_staging(root: Root, *, dry_run: bool,
                       session_fn: Callable[[], Any] = open_session,
                       known_message_ids: frozenset[str] = frozenset()) -> Path:
    """Stage the included Fastmail mailboxes over JMAP as a ``.eml`` tree (mail_bridge.sync).
    Returns the staging directory to register with pkm. A failed download fails the root:
    pkm must not be told the corpus is complete when it is not. ``known_message_ids`` (as
    written or normalised) are messages pkm already holds; they are not staged."""
    staging = _staging_dir(root)
    known = frozenset(m for m in map(mail_bridge.normalise_message_id, known_message_ids)
                      if m)
    try:
        report = mail_bridge.sync(session_fn(), staging, list(root.include),
                                  list(root.exclude), dry_run=dry_run,
                                  known_message_ids=known)
    except (JmapError, mail_bridge.SelectionError) as e:
        raise RegistryError(f"{root.id}: {e}") from e
    print(f"  {root.id}: {mail_bridge.describe(report, dry_run=dry_run)} -> {staging}")
    if report.failed:
        raise RegistryError(f"{root.id}: {report.failed} message(s) failed to download; "
                            "the state was not advanced, so the next run retries them")
    return staging


def entries_for_root(root: Root, *, dry_run: bool,
                     known_message_ids: frozenset[str] = frozenset()) -> list[dict]:
    """sources.yaml entries for one enabled root."""
    if root.kind == "filetree":
        files = enumerate_filetree(root)
        print(f"  {root.id}: {len(files)} file(s) under {root.path}")
        return [_entry(str(p), root.tags) for p in files]
    if root.kind == "jmap":
        staging = build_jmap_staging(root, dry_run=dry_run,
                                     known_message_ids=known_message_ids)
        entry = _entry(str(staging), root.tags)
        entry["recursive"] = True
        return [entry]
    raise RegistryError(f"{root.id}: unknown kind {root.kind!r}")


def _entry(path: str, tags: tuple[str, ...]) -> dict:
    entry: dict = {"path": path}
    if tags:
        entry["tags"] = list(tags)
    return entry


# --------------------------------------------------------------------------- #
# Merge into pkm's existing sources.yaml (dedupe by path, union tags)
# --------------------------------------------------------------------------- #


def merge_entries(existing: list[dict], new: list[dict]) -> list[dict]:
    """Merge ``new`` into ``existing``, keyed by ``path``. Tags are unioned;
    ``recursive`` is preserved if set on either side. Order: existing first
    (stable), then any genuinely-new paths."""
    by_path: dict[str, dict] = {}
    order: list[str] = []
    for e in [*existing, *new]:
        path = e["path"]
        if path not in by_path:
            by_path[path] = {"path": path}
            order.append(path)
        merged = by_path[path]
        tags = sorted({*merged.get("tags", []), *e.get("tags", [])})
        if tags:
            merged["tags"] = tags
        if e.get("recursive") or merged.get("recursive"):
            merged["recursive"] = True
    return [by_path[p] for p in order]


def _load_existing(sources_yaml: Path) -> list[dict]:
    if not sources_yaml.exists():
        return []
    data = yaml.safe_load(sources_yaml.read_text(encoding="utf-8")) or {}
    return list(data.get("sources") or [])


def _pkm_root(pkm_config: Path) -> Path:
    """Where the content store lives, per the pkm config. Both this file's absence and a
    config without a `root_dir` are the same failure for a newcomer — the store has no
    address — so both say what to copy rather than naming a key they have never seen."""
    if not pkm_config.exists():
        raise RegistryError(
            f"pkm config not found: {pkm_config}\n"
            "It names the content store this ingest writes into. To start from the "
            "documented example:\n"
            f"    mkdir -p {pkm_config.parent}\n"
            f"    cp config/pkm.example.yaml {pkm_config}\n"
            f"    $EDITOR {pkm_config}      # set `root_dir` (and your pandoc version)\n"
            "Point $PKM_CONFIG elsewhere if you keep it somewhere else; SETUP.md §3 "
            "walks the whole path."
        )
    data = yaml.safe_load(pkm_config.read_text(encoding="utf-8"))
    root = data.get("root_dir")
    if not isinstance(root, str):
        raise RegistryError(
            f"pkm config {pkm_config} has no string root_dir — it names the directory "
            "the content store lives in. See config/pkm.example.yaml."
        )
    return Path(root).expanduser()


def _write_sources(sources_yaml: Path, entries: list[dict]) -> None:
    sources_yaml.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Managed in part by life-agent/scripts/ingest_sources.py from the\n"
        "# declarative data-sources registry. Existing entries are preserved.\n"
    )
    body = yaml.safe_dump(
        {"version": SOURCES_MANIFEST_VERSION, "sources": entries},
        sort_keys=False,
        allow_unicode=True,
    )
    tmp = sources_yaml.with_suffix(".yaml.tmp")
    tmp.write_text(header + body, encoding="utf-8")
    tmp.replace(sources_yaml)  # atomic


# --------------------------------------------------------------------------- #
# Preflight: the extractor versions this run is about to depend on
# --------------------------------------------------------------------------- #

#: What a probe reports when the producer is declared but cannot be interrogated at all.
UNAVAILABLE = "unavailable"


class Drift(NamedTuple):
    """One producer whose installed version is not the one the pkm config declares."""

    producer: str
    declared: str
    installed: str

    def line(self) -> str:
        return (f"  {self.producer}: config declares {self.declared!r}, "
                f"installed is {self.installed!r}")


def declared_versions(pkm_config: Path) -> dict[str, str]:
    """The version each producer is declared at under ``extractors:``."""
    cfg = yaml.safe_load(pkm_config.read_text(encoding="utf-8")) or {}
    return {name: str((spec or {}).get("version", ""))
            for name, spec in (cfg.get("extractors") or {}).items()}


def _default_probes() -> dict[str, Callable[[], str]]:
    """pkm owns version discovery; this is a lookup table over it, never a second
    implementation. Imported lazily so a test can inject its own probes without
    importing the producer modules at all."""
    from pkm.producers.docling import installed_docling_version
    from pkm.producers.email_producer import installed_email_version
    from pkm.producers.pandoc import installed_pandoc_version
    from pkm.producers.tesseract import installed_tesseract_version
    from pkm.producers.unstructured import installed_unstructured_version

    return {"pandoc": installed_pandoc_version,
            "docling": installed_docling_version,
            "unstructured": installed_unstructured_version,
            "tesseract": installed_tesseract_version,
            "email": installed_email_version}


def version_drift(declared: Mapping[str, str],
                  probes: Mapping[str, Callable[[], str]] | None = None) -> list[Drift]:
    """EVERY producer whose installed version disagrees with the declared one.

    All of them, never only the first. pkm's own guard is correct but *lazy*: it
    constructs a producer when a source first routes to it, so a run that aborts on
    docling has said nothing about unstructured or tesseract, and the next run aborts
    on the next one. Three of five had drifted on 2026-09-20 and each cost a full pass
    over the corpus to discover.

    A producer the config does not declare is not checked — pkm only requires config for
    the producers routing actually reaches. A probe that raises is itself drift (declared,
    but not answering), reported with its reason rather than swallowed.
    """
    table = _default_probes() if probes is None else probes
    out: list[Drift] = []
    for name, want in declared.items():
        probe = table.get(name)
        if probe is None:
            continue
        try:
            got = probe()
        except Exception as e:  # any discovery failure is drift, and hiding it only
            got = f"{UNAVAILABLE} ({type(e).__name__})"  # defers the same abort
        if got != want:
            out.append(Drift(name, want, got))
    return out


def preflight(pkm_config: Path,
              probes: Mapping[str, Callable[[], str]] | None = None) -> list[Drift]:
    """The drift this run would hit, read before any work is done."""
    return version_drift(declared_versions(pkm_config), probes)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def stages(*, extract: bool, chunk: bool) -> list[list[str]]:
    """Pure: the `pkm` stage sequence for one promote. `ingest` alone only
    registers sources; `--extract`/`--chunk` complete the searchable promote.
    Porcelain owns the sequencing knowledge:
    a chunk pass is always followed by `rebuild-index`, because chunks the
    FTS index hasn't seen are silently invisible to search."""
    plan: list[list[str]] = [["ingest"]]
    if extract:
        plan.append(["extract"])
    if chunk:
        plan.append(["chunk", "--backfill"])
        plan.append(["rebuild-index"])
    return plan


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--registry", type=Path, default=default_registry_path())
    ap.add_argument("--pkm-config", type=Path, default=DEFAULT_PKM_CONFIG)
    ap.add_argument(
        "--dry-run", action="store_true",
        help="print merged sources.yaml; don't write or ingest",
    )
    ap.add_argument(
        "--no-ingest", action="store_true",
        help="stage + write sources.yaml but skip `pkm ingest`",
    )
    ap.add_argument(
        "--extract", action="store_true",
        help="after ingest, run `pkm extract` (run producers)",
    )
    ap.add_argument(
        "--chunk", action="store_true",
        help="after extract, run `pkm chunk --backfill` then `pkm rebuild-index` "
             "(make the new chunks searchable)",
    )
    ap.add_argument(
        "--no-preflight", action="store_true",
        help="skip the extractor version check and let `pkm extract` abort where it "
             "would (for deliberately extracting only what the matching producers "
             "handle)",
    )
    args = ap.parse_args()

    try:
        registry: Registry = load_registry(args.registry)
        # Guard before any staging: never ingest the agent's own KB or the pkm
        # content store (circular). Fail-closed — a misconfigured root aborts here.
        assert_roots_ingestable(registry.roots, pkm_config=args.pkm_config)
        pkm_root = _pkm_root(args.pkm_config)
        sources_yaml = pkm_root / "sources" / "sources.yaml"

        # Before any staging: if the producers this run will need have drifted from what
        # the config declares, say so now and name them all. `pkm extract` would find out
        # too — one producer at a time, each time after a full pass over the corpus.
        if args.extract and not args.dry_run and not args.no_preflight:
            drifts = preflight(args.pkm_config)
            if drifts:
                print("error: extractor versions have drifted from "
                      f"{args.pkm_config}:", file=sys.stderr)
                for d in drifts:
                    print(d.line(), file=sys.stderr)
                print("edit the config to declare what is installed (this does not "
                      "re-extract or invalidate anything: routing reads successes "
                      "version-blind, so existing artifacts keep their old keys), or "
                      "install the declared versions. --no-preflight runs anyway.",
                      file=sys.stderr)
                return 2

        enabled = [r for r in registry.roots if r.enabled]
        # An `optional` root that isn't on this machine is a fact about the machine, not an
        # error: skip it and SAY SO. Previously one absent root raised out of
        # enumerate_filetree and aborted every other root's ingest, so a corpus that is
        # only partly present could not be ingested at all. A `required` root still fails
        # loudly — the point is to distinguish the two, not to make absence cheap.
        absent = [r for r in enabled
                  if r.availability == AVAILABILITY_OPTIONAL and not r.resolves()]
        for root in absent:
            print(f"  ! {root.id}: optional root not present here ({root.path}) — SKIPPED")
        enabled = [r for r in enabled if r not in absent]
        print(f"promoting {len(enabled)} enabled root(s) into {sources_yaml}:")
        known = (held_message_ids(pkm_root) if any(r.kind == "jmap" for r in enabled)
                 else frozenset())
        new_entries: list[dict] = []
        for root in enabled:
            new_entries.extend(entries_for_root(root, dry_run=args.dry_run,
                                                known_message_ids=known))

        existing = _load_existing(sources_yaml)
        merged = merge_entries(existing, new_entries)
        added = len(merged) - len(existing)
        print(
            f"\n{len(existing)} existing + {len(new_entries)} generated -> "
            f"{len(merged)} merged ({added} new path(s))"
        )
    except (RegistryError, OSError) as e:
        raise SystemExit(f"error: {e}") from e

    if args.dry_run:
        print("\n--- merged sources.yaml (dry-run) ---")
        print(
            yaml.safe_dump(
                {"version": SOURCES_MANIFEST_VERSION, "sources": merged},
                sort_keys=False, allow_unicode=True,
            )
        )
        return 0

    _write_sources(sources_yaml, merged)
    print(f"wrote {sources_yaml}")

    if args.no_ingest:
        print("skipping `pkm ingest` (--no-ingest)")
        return 0

    for stage in stages(extract=args.extract, chunk=args.chunk):
        print(f"running `pkm {' '.join(stage)}`...")
        proc = subprocess.run(
            ["uv", "run", "--project", str(PKM_DIR), "pkm", "--config",
             str(args.pkm_config), *stage],
            check=False,
        )
        if proc.returncode != 0:
            return proc.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
