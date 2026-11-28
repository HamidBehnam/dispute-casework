"""Builds the corpus files of the pinned eCFR snapshot, one step per command.

fetch    download the part as XML and as rendered HTML and start manifest.json
embed    write the snapshot in one content format into its own snapshot directory:
         the part, chunks.jsonl, embeddings.npy and the manifest
load     replace the chunk rows in the database named by DATABASE_URL with a
         snapshot directory, by default the published default arm's

embed and load need FOUNDRY_ENDPOINT.
"""

import argparse
import json
import shutil
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from dispute_casework.corpus import (
    CHUNKS,
    DEFAULT_SNAPSHOT_DIR,
    EMBEDDINGS,
    HTML,
    MANIFEST,
    PART,
    PROCEDURES,
    SNAPSHOT,
    SNAPSHOT_DIR,
    XML,
    chunk_contents,
    load,
    require_listed,
    sha256,
    verified_manifest,
)
from dispute_casework.database import DatabaseSettings
from dispute_casework.ecfr import PARSER_VERSION, parse_part
from dispute_casework.foundry import (
    EMBEDDING_DEPLOYMENT,
    EMBEDDING_DIMENSIONS,
    FoundrySettings,
)
from dispute_casework.procedures import (
    PROCEDURES_DIR,
    read_procedures,
    require_reviewed,
)
from dispute_casework.retrieval import embed

ECFR = "https://www.ecfr.gov/api"
PIN_REASON = (
    "2023-04-19 is the date of the last Part 1005 amendment in force. Later eCFR "
    "versions carry the amendments of 89 FR 106768, which Public Law 119-10 "
    "(May 9, 2025) disapproved before they took effect."
)
EMBEDDING_DEPLOYMENT_VERSION = "1"


def fetch(directory: Path) -> None:
    if (directory / MANIFEST).exists():
        raise ValueError(
            f"{directory} already holds a manifest;"
            " fetch writes a new snapshot directory"
        )
    if not directory.parent.is_dir():
        raise FileNotFoundError(f"{directory.parent} does not exist")
    # The renderer answers with a redirect to the same content addressed by chapter.
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        xml = client.get(
            f"{ECFR}/versioner/v1/full/{SNAPSHOT}/title-12.xml", params={"part": PART}
        )
        html = client.get(
            f"{ECFR}/renderer/v1/content/enhanced/{SNAPSHOT}/title-12",
            params={"part": PART},
        )
        versions = client.get(
            f"{ECFR}/versioner/v1/versions/title-12.json",
            params={"part": PART, "issue_date[lte]": SNAPSHOT},
        )
    for response in (xml, html, versions):
        response.raise_for_status()
    directory.mkdir(exist_ok=True)
    (directory / XML).write_bytes(xml.content)
    (directory / HTML).write_bytes(html.content)
    write_manifest(
        directory,
        {
            "snapshot": SNAPSHOT,
            "label": "unofficial eCFR snapshot",
            "sources": {XML: str(xml.url), HTML: str(html.url)},
            "latest_amendment_date": versions.json()["meta"]["latest_amendment_date"],
            "pin": {"reason": PIN_REASON, "checked": date.today().isoformat()},
            "files": {name: sha256(directory / name) for name in (XML, HTML)},
        },
    )


