"""The corpus files of one eCFR snapshot and their load into the chunk store.

A snapshot directory holds the part as XML and as rendered HTML, chunks.jsonl,
embeddings.npy (float32, row-aligned with chunks.jsonl), the procedure files
its chunks were built from in procedures/, and manifest.json, which records the
sha256 of each of them.

A load holds an advisory lock for its whole run, so a second load is refused
while it runs. It records the snapshot and its procedure versions, inserts the
snapshot's rows beside the live ones and then makes it the active snapshot in
one transaction; the tiers see only the active snapshot's rows, so a load that
stops part way changes nothing they can read.
"""

import asyncio
import hashlib
import json
import re
import uuid
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt
from psycopg import Connection

from dispute_casework.database import LOADER, DatabaseSettings, connect, engine
from dispute_casework.ecfr import ACCESS_LABEL, Paragraph, parse_part
from dispute_casework.foundry import (
    EMBEDDING_DEPLOYMENT,
    EMBEDDING_DIMENSIONS,
    FoundrySettings,
)
from dispute_casework.procedures import read_procedures, require_reviewed
from dispute_casework.retrieval import METADATA_COLUMNS, SCHEMA, TABLE, open_store

SNAPSHOT = "2023-04-19"
PART = "1005"
SNAPSHOT_DIR = Path("corpus/ecfr") / SNAPSHOT
# The arm docs/results/0011-corpus-comparison.json publishes as the default.
DEFAULT_SNAPSHOT_DIR = Path("corpus/ecfr") / f"{SNAPSHOT}-content-format-2"
MANIFEST = "manifest.json"
XML = f"part-{PART}.xml"
HTML = f"part-{PART}.html"
CHUNKS = "chunks.jsonl"
EMBEDDINGS = "embeddings.npy"
PROCEDURES = "procedures"
# Any bigint other than the one langchain-postgres takes around CREATE EXTENSION.
LOAD_LOCK = 1_005_000_008
LAST_DESIGNATOR = re.compile(r"(.*\S)\([^()]+\)")


def chunk_contents(paragraphs: list[Paragraph], content_format: str) -> list[str]:
    """The one string per paragraph that is embedded, keyword-indexed and reranked.

    Format 1 is the paragraph ID, the heading path and the text, one per line.
    Format 2 adds the text of the paragraph's ancestors, outermost first, before
    its own, and the text of its descendants after it, so that a lead-in and its
    list items each carry the other.
    """
    by_id = {paragraph.paragraph_id: paragraph for paragraph in paragraphs}
    ancestors: dict[str, list[str]] = {p.paragraph_id: [] for p in paragraphs}
    for paragraph in paragraphs:
        parent = parent_id(paragraph.source, paragraph.paragraph_id)
        while parent:
            if parent in by_id:
                ancestors[paragraph.paragraph_id].insert(0, parent)
            parent = parent_id(paragraph.source, parent)
    descendants: dict[str, list[str]] = {paragraph_id: [] for paragraph_id in by_id}
    for paragraph_id, above in ancestors.items():
        for ancestor in above:
            descendants[ancestor].append(paragraph_id)
    contents = []
    for paragraph in paragraphs:
        lines = [paragraph.paragraph_id, " > ".join(paragraph.heading_path)]
        if content_format == "1":
            lines.append(paragraph.text)
        elif content_format == "2":
            context = ancestors[paragraph.paragraph_id]
            lines += [by_id[paragraph_id].text for paragraph_id in context]
            lines.append(paragraph.text)
            lines += [by_id[d].text for d in descendants[paragraph.paragraph_id]]
        else:
            raise ValueError(f"unknown content format {content_format}")
        contents.append("\n".join(lines))
    return contents


def parent_id(source: str, paragraph_id: str) -> str | None:
    """The ID one level up, from the ID alone; None at the top of a paragraph tree.

    A comment 1005.11(c)-2.i sits under 1005.11(c)-2; a regulation or Appendix A
    paragraph 1005.11(c)(2)(i) under 1005.11(c)(2); a procedure has no parent.
    """
    if source == "commentary":
        base, _, outline = paragraph_id.rpartition("-")
        return f"{base}-{outline.rpartition('.')[0]}" if "." in outline else None
    if source in ("regulation", "appendix"):
        found = LAST_DESIGNATOR.fullmatch(paragraph_id)
        return found[1] if found else None
    return None


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verified_manifest(directory: Path) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(
        (directory / MANIFEST).read_text(encoding="utf-8")
    )
    for name, recorded in manifest["files"].items():
        if sha256(directory / name) != recorded:
            raise ValueError(f"{name} does not match the sha256 in {MANIFEST}")
    return manifest


