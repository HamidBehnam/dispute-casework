import json
import re
import shutil
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import numpy as np
import numpy.typing as npt
import psycopg
import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from langchain_postgres import PGVectorStore
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from dispute_casework import corpus
from dispute_casework.corpus import (
    DEFAULT_SNAPSHOT_DIR,
    LOAD_LOCK,
    PART,
    SNAPSHOT,
    SNAPSHOT_DIR,
    chunk_contents,
    load,
    read_corpus,
    sha256,
    verified_manifest,
)
from dispute_casework.corpus_build import EMBEDDING_DEPLOYMENT_VERSION, chunks_jsonl
from dispute_casework.database import LOADER, TIERS, DatabaseSettings, connect
from dispute_casework.ecfr import Paragraph, parse_part
from dispute_casework.engines import engine
from dispute_casework.foundry import EMBEDDING_DEPLOYMENT, FoundrySettings
from dispute_casework.procedures import read_procedures

REPOSITORY = Path(__file__).parents[1]
UNREACHED = DatabaseSettings(url="postgresql://unreached:unreached@127.0.0.1:1/x")
UNUSED = FoundrySettings(endpoint="https://unused", key="k")


def record(paragraph_id: str, text: str, source: str = "regulation") -> Paragraph:
    return Paragraph(
        paragraph_id=paragraph_id,
        part="1005",
        section="1005.11",
        source=source,
        heading_path=("§ 1005.11 Title.",),
        text=text,
    )


def test_format_1_is_id_then_heading_path_then_text() -> None:
    paragraph = Paragraph(
        paragraph_id="1005.11(c)(1)",
        part="1005",
        section="1005.11",
        source="regulation",
        heading_path=("§ 1005.11 Title.", "(c) Time limits"),
        text="(1) Ten-day period. Text.",
    )
    assert chunk_contents([paragraph], "1") == [
        "1005.11(c)(1)\n§ 1005.11 Title. > (c) Time limits\n(1) Ten-day period. Text."
    ]


def test_format_2_carries_a_lead_in_into_its_items_and_the_items_into_it() -> None:
    paragraphs = [
        record("1005.11(c)(2)", "(2) Up to 45 days, provided the institution:"),
        record("1005.11(c)(2)(i)", "(i) Provisionally credits the account;"),
        record("1005.11(c)(2)(i)(A)", "(A) Within 10 business days."),
        record("1005.11(c)(3)(i)", "(i) A paragraph whose parent has no record."),
    ]
    lead_in, item, sub_item, orphan = chunk_contents(paragraphs, "2")
    assert sub_item.split("\n")[2:] == [
        "(2) Up to 45 days, provided the institution:",
        "(i) Provisionally credits the account;",
        "(A) Within 10 business days.",
    ]
    assert lead_in.split("\n")[2:] == [
        "(2) Up to 45 days, provided the institution:",
        "(i) Provisionally credits the account;",
        "(A) Within 10 business days.",
    ]
    assert item.split("\n")[2:] == [
        "(2) Up to 45 days, provided the institution:",
        "(i) Provisionally credits the account;",
        "(A) Within 10 business days.",
    ]
    assert orphan.split("\n")[2:] == ["(i) A paragraph whose parent has no record."]


def test_format_2_follows_comment_and_model_form_ids_and_leaves_procedures_alone() -> (
    None
):
    paragraphs = [
        record("1005.11(c)-2", "2. Examples:", "commentary"),
        record("1005.11(c)-2.i", "i. First.", "commentary"),
        record("1005.11(c)-3", "3. Next.", "commentary"),
        record("Appendix-A-to-Part-1005:A-2(d)(1)", "(1) You may:", "appendix"),
        record("Appendix-A-to-Part-1005:A-2(d)(1)(i)", "(i) Withdraw.", "appendix"),
        record("1005-error-intake-1", "Log the notice.", "procedure"),
        record("1005-error-intake-1(a)", "Not a child.", "procedure"),
    ]
    contents = [content.split("\n")[2:] for content in chunk_contents(paragraphs, "2")]
    assert contents == [
        ["2. Examples:", "i. First."],
        ["2. Examples:", "i. First."],
        ["3. Next."],
        ["(1) You may:", "(i) Withdraw."],
        ["(1) You may:", "(i) Withdraw."],
        ["Log the notice."],
        ["Not a child."],
    ]


def test_an_unknown_content_format_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown content format 3"):
        chunk_contents([record("1005.11(a)", "Text.")], "3")


