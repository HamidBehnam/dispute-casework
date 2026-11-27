"""The corpus files of one eCFR snapshot and their load into the chunk store.

A snapshot directory holds the part as XML and as rendered HTML, chunks.jsonl,
embeddings.npy (float32, row-aligned with chunks.jsonl) and manifest.json,
which records the sha256 of the other four.

A load inserts the snapshot's rows beside the live ones and then makes it the
active snapshot in one transaction; the tiers see only the active snapshot's
rows, so a load that stops part way changes nothing they can read.
"""

import asyncio
import hashlib
import json
import uuid
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt

from dispute_casework.database import LOADER, DatabaseSettings, connect, engine
from dispute_casework.ecfr import Paragraph
from dispute_casework.foundry import (
    EMBEDDING_DEPLOYMENT,
    EMBEDDING_DIMENSIONS,
    FoundrySettings,
)
from dispute_casework.retrieval import METADATA_COLUMNS, SCHEMA, TABLE, open_store

SNAPSHOT = "2023-04-19"
PART = "1005"
SNAPSHOT_DIR = Path("corpus/ecfr") / SNAPSHOT
MANIFEST = "manifest.json"
XML = f"part-{PART}.xml"
HTML = f"part-{PART}.html"
CHUNKS = "chunks.jsonl"
EMBEDDINGS = "embeddings.npy"
CONTENT_FORMAT_VERSION = "1"


def chunk_content(paragraph: Paragraph) -> str:
    """The one string that is embedded, keyword-indexed and reranked."""
    return "\n".join(
        [paragraph.paragraph_id, " > ".join(paragraph.heading_path), paragraph.text]
    )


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
    """The verified snapshot files, refused unless they match the query path."""
    manifest = verified_manifest(directory)
    require_listed(manifest, XML, HTML, CHUNKS, EMBEDDINGS)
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
    with connect(database, options=f"-c role={LOADER}") as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.corpus_snapshots (snapshot_id, ecfr_date)"
            " VALUES (%s, %s) ON CONFLICT (snapshot_id) DO NOTHING",
            (snapshot_id, manifest["snapshot"]),
        )
    loader = engine(database, pool_size=1, max_overflow=0, options=f"-c role={LOADER}")
    try:
        store = open_store(loader, settings)
        store.add_embeddings(
            texts=[chunk["content"] for chunk in chunks],
            embeddings=vectors.tolist(),
            metadatas=[
                {name: chunk[name] for name in METADATA_COLUMNS if name in chunk}
                | {
                    "snapshot": date.fromisoformat(manifest["snapshot"]),
                    "access_label": chunk.get("access_label", "public"),
                    "corpus_snapshot": snapshot_id,
                }
                for chunk in chunks
            ],
            ids=[
                str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL, f"{snapshot_id}:{chunk['paragraph_id']}"
                    )
                )
                for chunk in chunks
            ],
        )
        activate(database, snapshot_id, manifest)
        store.delete(filter={"corpus_snapshot": {"$ne": snapshot_id}})
    finally:
        asyncio.run(loader.close())


def activate(
    database: DatabaseSettings, snapshot_id: str, manifest: dict[str, Any]
) -> None:
    """Checks the loaded rows against the manifest and makes the snapshot active."""
    with connect(database, options=f"-c role={LOADER}") as connection:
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
        for procedure in manifest.get("procedures", []):
            connection.execute(
                f"INSERT INTO {SCHEMA}.procedure_versions (procedure_id, version,"
                " access_label, reviewed_by, reviewed_on, sha256) VALUES"
                " (%(procedure_id)s, %(version)s, %(access_label)s, %(reviewed_by)s,"
                " %(reviewed_on)s, %(sha256)s)"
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