def require_listed(manifest: dict[str, Any], *names: str) -> None:
    for name in names:
        if name not in manifest["files"]:
            raise ValueError(f"{name} has no sha256 in {MANIFEST}")


def read_corpus(
    directory: Path,
) -> tuple[dict[str, Any], list[dict[str, str]], npt.NDArray[np.float32]]:
    """The verified snapshot files, refused unless they match the query path, each
    record carries its source's label, every procedure record is a reviewed
    file's paragraph and every record is the chunk its part and procedure files
    rebuild. Each record gains its paragraph's own text, without the ID, the
    heading path or the text of other paragraphs."""
    manifest = verified_manifest(directory)
    require_listed(manifest, XML, HTML, CHUNKS, EMBEDDINGS)
    listed = manifest.get("procedures", [])
    if len({row["procedure_id"] for row in listed}) != len(listed):
        raise ValueError(f"{MANIFEST} lists a procedure more than once")
    embedding = manifest["embedding"]
    if (embedding["model"], embedding["dimensions"]) != (
        EMBEDDING_DEPLOYMENT,
        EMBEDDING_DIMENSIONS,
    ):
        raise ValueError(
            f"{MANIFEST} records {embedding['model']} at {embedding['dimensions']}"
            f" dimensions; queries use {EMBEDDING_DEPLOYMENT} at {EMBEDDING_DIMENSIONS}"
        )
    chunks = [
        json.loads(line)
        for line in (directory / CHUNKS).read_text(encoding="utf-8").splitlines()
    ]
    counted = dict(Counter(chunk["source"] for chunk in chunks))
    if counted != manifest["chunks"]:
        raise ValueError(
            f"{CHUNKS} holds {counted}; {MANIFEST} lists {manifest['chunks']}"
        )
    for chunk in chunks:
        if chunk["source"] == "procedure":
            continue
        rule = ACCESS_LABEL.get(chunk["source"])
        if rule is None:
            raise ValueError(f"no access-label rule for {chunk['source']}")
        if chunk.get("access_label", rule) != rule:
            raise ValueError(
                f"{chunk['paragraph_id']} is labelled {chunk['access_label']};"
                f" the rule is {rule}"
            )
    # Every procedure record must be a reviewed file's paragraph, as rendered.
    folder = directory / PROCEDURES
    procedures = (
        read_procedures(
            folder, {c["paragraph_id"] for c in chunks if c["source"] != "procedure"}
        )
        if folder.is_dir()
        else []
    )
    require_reviewed(procedures)
    rows = {procedure.path.name: procedure.version_row() for procedure in procedures}
    for row in manifest.get("procedures", []):
        if rows.get(row.get("file", "")) != row:
            raise ValueError(f"{row.get('file')} does not match {MANIFEST}")
    if len(rows) != len(manifest.get("procedures", [])):
        raise ValueError(f"{PROCEDURES}/ holds files {MANIFEST} does not list")
    expected = {}
    for procedure in procedures:
        paragraphs = procedure.paragraphs(PART)
        contents = chunk_contents(paragraphs, manifest["content_format_version"])
        for paragraph, content in zip(paragraphs, contents, strict=True):
            expected[paragraph.paragraph_id] = {
                "content": content,
                "access_label": procedure.record.access_label,
                "procedure_id": procedure.record.procedure_id,
                "procedure_version": procedure.record.version,
            }
    held = {c["paragraph_id"]: c for c in chunks if c["source"] == "procedure"}
    if held.keys() != expected.keys():
        raise ValueError(
            f"{CHUNKS} does not hold exactly the paragraphs of the listed procedures"
        )
    for paragraph_id, chunk in held.items():
        fields = expected.get(paragraph_id, {})
        if not fields or {key: chunk.get(key) for key in fields} != fields:
            raise ValueError(f"{paragraph_id} does not match its procedure file")
    paragraphs = parse_part(
        (directory / XML).read_bytes(), (directory / HTML).read_bytes()
    )
    paragraphs += [p for procedure in procedures for p in procedure.paragraphs(PART)]
    rebuilt = {
        paragraph.paragraph_id: (content, paragraph.text)
        for paragraph, content in zip(
            paragraphs,
            chunk_contents(paragraphs, manifest["content_format_version"]),
            strict=True,
        )
    }
    for chunk in chunks:
        found = rebuilt.get(chunk["paragraph_id"])
        if found is None or found[0] != chunk["content"]:
            raise ValueError(
                f"{chunk['paragraph_id']} is not the chunk {XML}, {HTML} and"
                f" {PROCEDURES}/ rebuild"
            )
        chunk["own_text"] = found[1]
    vectors = np.load(directory / EMBEDDINGS)
    if (
        vectors.shape != (len(chunks), EMBEDDING_DIMENSIONS)
        or vectors.dtype != np.float32
    ):
        raise ValueError(
            f"{EMBEDDINGS} is {vectors.dtype} {vectors.shape}; expected float32"
            f" ({len(chunks)}, {EMBEDDING_DIMENSIONS})"
        )
    return manifest, chunks, vectors