def test_snapshot_manifest_pins_the_four_files() -> None:
    manifest = verified_manifest(SNAPSHOT_DIR)
    assert set(manifest["files"]) == {
        "part-1005.xml",
        "part-1005.html",
        "chunks.jsonl",
        "embeddings.npy",
    }
    assert set(manifest["sources"]) == {"part-1005.xml", "part-1005.html"}
    assert manifest["snapshot"] == SNAPSHOT == manifest["latest_amendment_date"]
    assert manifest["pin"]["reason"] and manifest["pin"]["checked"]
    assert manifest["label"] == "unofficial eCFR snapshot"
    assert manifest["chunks"] == {"regulation": 741, "commentary": 1001}
    assert manifest["embedding"]["dimensions"] == 1536


def test_chunks_file_is_what_the_parser_yields_from_the_snapshot() -> None:
    _, chunks, _ = read_corpus(SNAPSHOT_DIR)
    paragraphs = parse_part(
        (SNAPSHOT_DIR / "part-1005.xml").read_bytes(),
        (SNAPSHOT_DIR / "part-1005.html").read_bytes(),
    )
    # The step-2 files hold the sections and Supplement I; the appendices came later.
    assert [chunk["content"] for chunk in chunks] == chunk_contents(
        [p for p in paragraphs if p.source in ("regulation", "commentary")], "1"
    )


def test_format_2_on_the_snapshot_brings_the_lead_ins_to_the_step_2_misses() -> None:
    paragraphs = parse_part(
        (SNAPSHOT_DIR / "part-1005.xml").read_bytes(),
        (SNAPSHOT_DIR / "part-1005.html").read_bytes(),
    )
    by_id = dict(
        zip(
            (paragraph.paragraph_id for paragraph in paragraphs),
            chunk_contents(paragraphs, "2"),
            strict=True,
        )
    )
    assert "(2) Forty-five day period." in by_id["1005.11(c)(2)(i)(A)"]
    assert "(vii) The consumer's request for documentation" in by_id["1005.11(a)(1)"]


def test_embeddings_are_float32_rows_aligned_with_chunks() -> None:
    _, chunks, vectors = read_corpus(SNAPSHOT_DIR)
    assert vectors.shape == (len(chunks), 1536)
    assert vectors.dtype == np.float32