def corpus_chunks(
    source: Path, procedures_dir: Path, content_format: str
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """The snapshot's chunk records in one content format, and its manifest with
    their fields. Nothing is written and nothing is embedded.
    """
    manifest = verified_manifest(source)
    require_listed(manifest, XML, HTML)
    paragraphs = parse_part((source / XML).read_bytes(), (source / HTML).read_bytes())
    procedures = read_procedures(
        procedures_dir, {paragraph.paragraph_id for paragraph in paragraphs}
    )
    require_reviewed(procedures)
    labels = {}
    for procedure in procedures:
        for paragraph in procedure.paragraphs(PART):
            paragraphs.append(paragraph)
            labels[paragraph.paragraph_id] = {
                "access_label": procedure.record.access_label,
                "procedure_id": procedure.record.procedure_id,
                "procedure_version": procedure.record.version,
            }
    repeated = [
        paragraph_id
        for paragraph_id, count in Counter(p.paragraph_id for p in paragraphs).items()
        if count > 1
    ]
    if repeated:
        raise ValueError(f"paragraph IDs assigned more than once: {repeated}")
    chunks = [
        {
            "paragraph_id": paragraph.paragraph_id,
            "part": paragraph.part,
            "section": paragraph.section,
            "source": paragraph.source,
            "legal_status": paragraph.legal_status,
            "content": content,
        }
        | labels.get(paragraph.paragraph_id, {})
        for paragraph, content in zip(
            paragraphs, chunk_contents(paragraphs, content_format), strict=True
        )
    ]
    return chunks, manifest | {
        "chunks": dict(Counter(chunk["source"] for chunk in chunks)),
        "parser_version": PARSER_VERSION,
        "content_format_version": content_format,
        "procedures": [procedure.version_row() for procedure in procedures],
        "images": {
            paragraph.paragraph_id: list(paragraph.images)
            for paragraph in paragraphs
            if paragraph.images
        },
    }


def chunks_jsonl(chunks: list[dict[str, str]]) -> str:
    return "".join(json.dumps(chunk, ensure_ascii=False) + "\n" for chunk in chunks)


def embed_corpus(
    source: Path,
    target: Path,
    settings: FoundrySettings,
    procedures_dir: Path,
    content_format: str,
    today: date,
) -> None:
    """Writes the snapshot in one content format into its own snapshot directory,
    with copies of the part and of the procedure files its chunks are built from."""
    if target.resolve() == source.resolve():
        raise ValueError(
            f"{target} is the source snapshot; embed writes a new snapshot directory"
        )
    chunks, manifest = corpus_chunks(source, procedures_dir, content_format)
    late = [
        row["file"]
        for row in manifest["procedures"]
        if date.fromisoformat(row["reviewed_on"]) > today
    ]
    if late:
        raise ValueError(f"procedures reviewed after {today}: {late}")
    vectors = embed(settings, [chunk["content"] for chunk in chunks])
    (target / PROCEDURES).mkdir(parents=True, exist_ok=True)
    for name in (XML, HTML):
        shutil.copyfile(source / name, target / name)
    for procedure in manifest["procedures"]:
        shutil.copyfile(
            procedures_dir / procedure["file"], target / PROCEDURES / procedure["file"]
        )
    (target / CHUNKS).write_text(chunks_jsonl(chunks), encoding="utf-8")
    np.save(target / EMBEDDINGS, np.asarray(vectors, dtype=np.float32))
    write_manifest(
        target,
        manifest
        | {
            "files": {name: manifest["files"][name] for name in (XML, HTML)}
            | {name: sha256(target / name) for name in (CHUNKS, EMBEDDINGS)},
            "embedding": {
                "model": EMBEDDING_DEPLOYMENT,
                "deployment_version": EMBEDDING_DEPLOYMENT_VERSION,
                "dimensions": EMBEDDING_DIMENSIONS,
                "dtype": "float32",
            },
        },
    )


def write_manifest(directory: Path, manifest: dict[str, object]) -> None:
    (directory / MANIFEST).write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fetch")
    embed_command = commands.add_parser("embed")
    embed_command.add_argument("content_format")
    embed_command.add_argument("target", type=Path)
    load_command = commands.add_parser("load")
    load_command.add_argument(
        "snapshot", type=Path, nargs="?", default=DEFAULT_SNAPSHOT_DIR
    )
    arguments = parser.parse_args()
    match arguments.command:
        case "fetch":
            fetch(SNAPSHOT_DIR)
        case "embed":
            embed_corpus(
                SNAPSHOT_DIR,
                arguments.target,
                FoundrySettings(),
                PROCEDURES_DIR,
                arguments.content_format,
                datetime.now(UTC).date(),
            )
        case "load":
            load(DatabaseSettings(), arguments.snapshot, FoundrySettings())


if __name__ == "__main__":
    main()
