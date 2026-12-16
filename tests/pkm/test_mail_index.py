"""pkm.mail_index: the Message-IDs of the mail pkm already holds, read without writing."""
from __future__ import annotations

from pathlib import Path

from pkm.catalogue import catalogue_path, run_migrations
from pkm.config import Config, ExtractorConfig
from pkm.extract import extract
from pkm.ingest import ingest_sources
from pkm.mail_index import email_message_ids
from pkm.producers.email_producer import installed_email_version


def _store(tmp_path: Path, mails: dict[str, str]) -> Path:
    root = tmp_path / "knowledge"
    for d in ("cache", "logs", "sources"):
        (root / d).mkdir(parents=True)
    run_migrations(root)
    docs = tmp_path / "docs"
    docs.mkdir()
    for name, text in mails.items():
        (docs / name).write_text(text, encoding="utf-8")
    (root / "sources" / "sources.yaml").write_text(
        f"version: 1\nsources:\n  - path: {docs}\n    recursive: true\n", encoding="utf-8")
    ingest_sources(root)
    config = Config(root_dir=root, source=root / "config.yaml", extractors={
        "email": ExtractorConfig(version=installed_email_version(), config={})})
    assert extract(root, config).failed == 0
    return root


def test_reads_the_message_id_of_every_extracted_email(tmp_path: Path) -> None:
    root = _store(tmp_path, {
        "a.eml": "From: a@b\nMessage-ID: <one@example.org>\nSubject: A\n\nBody.\n",
        "b.eml": "From: a@b\nMessage-ID: two@example.org\nSubject: B\n\nBody.\n",
        "c.eml": "From: a@b\nSubject: no id\n\nBody.\n",
    })
    before = catalogue_path(root).stat().st_mtime_ns
    assert email_message_ids(root) == frozenset({"<one@example.org>", "two@example.org"})
    assert catalogue_path(root).stat().st_mtime_ns == before          # read-only


def test_a_store_with_no_catalogue_holds_nothing(tmp_path: Path) -> None:
    assert email_message_ids(tmp_path / "empty") == frozenset()