@pytest.fixture
def database_unreached(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal is tested to come before any connection, not to fail at one.

    Every route to the database, sync or async, password or Entra, opens a
    psycopg connection, so its connect methods, and the module's alias of the
    sync one, are where it is stopped.
    """
    unreached = Mock(side_effect=AssertionError("load reached the database"))
    monkeypatch.setattr(psycopg.Connection, "connect", unreached)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", unreached)
    monkeypatch.setattr(psycopg, "connect", unreached)


@pytest.mark.usefixtures("database_unreached")
def test_load_rejects_manifest_mismatch(tmp_path: Path) -> None:
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    with (directory / "embeddings.npy").open("ab") as embeddings:
        embeddings.write(b"\0")
    with pytest.raises(ValueError, match="embeddings.npy does not match"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.parametrize(
    "unlisted", ["part-1005.xml", "part-1005.html", "chunks.jsonl", "embeddings.npy"]
)
@pytest.mark.usefixtures("database_unreached")
def test_load_rejects_a_file_the_manifest_does_not_list(
    tmp_path: Path, unlisted: str
) -> None:
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    del manifest["files"][unlisted]
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=f"{unlisted} has no sha256"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.parametrize(
    "missing", ["part-1005.xml", "part-1005.html", "chunks.jsonl", "embeddings.npy"]
)
@pytest.mark.usefixtures("database_unreached")
def test_load_rejects_a_listed_file_missing_on_disk(
    tmp_path: Path, missing: str
) -> None:
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    (directory / missing).unlink()
    with pytest.raises(FileNotFoundError, match=missing):
        load(UNREACHED, directory, UNUSED)


def test_load_closes_the_loader_engine_when_the_insert_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = Mock(close=AsyncMock())
    connection = MagicMock()
    connection.execute.return_value.fetchone.return_value = (True,)
    monkeypatch.setattr(
        corpus,
        "connect",
        MagicMock(return_value=MagicMock(__enter__=Mock(return_value=connection))),
    )
    monkeypatch.setattr(corpus, "engine", Mock(return_value=loader))
    monkeypatch.setattr(
        corpus,
        "open_store",
        Mock(return_value=Mock(add_embeddings=Mock(side_effect=RuntimeError("lost")))),
    )
    with pytest.raises(RuntimeError, match="lost"):
        load(Mock(), SNAPSHOT_DIR, FoundrySettings(endpoint="https://unused", key="k"))
    loader.close.assert_awaited_once()


def test_loaded_table_holds_every_chunk_with_its_metadata(store: PGVectorStore) -> None:
    manifest, chunks, _ = read_corpus(SNAPSHOT_DIR)
    rows = store.get(where={"paragraph_id": "1005.11(c)-3"})
    assert len(store.get()["ids"]) == len(chunks)
    assert rows["documents"] == [
        chunk["content"] for chunk in chunks if chunk["paragraph_id"] == "1005.11(c)-3"
    ]
    (metadata,) = rows["metadatas"]
    assert metadata["source"] == "commentary"
    assert metadata["legal_status"] == "official_interpretation"
    assert metadata["section"] == "1005.11"
    assert metadata["snapshot"].isoformat() == manifest["snapshot"]
    assert metadata["access_label"] == "public"


def test_each_loaded_chunk_carries_its_paragraphs_own_text(
    store: PGVectorStore,
) -> None:
    paragraphs = parse_part(
        (SNAPSHOT_DIR / "part-1005.xml").read_bytes(),
        (SNAPSHOT_DIR / "part-1005.html").read_bytes(),
    )
    text = {paragraph.paragraph_id: paragraph.text for paragraph in paragraphs}
    own_texts = {
        metadata["paragraph_id"]: metadata["own_text"]
        for metadata in store.get()["metadatas"]
    }
    assert len(own_texts) == len(read_corpus(SNAPSHOT_DIR)[1])
    assert own_texts == {paragraph_id: text[paragraph_id] for paragraph_id in own_texts}


def test_each_procedure_record_carries_its_paragraphs_own_text() -> None:
    _, chunks, _ = read_corpus(DEFAULT_SNAPSHOT_DIR)
    cited = {c["paragraph_id"] for c in chunks if c["source"] != "procedure"}
    text = {
        paragraph.paragraph_id: paragraph.text
        for procedure in read_procedures(DEFAULT_SNAPSHOT_DIR / "procedures", cited)
        for paragraph in procedure.paragraphs(PART)
    }
    own_texts = {
        c["paragraph_id"]: c["own_text"] for c in chunks if c["source"] == "procedure"
    }
    assert own_texts == text


def tier_rows(database: DatabaseSettings, tier: str) -> list[tuple[str, str]]:
    with connect(database, options=f"-c role={tier}") as connection:
        return connection.execute(
            "SELECT paragraph_id, corpus_snapshot FROM corpus.chunks ORDER BY 1"
        ).fetchall()


def edited_copy(tmp_path: Path, edit: Callable[[dict[str, Any]], None]) -> Path:
    """The step-2 files under an edited manifest: a load of them is a new snapshot."""
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    edit(manifest)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


@pytest.fixture
def reloaded(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
) -> Iterator[None]:
    """The step-2 snapshot loaded and active before and after the test."""
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)
    yield
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)


@pytest.mark.usefixtures("reloaded")
def test_revision_0009_empties_the_chunks_and_leaves_no_snapshot_active(
    superuser: DatabaseSettings,
) -> None:
    """Run on the loaded corpus without own_text and the paragraph key, rolled back."""
    scripts = ScriptDirectory.from_config(
        Config(toml_file=REPOSITORY / "pyproject.toml")
    )
    revision = scripts.get_revision("0009").module
    owner = create_engine(
        "postgresql+psycopg://", creator=partial(connect, superuser), poolclass=NullPool
    )
    counts = (
        "SELECT (SELECT count(*) FROM corpus.chunks),"
        " (SELECT count(*) FROM corpus.corpus_snapshots WHERE active)"
    )
    with owner.connect() as connection:
        transaction = connection.begin()
        try:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
            connection.exec_driver_sql("ALTER TABLE corpus.chunks DROP COLUMN own_text")
            connection.exec_driver_sql(
                "ALTER TABLE corpus.chunks DROP CONSTRAINT chunks_snapshot_paragraph"
            )
            (chunks, active) = connection.exec_driver_sql(counts).one()
            assert chunks > 0 and active == 1
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade(
                    make_engine=partial(engine, superuser, pool_size=1, max_overflow=0),
                    connect=partial(connect, superuser),
                )
            assert tuple(connection.exec_driver_sql(counts).one()) == (0, 0)
            column = connection.exec_driver_sql(
                "SELECT attnotnull FROM pg_attribute"
                " WHERE attrelid = 'corpus.chunks'::regclass AND attname = 'own_text'"
            ).one()
            assert tuple(column) == (True,)
        finally:
            transaction.rollback()


@pytest.mark.usefixtures("reloaded")
def test_a_load_that_fails_leaves_the_active_corpus_unchanged_for_every_tier(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {tier: tier_rows(database, tier) for tier in TIERS}
    insert = PGVectorStore.add_embeddings

    def insert_ten_then_fail(
        self: PGVectorStore, texts: list[str], embeddings: list[list[float]], **kw: Any
    ) -> list[str]:
        insert(
            self,
            texts=texts[:10],
            embeddings=embeddings[:10],
            metadatas=kw["metadatas"][:10],
            ids=kw["ids"][:10],
        )
        raise RuntimeError("lost")

    directory = edited_copy(tmp_path, lambda m: m.update(label="interrupted"))
    with monkeypatch.context() as patched:
        patched.setattr(PGVectorStore, "add_embeddings", insert_ten_then_fail)
        with loader_grant(), pytest.raises(RuntimeError, match="lost"):
            load(database, directory, settings)
    assert {tier: tier_rows(database, tier) for tier in TIERS} == before


@pytest.mark.usefixtures("reloaded")
def test_activation_is_refused_when_the_loaded_rows_differ_from_the_manifest(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {tier: tier_rows(database, tier) for tier in TIERS}
    insert = PGVectorStore.add_embeddings

    def insert_all_but_one(
        self: PGVectorStore, texts: list[str], embeddings: list[list[float]], **kw: Any
    ) -> list[str]:
        return insert(
            self,
            texts=texts[1:],
            embeddings=embeddings[1:],
            metadatas=kw["metadatas"][1:],
            ids=kw["ids"][1:],
        )

    directory = edited_copy(tmp_path, lambda m: m.update(label="withheld"))
    with monkeypatch.context() as patched:
        patched.setattr(PGVectorStore, "add_embeddings", insert_all_but_one)
        with (
            loader_grant(),
            pytest.raises(ValueError, match="differ from the manifest"),
        ):
            load(database, directory, settings)
    assert {tier: tier_rows(database, tier) for tier in TIERS} == before


@pytest.mark.usefixtures("reloaded")
def test_a_new_snapshot_replaces_the_old_one_and_a_repeat_changes_nothing(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    superuser: DatabaseSettings,
    settings: FoundrySettings,
    tmp_path: Path,
) -> None:
    directory = edited_copy(tmp_path, lambda m: m.update(label="replacement"))
    for _ in range(2):
        with loader_grant():
            load(database, directory, settings)
        with connect(superuser) as connection:
            per_snapshot = connection.execute(
                "SELECT corpus_snapshot, count(*) FROM corpus.chunks GROUP BY 1"
            ).fetchall()
            active = connection.execute(
                "SELECT snapshot_id FROM corpus.corpus_snapshots WHERE active"
            ).fetchall()
        assert per_snapshot == [(sha256(directory / "manifest.json"), 1742)]
        assert active == [(sha256(directory / "manifest.json"),)]


@pytest.mark.parametrize(
    ("field", "value"), [("model", "text-embedding-3-small"), ("dimensions", 3072)]
)
@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_snapshot_embedded_for_another_query_path(
    tmp_path: Path, field: str, value: object
) -> None:
    directory = edited_copy(tmp_path, lambda m: m["embedding"].update({field: value}))
    with pytest.raises(ValueError, match="queries use text-embedding-3-large at 1536"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.parametrize(
    "vectors",
    [
        np.zeros((1741, 1536), dtype=np.float32),
        np.zeros((1742, 1536), dtype=np.float64),
        np.zeros((1742, 3072), dtype=np.float32),
    ],
    ids=["one row short", "float64", "wider"],
)
@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_vector_file_that_does_not_fit_the_chunks(
    tmp_path: Path, vectors: npt.NDArray[np.generic]
) -> None:
    directory = edited_copy(tmp_path, lambda manifest: None)
    np.save(directory / "embeddings.npy", vectors)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"]["embeddings.npy"] = sha256(directory / "embeddings.npy")
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="expected float32 \\(1742, 1536\\)"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_chunk_counts_other_than_the_manifests(tmp_path: Path) -> None:
    directory = edited_copy(
        tmp_path, lambda manifest: manifest["chunks"].update({"commentary": 1000})
    )
    with pytest.raises(
        ValueError, match="lists \\{'regulation': 741, 'commentary': 1000"
    ):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.parametrize(
    "altered",
    [
        lambda content: content.replace("10 business", "9 business"),
        lambda content: content[:-1],
    ],
    ids=["sorts above", "sorts below"],
)
@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_chunk_its_sources_do_not_rebuild(
    tmp_path: Path, altered: Callable[[str], str]
) -> None:
    def edit(chunks: list[dict[str, Any]]) -> None:
        regulation = next(c for c in chunks if c["paragraph_id"] == "1005.11(c)(1)")
        regulation["content"] = altered(regulation["content"])

    directory = edited_default_copy(tmp_path, edit_chunks=edit)
    with pytest.raises(ValueError, match=re.escape("1005.11(c)(1) is not the chunk")):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_chunk_of_a_paragraph_its_sources_do_not_hold(
    tmp_path: Path,
) -> None:
    def add(chunks: list[dict[str, Any]]) -> None:
        regulation = next(c for c in chunks if c["paragraph_id"] == "1005.11(c)(1)")
        chunks.append(regulation | {"paragraph_id": "1005.11(c)(9)"})

    directory = edited_default_copy(tmp_path, edit_chunks=add)
    with pytest.raises(ValueError, match=re.escape("1005.11(c)(9) is not the chunk")):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_chunk_of_a_paragraph_its_sources_do_not_hold_with_no_content(
    tmp_path: Path,
) -> None:
    def add(chunks: list[dict[str, Any]]) -> None:
        regulation = next(c for c in chunks if c["paragraph_id"] == "1005.11(c)(1)")
        chunks.append(regulation | {"paragraph_id": "1005.11(c)(9)", "content": None})

    directory = edited_default_copy(tmp_path, edit_chunks=add)
    with pytest.raises(ValueError, match=re.escape("1005.11(c)(9) is not the chunk")):
        load(UNREACHED, directory, UNUSED)


def test_the_embedding_version_is_the_deployed_and_the_recorded_one() -> None:
    manifests = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (REPOSITORY / "corpus/ecfr").rglob("manifest.json")
    ]
    deployments = (REPOSITORY / "infra/foundry/main.tf").read_text(encoding="utf-8")
    (deployed,) = re.findall(
        rf'"{EMBEDDING_DEPLOYMENT}"\s*=\s*{{[^}}]*version\s*=\s*"([^"]+)"', deployments
    )
    cassette = (
        REPOSITORY
        / "tests/cassettes/test_retrieve"
        / "test_embed_returns_one_1536_dimension_vector_per_text.yaml"
    ).read_text(encoding="utf-8")
    served = re.findall(r"x-ms-served-model:\n\s+- (\S+)", cassette)
    assert manifests
    assert {m["embedding"]["deployment_version"] for m in manifests} == {deployed}
    assert EMBEDDING_DEPLOYMENT_VERSION == deployed
    assert served and set(served) == {f"{EMBEDDING_DEPLOYMENT}-{deployed}"}


def edited_default_copy(
    tmp_path: Path,
    edit_manifest: Callable[[dict[str, Any]], None] = lambda manifest: None,
    edit_chunks: Callable[[list[dict[str, Any]]], None] = lambda chunks: None,
) -> Path:
    """The default snapshot with its manifest or chunk records edited, the chunk
    file's sha256 and per-source counts recorded again."""
    directory = tmp_path / "default"
    shutil.copytree(DEFAULT_SNAPSHOT_DIR, directory)
    chunks = [
        json.loads(line)
        for line in (directory / "chunks.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    edit_chunks(chunks)
    (directory / "chunks.jsonl").write_text(chunks_jsonl(chunks), encoding="utf-8")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"]["chunks.jsonl"] = sha256(directory / "chunks.jsonl")
    manifest["chunks"] = dict(Counter(chunk["source"] for chunk in chunks))
    edit_manifest(manifest)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


def first_row(
    edit: Callable[[dict[str, Any]], None],
) -> Callable[[dict[str, Any]], None]:
    return lambda manifest: edit(manifest["procedures"][0])


@pytest.mark.parametrize(
    "edit",
    [
        lambda row: row.update(reviewed_on=""),
        lambda row: row.update(reviewed_on=None),
        lambda row: row.update(reviewed_on="not a date"),
        lambda row: row.update(reviewed_on="2026-13-45"),
        lambda row: row.update(reviewed_on="None"),
        lambda row: row.pop("reviewed_on"),
        lambda row: row.update(reviewed_on="20261127"),
        lambda row: row.update(reviewed_on="2026-W48-5"),
        lambda row: row.update(reviewed_on="epoch"),
        lambda row: row.update(reviewed_on="infinity"),
    ],
    ids=[
        "empty",
        "null",
        "text",
        "no such day",
        "None",
        "absent",
        "basic ISO",
        "week date",
        "epoch",
        "infinity",
    ],
)
@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_procedure_row_without_a_review_date(
    tmp_path: Path, edit: Callable[[dict[str, Any]], None]
) -> None:
    directory = edited_default_copy(tmp_path, edit_manifest=first_row(edit))
    with pytest.raises(ValueError, match="does not match manifest.json"):
        load(UNREACHED, directory, UNUSED)


def on_restricted_chunk(
    edit: Callable[[dict[str, Any]], None],
) -> Callable[[list[dict[str, Any]]], None]:
    def apply(chunks: list[dict[str, Any]]) -> None:
        edit(
            next(chunk for chunk in chunks if chunk.get("access_label") == "restricted")
        )

    return apply


@pytest.mark.parametrize(
    "edit",
    [
        lambda chunk: chunk.pop("access_label"),
        lambda chunk: chunk.update(access_label="public"),
        lambda chunk: chunk.update(procedure_version="2"),
        lambda chunk: chunk.pop("procedure_id"),
    ],
    ids=["label absent", "label changed", "version changed", "procedure absent"],
)
@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_procedure_chunk_that_differs_from_its_row(
    tmp_path: Path, edit: Callable[[dict[str, Any]], None]
) -> None:
    directory = edited_default_copy(tmp_path, edit_chunks=on_restricted_chunk(edit))
    with pytest.raises(ValueError, match="does not match its procedure file"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.parametrize(
    "edit",
    [
        lambda manifest: manifest.pop("procedures"),
        lambda manifest: manifest.update(procedures=[]),
    ],
    ids=["no list", "empty list"],
)
@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_procedure_chunks_the_manifest_does_not_list(
    tmp_path: Path, edit: Callable[[dict[str, Any]], None]
) -> None:
    directory = edited_default_copy(tmp_path, edit_manifest=edit)
    with pytest.raises(ValueError, match="manifest.json does not list"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_listed_procedure_without_chunks(tmp_path: Path) -> None:
    def drop_fraud_escalation(chunks: list[dict[str, Any]]) -> None:
        chunks[:] = [c for c in chunks if c.get("procedure_id") != "fraud-escalation"]

    directory = edited_default_copy(tmp_path, edit_chunks=drop_fraud_escalation)
    _, chunks, vectors = read_corpus(DEFAULT_SNAPSHOT_DIR)
    kept = [
        i for i, c in enumerate(chunks) if c.get("procedure_id") != "fraud-escalation"
    ]
    np.save(directory / "embeddings.npy", vectors[kept])
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"]["embeddings.npy"] = sha256(directory / "embeddings.npy")
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="does not hold exactly the paragraphs"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_a_snapshot_loads_its_own_procedure_files_from_any_tree(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "elsewhere" / "n2"
    shutil.copytree(DEFAULT_SNAPSHOT_DIR, directory)
    read_corpus(directory.resolve())
    with (directory / "procedures/fraud-escalation.toml").open("a") as procedure:
        procedure.write("\n")
    with pytest.raises(ValueError, match="fraud-escalation.toml does not match"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("reloaded")
def test_a_load_is_refused_while_another_holds_the_load_lock(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    superuser: DatabaseSettings,
    settings: FoundrySettings,
    tmp_path: Path,
) -> None:
    before = {tier: tier_rows(database, tier) for tier in TIERS}
    directory = edited_copy(tmp_path, lambda m: m.update(label="second load"))
    snapshot_id = sha256(directory / "manifest.json")
    with loader_grant(), connect(database, options=f"-c role={LOADER}") as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (LOAD_LOCK,))
        with pytest.raises(RuntimeError, match="another corpus load is running"):
            load(database, directory, settings)
    assert {tier: tier_rows(database, tier) for tier in TIERS} == before
    with connect(superuser) as connection:
        recorded = connection.execute(
            "SELECT count(*) FROM corpus.corpus_snapshots WHERE snapshot_id = %s",
            (snapshot_id,),
        ).fetchone()
    assert recorded == (0,)
    with loader_grant():
        load(database, directory, settings)
    assert {tier_rows(database, tier)[0][1] for tier in TIERS} == {snapshot_id}


@pytest.fixture
def default_loaded(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
) -> Iterator[dict[str, Any]]:
    """The default snapshot loaded and active; the step-2 snapshot again after."""
    with loader_grant():
        load(database, DEFAULT_SNAPSHOT_DIR, settings)
    yield verified_manifest(DEFAULT_SNAPSHOT_DIR)
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)


def rows_by_source_and_label(
    database: DatabaseSettings, tier: str
) -> dict[tuple[str, str], int]:
    with connect(database, options=f"-c role={tier}") as connection:
        counted = connection.execute(
            "SELECT source, access_label, count(*) FROM corpus.chunks GROUP BY 1, 2"
        ).fetchall()
    return {(source, label): count for source, label, count in counted}


def test_the_default_load_shows_each_tier_its_procedures_by_label(
    default_loaded: dict[str, Any], database: DatabaseSettings
) -> None:
    public = {
        ("regulation", "public"): 741,
        ("commentary", "public"): 1001,
        ("appendix", "public"): 84,
        ("procedure", "public"): 27,
    }
    assert rows_by_source_and_label(database, "tier_public") == public
    assert rows_by_source_and_label(database, "tier_full") == public | {
        ("procedure", "restricted"): 9
    }


def recorded_versions(
    superuser: DatabaseSettings, procedure_ids: list[str]
) -> list[tuple[str, ...]]:
    with connect(superuser) as connection:
        return [
            tuple(str(value) for value in row)
            for row in connection.execute(
                "SELECT procedure_id, version, access_label, reviewed_by,"
                " reviewed_on, sha256 FROM corpus.procedure_versions"
                " WHERE procedure_id = ANY(%s) ORDER BY 1",
                (procedure_ids,),
            ).fetchall()
        ]


def test_the_default_load_records_each_procedure_version_once(
    default_loaded: dict[str, Any],
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    superuser: DatabaseSettings,
    settings: FoundrySettings,
) -> None:
    listed = sorted(default_loaded["procedures"], key=lambda row: row["procedure_id"])
    expected = [
        tuple(row[key] for key in ("procedure_id", "version", "access_label"))
        + (row["reviewed_by"], row["reviewed_on"], row["sha256"])
        for row in listed
    ]
    ids = [row["procedure_id"] for row in listed]
    assert len(expected) == 10
    assert recorded_versions(superuser, ids) == expected
    with loader_grant():
        load(database, DEFAULT_SNAPSHOT_DIR, settings)
    assert recorded_versions(superuser, ids) == expected


def test_a_procedure_version_loaded_before_with_other_content_is_refused(
    default_loaded: dict[str, Any],
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
    tmp_path: Path,
) -> None:
    before = {tier: tier_rows(database, tier) for tier in TIERS}

    def edit_fraud_escalation(manifest: dict[str, Any]) -> None:
        procedure = directory / "procedures/fraud-escalation.toml"
        procedure.write_text(procedure.read_text(encoding="utf-8") + "\n")
        row = next(r for r in manifest["procedures"] if r["file"] == procedure.name)
        row["sha256"] = sha256(procedure)

    directory = tmp_path / "default"
    edited_default_copy(tmp_path, edit_manifest=edit_fraud_escalation)
    with (
        loader_grant(),
        pytest.raises(ValueError, match="fraud-escalation version 1 was loaded"),
    ):
        load(database, directory, settings)
    assert {tier: tier_rows(database, tier) for tier in TIERS} == before


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_manifest_that_lists_a_procedure_twice(tmp_path: Path) -> None:
    def list_fraud_escalation_twice(manifest: dict[str, Any]) -> None:
        row = next(
            r for r in manifest["procedures"] if r["file"] == "fraud-escalation.toml"
        )
        manifest["procedures"].insert(
            0, row | {"version": "0", "access_label": "public"}
        )

    directory = edited_default_copy(tmp_path, edit_manifest=list_fraud_escalation_twice)
    with pytest.raises(ValueError, match="lists a procedure more than once"):
        load(UNREACHED, directory, UNUSED)


def test_a_load_holds_the_load_lock_while_it_inserts_and_deletes(
    reloaded: None,
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken = []

    def try_the_lock_then(
        call: Callable[..., Any],
    ) -> Callable[..., Any]:
        def tried(self: PGVectorStore, *args: Any, **kw: Any) -> Any:
            with connect(database, options=f"-c role={LOADER}") as second:
                (locked,) = second.execute(
                    "SELECT pg_try_advisory_lock(%s)", (LOAD_LOCK,)
                ).fetchone() or (None,)
            taken.append(locked)
            return call(self, *args, **kw)

        return tried

    directory = edited_copy(tmp_path, lambda m: m.update(label="held"))
    with monkeypatch.context() as patched, loader_grant():
        for name in ("add_embeddings", "delete"):
            patched.setattr(
                PGVectorStore, name, try_the_lock_then(getattr(PGVectorStore, name))
            )
        load(database, directory, settings)
    assert taken == [False, False]


def test_a_load_whose_lock_session_ends_is_not_activated(
    reloaded: None,
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    superuser: DatabaseSettings,
    settings: FoundrySettings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {tier: tier_rows(database, tier) for tier in TIERS}
    insert = PGVectorStore.add_embeddings

    def insert_then_end_the_lock_session(
        self: PGVectorStore, *args: Any, **kw: Any
    ) -> list[str]:
        ids = insert(self, *args, **kw)
        with connect(superuser) as connection:
            connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_locks"
                " WHERE locktype = 'advisory' AND objid = %s",
                (LOAD_LOCK,),
            )
        return ids

    directory = edited_copy(tmp_path, lambda m: m.update(label="lock lost"))
    with monkeypatch.context() as patched, loader_grant():
        patched.setattr(
            PGVectorStore, "add_embeddings", insert_then_end_the_lock_session
        )
        with pytest.raises(psycopg.OperationalError):
            load(database, directory, settings)
    assert {tier: tier_rows(database, tier) for tier in TIERS} == before


def edit_procedure_file(
    tmp_path: Path, name: str, edit: Callable[[str], str], record_row: bool
) -> Callable[[dict[str, Any]], None]:
    """Edits a procedure file of the default copy; with record_row, its manifest
    row is made the edited file's own again."""

    def apply(manifest: dict[str, Any]) -> None:
        _, chunks, _ = read_corpus(DEFAULT_SNAPSHOT_DIR)
        paragraph_ids = {
            c["paragraph_id"] for c in chunks if c["source"] != "procedure"
        }
        path = tmp_path / "default" / "procedures" / name
        path.write_text(edit(path.read_text(encoding="utf-8")), encoding="utf-8")
        if record_row:
            (procedure,) = [
                p
                for p in read_procedures(path.parent, paragraph_ids)
                if p.path.name == name
            ]
            index = next(
                i for i, row in enumerate(manifest["procedures"]) if row["file"] == name
            )
            manifest["procedures"][index] = procedure.version_row()

    return apply


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_procedure_file_without_a_review(tmp_path: Path) -> None:
    unreviewed = edit_procedure_file(
        tmp_path,
        "fraud-escalation.toml",
        lambda text: "".join(
            line
            for line in text.splitlines(keepends=True)
            if not line.startswith("reviewed_on")
        ),
        record_row=True,
    )
    directory = edited_default_copy(tmp_path, edit_manifest=unreviewed)
    with pytest.raises(ValueError, match="not yet reviewed"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_procedure_file_changed_since_its_manifest(
    tmp_path: Path,
) -> None:
    changed = edit_procedure_file(
        tmp_path, "fraud-escalation.toml", lambda text: text + "\n", record_row=False
    )
    directory = edited_default_copy(tmp_path, edit_manifest=changed)
    with pytest.raises(ValueError, match="fraud-escalation.toml does not match"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_rows_and_chunks_relabelled_against_the_reviewed_file(
    tmp_path: Path,
) -> None:
    def relabel_rows(manifest: dict[str, Any]) -> None:
        for row in manifest["procedures"]:
            row["access_label"] = "public"

    def relabel_chunks(chunks: list[dict[str, Any]]) -> None:
        for chunk in chunks:
            if chunk.get("access_label") == "restricted":
                chunk["access_label"] = "public"

    directory = edited_default_copy(
        tmp_path, edit_manifest=relabel_rows, edit_chunks=relabel_chunks
    )
    with pytest.raises(ValueError, match="does not match manifest.json"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_procedure_paragraph_under_another_source(
    tmp_path: Path,
) -> None:
    def resource(chunk: dict[str, Any]) -> None:
        for key in ("access_label", "procedure_id", "procedure_version"):
            chunk.pop(key)
        chunk["source"] = "regulation"

    directory = edited_default_copy(tmp_path, edit_chunks=on_restricted_chunk(resource))
    with pytest.raises(ValueError, match="does not hold exactly the paragraphs"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.parametrize(
    ("edit", "refused"),
    [
        (lambda chunk: chunk.update(source="notes"), "no access-label rule for notes"),
        (lambda chunk: chunk.update(access_label="restricted"), "rule is public"),
    ],
    ids=["unknown source", "label other than its rule"],
)
@pytest.mark.parametrize("source", ["regulation", "commentary", "appendix"])
@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_record_outside_its_sources_label_rule(
    tmp_path: Path, edit: Callable[[dict[str, Any]], None], refused: str, source: str
) -> None:
    def on_first_of_the_source(chunks: list[dict[str, Any]]) -> None:
        edit(next(chunk for chunk in chunks if chunk["source"] == source))

    directory = edited_default_copy(tmp_path, edit_chunks=on_first_of_the_source)
    with pytest.raises(ValueError, match=refused):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_procedure_paragraph_whose_text_is_not_its_files(
    tmp_path: Path,
) -> None:
    def swap_text(chunks: list[dict[str, Any]]) -> None:
        public = next(c for c in chunks if c.get("access_label") == "public")
        restricted = next(c for c in chunks if c.get("access_label") == "restricted")
        public["content"] = restricted["content"]

    directory = edited_default_copy(tmp_path, edit_chunks=swap_text)
    with pytest.raises(ValueError, match="is not the chunk"):
        load(UNREACHED, directory, UNUSED)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("access_label", "public"),
        ("version", "2"),
        ("reviewed_by", "another reviewer"),
        ("reviewed_on", "2026-11-26"),
        ("sha256", "0" * 64),
        ("file", "another.toml"),
    ],
)
@pytest.mark.usefixtures("database_unreached")
def test_load_refuses_a_procedure_row_that_differs_from_its_file_in_one_field(
    tmp_path: Path, field: str, value: str
) -> None:
    def edit_restricted_row(manifest: dict[str, Any]) -> None:
        row = next(
            r for r in manifest["procedures"] if r["access_label"] == "restricted"
        )
        row[field] = value

    directory = edited_default_copy(tmp_path, edit_manifest=edit_restricted_row)
    with pytest.raises(ValueError, match="does not match manifest.json"):
        load(UNREACHED, directory, UNUSED)