def load(
    database: DatabaseSettings, directory: Path, settings: FoundrySettings
) -> None:
    """Loads the snapshot as the loader role and makes it the one the tiers see."""
    manifest, chunks, vectors = read_corpus(directory)
    snapshot_id = sha256(directory / MANIFEST)
    with connect(database, options=f"-c role={LOADER}", autocommit=True) as connection:
        locked = connection.execute(
            "SELECT pg_try_advisory_lock(%s)", (LOAD_LOCK,)
        ).fetchone()
        if locked != (True,):
            raise RuntimeError("another corpus load is running")
        with connection.transaction():
            connection.execute(
                f"INSERT INTO {SCHEMA}.corpus_snapshots (snapshot_id, ecfr_date)"
                " VALUES (%s, %s) ON CONFLICT (snapshot_id) DO NOTHING",
                (snapshot_id, manifest["snapshot"]),
            )
            for procedure in manifest.get("procedures", []):
                connection.execute(
                    f"INSERT INTO {SCHEMA}.procedure_versions (procedure_id,"
                    " version, access_label, reviewed_by, reviewed_on, sha256)"
                    " VALUES (%(procedure_id)s, %(version)s, %(access_label)s,"
                    " %(reviewed_by)s, %(reviewed_on)s, %(sha256)s)"
                    " ON CONFLICT (procedure_id, version) DO NOTHING",
                    procedure,
                )
                recorded = connection.execute(
                    f"SELECT sha256 FROM {SCHEMA}.procedure_versions"
                    " WHERE procedure_id = %s AND version = %s",
                    (procedure["procedure_id"], procedure["version"]),
                ).fetchone()
                if recorded != (procedure["sha256"],):
                    raise ValueError(
                        f"procedure {procedure['procedure_id']} version"
                        f" {procedure['version']} was loaded before with other content"
                    )
        loader = engine(
            database, pool_size=1, max_overflow=0, options=f"-c role={LOADER}"
        )
        try:
            store = open_store(loader, settings)
            store.add_embeddings(
                texts=[chunk["content"] for chunk in chunks],
                embeddings=vectors.tolist(),
                metadatas=[
                    {name: chunk[name] for name in METADATA_COLUMNS if name in chunk}
                    | {
                        "snapshot": date.fromisoformat(manifest["snapshot"]),
                        "access_label": chunk["access_label"]
                        if chunk["source"] == "procedure"
                        else ACCESS_LABEL[chunk["source"]],
                        "corpus_snapshot": snapshot_id,
                    }
                    for chunk in chunks
                ],
                ids=[
                    str(
                        uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"{snapshot_id}:{chunk['paragraph_id']}",
                        )
                    )
                    for chunk in chunks
                ],
            )
            activate(connection, snapshot_id, manifest)
            store.delete(filter={"corpus_snapshot": {"$ne": snapshot_id}})
        finally:
            asyncio.run(loader.close())


def activate(
    connection: Connection[Any], snapshot_id: str, manifest: dict[str, Any]
) -> None:
    """Checks the loaded rows against the manifest and makes the snapshot active,
    in one transaction on the loader connection given."""
    with connection.transaction():
        loaded = dict(
            connection.execute(
                f"SELECT source, count(*) FROM {SCHEMA}.{TABLE}"
                " WHERE corpus_snapshot = %s GROUP BY source",
                (snapshot_id,),
            ).fetchall()
        )
        if loaded != manifest["chunks"]:
            raise ValueError(
                f"loaded rows {loaded} differ from the manifest's {manifest['chunks']}"
            )
        connection.execute(
            f"UPDATE {SCHEMA}.corpus_snapshots SET active = false"
            " WHERE active AND snapshot_id <> %s",
            (snapshot_id,),
        )
        connection.execute(
            f"UPDATE {SCHEMA}.corpus_snapshots SET active = true"
            " WHERE snapshot_id = %s",
            (snapshot_id,),
        )
