"""Row-level security on corpus.chunks, per tier role bound at connect."""

import asyncio
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from datetime import date

import psycopg
import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_postgres import PGEngine, PGVectorStore
from test_app_tables import privileges, relation

from dispute_casework.corpus import SNAPSHOT_DIR, activate, load
from dispute_casework.database import LOADER, TIERS, DatabaseSettings, connect
from dispute_casework.engines import engine
from dispute_casework.foundry import FoundrySettings
from dispute_casework.retrieval import open_store, retrieve

LABELS = {"tier_public": {"public"}, "tier_full": {"public", "restricted"}}
ROWS_PER_LABEL = 8
THREADS = 8
SEARCHES_PER_THREAD = 25
KEYWORD = "dispute"
EMBEDDING = DeterministicFakeEmbedding(size=1536)
ACTIVE = "fixture-active"
INACTIVE = "fixture-inactive"


@pytest.fixture(scope="module")
def rows(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
) -> Iterator[dict[str, set[str]]]:
    """Paragraph IDs per label of the active fixture snapshot.

    Fewer rows than a leg fetches, so a tier's fused search returns every row
    it may see. A second, inactive snapshot holds rows of both labels too. The
    corpus is loaded again afterwards for the tests that need it.
    """
    labelled = [
        (f"{label}-{number}", label)
        for label in ("public", "restricted")
        for number in range(ROWS_PER_LABEL)
    ]
    with loader_grant():
        for snapshot_id in (INACTIVE, ACTIVE):
            insert_snapshot(database, settings, snapshot_id, labelled)
        with connect(database, options=f"-c role={LOADER}") as loader:
            activate(loader, ACTIVE, {"chunks": {"procedure": len(labelled)}})
    yield {
        label: {
            paragraph_id for paragraph_id, row_label in labelled if row_label == label
        }
        for label in ("public", "restricted")
    }
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)


def insert_snapshot(
    database: DatabaseSettings,
    settings: FoundrySettings,
    snapshot_id: str,
    labelled: list[tuple[str, str]],
) -> None:
    """Rows of one fixture procedure per label, each with its version row."""
    texts = [
        f"{paragraph_id}: a {label} paragraph about a {KEYWORD}"
        for paragraph_id, label in labelled
    ]
    with connect(database, options=f"-c role={LOADER}") as loader:
        loader.execute(
            "INSERT INTO corpus.corpus_snapshots (snapshot_id, ecfr_date)"
            " VALUES (%s, '2026-01-01')",
            (snapshot_id,),
        )
        for label in {label for _, label in labelled}:
            loader.execute(
                "INSERT INTO corpus.procedure_versions (procedure_id, version,"
                " access_label, reviewed_by, reviewed_on, sha256) VALUES"
                " (%s, '1', %s, 'compliance reviewer', '2026-01-01', 'fixture')"
                " ON CONFLICT (procedure_id, version) DO NOTHING",
                (f"fixture-{label}", label),
            )
    loader_engine = engine(database, 1, 0, options=f"-c role={LOADER}")
    try:
        open_store(loader_engine, settings).add_embeddings(
            texts=texts,
            embeddings=EMBEDDING.embed_documents(texts),
            metadatas=[
                {
                    "paragraph_id": paragraph_id,
                    "part": "fixture",
                    "section": "fixture",
                    "source": "procedure",
                    "legal_status": "no_legal_force",
                    "snapshot": date(2026, 1, 1),
                    "access_label": label,
                    "corpus_snapshot": snapshot_id,
                    "procedure_id": f"fixture-{label}",
                    "procedure_version": "1",
                    "own_text": text,
                }
                for (paragraph_id, label), text in zip(labelled, texts, strict=True)
            ],
            ids=[
                str(uuid.uuid5(uuid.NAMESPACE_URL, f"{snapshot_id}:{text}"))
                for text in texts
            ],
        )
    finally:
        asyncio.run(loader_engine.close())


@pytest.mark.parametrize("tier", TIERS)
def test_rows_of_an_inactive_snapshot_are_invisible_to_every_tier(
    rows: dict[str, set[str]], database: DatabaseSettings, tier: str
) -> None:
    with connect(database, options=f"-c role={tier}") as connection:
        counted = connection.execute(
            "SELECT count(*) FROM corpus.chunks WHERE corpus_snapshot = %s",
            (INACTIVE,),
        ).fetchone()
    assert counted == (0,)


@pytest.mark.parametrize("tier", TIERS)
def test_each_tier_sees_exactly_its_labels(
    rows: dict[str, set[str]], database: DatabaseSettings, tier: str
) -> None:
    with connect(database, options=f"-c role={tier}") as connection:
        counted = connection.execute(
            "SELECT access_label, count(*) FROM corpus.chunks GROUP BY access_label"
        ).fetchall()
    assert dict(counted) == {label: len(rows[label]) for label in LABELS[tier]}


ROW_SECURITY = {
    "app.actions": (True, True),
    "app.allowed_users": (True, False),
    "app.approvals": (True, True),
    "app.audit_events": (True, True),
    "app.cases": (True, True),
    "app.system_flags": (False, False),
    "bank.accounts": (False, False),
    "bank.disputes": (False, False),
    "bank.ledger_entries": (True, True),
    "bank.statements": (False, False),
    "bank.transactions": (False, False),
    "corpus.access_labels": (False, False),
    "corpus.chunks": (True, True),
    "corpus.corpus_snapshots": (False, False),
    "corpus.procedure_versions": (False, False),
    "lg.checkpoint_blobs": (False, False),
    "lg.checkpoint_migrations": (False, False),
    "lg.checkpoint_writes": (False, False),
    "lg.checkpoints": (False, False),
}


def test_force_rls_on_protected_tables(database: DatabaseSettings) -> None:
    with connect(database) as connection:
        rows = connection.execute(
            "SELECT n.nspname || '.' || c.relname, c.relrowsecurity,"
            " c.relforcerowsecurity FROM pg_class c"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE c.relkind = 'r' AND n.nspname IN ('app', 'bank', 'corpus', 'lg')"
        ).fetchall()
    assert {table: (enabled, forced) for table, enabled, forced in rows} == (
        ROW_SECURITY
    )


def test_no_role_bypasses_rls(
    database: DatabaseSettings, runner: DatabaseSettings
) -> None:
    with connect(database) as connection:
        bypassing = connection.execute(
            "SELECT rolname FROM pg_roles"
            " WHERE rolbypassrls AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'"
        ).fetchall()
    assert bypassing == []
    for login in (database, runner):
        with connect(login) as connection:
            row = connection.execute(
                "SELECT rolbypassrls FROM pg_roles WHERE rolname = session_user"
            ).fetchone()
        assert row == (False,)


def test_corpus_owner_owns_the_chunks_table_and_the_loader_cannot_alter_it(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    with loader_grant(), connect(database, options=f"-c role={LOADER}") as loader:
        owner = loader.execute(
            "SELECT tableowner FROM pg_tables"
            " WHERE schemaname = 'corpus' AND tablename = 'chunks'"
        ).fetchone()
        assert owner == ("corpus_owner",)
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="owner"):
            loader.execute("ALTER TABLE corpus.chunks NO FORCE ROW LEVEL SECURITY")


def test_the_login_holds_no_corpus_privilege_without_a_role_while_granted_the_loader(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    with loader_grant():
        with connect(database) as connection:
            inherits = connection.execute(
                "SELECT pg_has_role(current_user, %s, 'USAGE')", (LOADER,)
            ).fetchone()
            assert inherits == (False,)
            with pytest.raises(
                psycopg.errors.InsufficientPrivilege, match="schema corpus"
            ):
                connection.execute("SELECT count(*) FROM corpus.chunks")
        # Rolled back at the end: the module's fixture rows stay.
        with connect(database, options=f"-c role={LOADER}") as loader:
            loader.execute("DELETE FROM corpus.chunks")
            loader.execute(
                "INSERT INTO corpus.corpus_snapshots (snapshot_id, ecfr_date)"
                " VALUES ('probe', '2026-01-01')"
            )
            loader.execute(
                "INSERT INTO corpus.chunks (chunk_id, content, embedding, content_tsv,"
                " paragraph_id, part, section, source, legal_status, snapshot,"
                " access_label, corpus_snapshot, own_text) VALUES (gen_random_uuid(),"
                " 'probe', %s, to_tsvector('pg_catalog.english', 'probe'), 'probe',"
                " 'fixture', 'fixture', 'regulation', 'binding', '2026-01-01',"
                " 'public', 'probe', 'probe')",
                (str([0.0] * 1536),),
            )
            rows = loader.execute("SELECT count(*) FROM corpus.chunks").fetchone()
            assert rows == (1,)
            loader.rollback()


def test_the_loader_deletes_through_its_policy_and_cannot_truncate(
    rows: dict[str, set[str]],
    database: DatabaseSettings,
    runner: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    held = {}
    with connect(runner) as connection:
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            (held[privilege],) = connection.execute(
                "SELECT has_table_privilege(%s, 'corpus.chunks', %s)",
                (LOADER, privilege),
            ).fetchone() or (None,)
    assert held == {
        "SELECT": True,
        "INSERT": True,
        "UPDATE": True,
        "DELETE": True,
        "TRUNCATE": False,
    }
    with loader_grant(), connect(database, options=f"-c role={LOADER}") as loader:
        (visible,) = loader.execute(
            "SELECT count(*) FROM corpus.chunks"
        ).fetchone() or (0,)
        deleted = loader.execute("DELETE FROM corpus.chunks").rowcount
        loader.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="chunks"):
            loader.execute("TRUNCATE corpus.chunks")
    assert visible > 0
    assert deleted == visible


def test_the_login_can_set_exactly_the_roles_dcw_service_holds(
    database: DatabaseSettings,
) -> None:
    with connect(database) as connection:
        memberships = connection.execute(
            "SELECT member::regrole::text, roleid::regrole::text,"
            " inherit_option, set_option FROM pg_auth_members"
            " WHERE member IN (session_user::regrole, 'dcw_service'::regrole)"
            " ORDER BY 1, 2"
        ).fetchall()
        login = connection.info.user
    assert memberships == [
        (login, "dcw_service", True, True),
        ("dcw_service", "app_rw", False, True),
        ("dcw_service", "bank_rw", False, True),
        ("dcw_service", "lg_app", False, True),
        ("dcw_service", "tier_full", False, True),
        ("dcw_service", "tier_public", False, True),
    ]


def test_the_login_without_a_role_cannot_read_the_corpus(
    database: DatabaseSettings,
) -> None:
    with (
        connect(database) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege, match="schema corpus"),
    ):
        connection.execute("SELECT count(*) FROM corpus.chunks")


def test_a_role_the_login_was_not_granted_fails_at_connect(
    database: DatabaseSettings,
) -> None:
    with pytest.raises(psycopg.OperationalError, match="permission denied to set role"):
        connect(database, options="-c role=corpus_owner")


def test_concurrent_searches_return_only_the_rows_of_their_tier(
    rows: dict[str, set[str]], engines: dict[str, PGEngine], settings: FoundrySettings
) -> None:
    stores = {tier: open_store(engines[tier], settings) for tier in TIERS}
    query = EMBEDDING.embed_query(KEYWORD)

    def paragraph_ids_seen(store: PGVectorStore) -> list[set[str]]:
        seen = []
        for _ in range(SEARCHES_PER_THREAD):
            candidates = retrieve(store, query, KEYWORD)
            seen.append(
                {candidate.metadata["paragraph_id"] for candidate in candidates}
            )
        return seen

    with ThreadPoolExecutor(max_workers=THREADS) as executor:
        searches = {
            tier: [
                executor.submit(paragraph_ids_seen, stores[tier])
                for _ in range(THREADS // len(TIERS))
            ]
            for tier in TIERS
        }
    for tier, futures in searches.items():
        visible = set[str]().union(*(rows[label] for label in LABELS[tier]))
        for future in futures:
            assert future.result() == [visible] * SEARCHES_PER_THREAD


def test_the_access_label_key_is_enforced_without_a_grant_on_the_labels(
    database: DatabaseSettings,
    runner: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    with connect(runner) as connection:
        granted = connection.execute(
            "SELECT has_table_privilege(%s, 'corpus.access_labels', 'SELECT')",
            (LOADER,),
        ).fetchone()
    assert granted == (False,)
    insert = (
        "INSERT INTO corpus.chunks (chunk_id, content, embedding, content_tsv,"
        " paragraph_id, part, section, source, legal_status, snapshot,"
        " access_label, corpus_snapshot, own_text) VALUES (gen_random_uuid(),"
        " 'probe', %s, to_tsvector('pg_catalog.english', 'probe'),"
        " gen_random_uuid()::text, 'fixture', 'fixture', 'regulation', 'binding',"
        " '2026-01-01', %s, 'label-probe', 'probe')"
    )
    with loader_grant(), connect(database, options=f"-c role={LOADER}") as loader:
        loader.execute(
            "INSERT INTO corpus.corpus_snapshots (snapshot_id, ecfr_date)"
            " VALUES ('label-probe', '2026-01-01')"
        )
        loader.execute(insert, (str([0.0] * 1536), "restricted"))
        with pytest.raises(psycopg.errors.ForeignKeyViolation, match="access_label"):
            loader.execute(insert, (str([0.0] * 1536), "secret"))
        loader.rollback()


PROBE_CHUNK = (
    "INSERT INTO corpus.chunks (chunk_id, content, embedding, content_tsv,"
    " paragraph_id, part, section, source, legal_status, snapshot, access_label,"
    " corpus_snapshot, procedure_id, procedure_version, own_text) VALUES"
    " (gen_random_uuid(), 'probe', %(embedding)s,"
    " to_tsvector('pg_catalog.english', 'probe'), gen_random_uuid()::text,"
    " 'fixture', 'fixture',"
    " 'procedure', 'no_legal_force', '2026-01-01', %(access_label)s, %(snapshot)s,"
    " %(procedure_id)s, %(procedure_version)s, %(own_text)s)"
)


@pytest.mark.parametrize(
    ("columns", "refused"),
    [
        (
            {"procedure_id": "fixture-restricted", "access_label": "public"},
            psycopg.errors.ForeignKeyViolation,
        ),
        (
            {"procedure_id": None, "access_label": "restricted"},
            psycopg.errors.CheckViolation,
        ),
    ],
    ids=["label other than its version row's", "no procedure named"],
)
def test_a_procedure_chunk_that_is_not_its_reviewed_version_is_refused(
    rows: dict[str, set[str]],
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    columns: dict[str, str | None],
    refused: type[Exception],
) -> None:
    values = {
        "embedding": str([0.0] * 1536),
        "snapshot": ACTIVE,
        "procedure_version": "1" if columns["procedure_id"] else None,
        "own_text": "probe",
    } | columns
    with loader_grant(), connect(database, options=f"-c role={LOADER}") as loader:
        loader.execute(
            PROBE_CHUNK,
            values
            | {
                "procedure_id": "fixture-restricted",
                "procedure_version": "1",
                "access_label": "restricted",
            },
        )
        with pytest.raises(refused):
            loader.execute(PROBE_CHUNK, values)
        loader.rollback()


CORPUS_TABLES = [
    "corpus.chunks",
    "corpus.corpus_snapshots",
    "corpus.procedure_versions",
    "corpus.access_labels",
]
CORPUS_PRIVILEGES = {
    "tier_public": [{"SELECT"}, {"SELECT"}, set(), set()],
    "tier_full": [{"SELECT"}, {"SELECT"}, set(), set()],
    "corpus_loader": [
        {"SELECT", "INSERT", "UPDATE", "DELETE"},
        {"SELECT", "INSERT", "UPDATE"},
        {"SELECT", "INSERT"},
        set(),
    ],
    "dcw_service": [set(), set(), set(), set()],
}


@pytest.mark.parametrize("role", CORPUS_PRIVILEGES)
def test_each_role_holds_exactly_its_corpus_privileges(
    database: DatabaseSettings, role: str
) -> None:
    with connect(database) as connection:
        held = [privileges(connection, role, table) for table in CORPUS_TABLES]
        readable = {
            column
            for (column,) in connection.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = %s::oid"
                " AND attnum > 0 AND NOT attisdropped"
                " AND has_column_privilege(%s, attrelid, attnum, 'SELECT')",
                (relation(connection, "corpus.corpus_snapshots"), role),
            ).fetchall()
        }
    assert held == CORPUS_PRIVILEGES[role]
    expected_columns = {
        "tier_public": {"snapshot_id", "active"},
        "tier_full": {"snapshot_id", "active"},
        "corpus_loader": {"snapshot_id", "ecfr_date", "loaded_at", "active"},
        "dcw_service": set(),
    }
    assert readable == expected_columns[role]


def test_a_second_active_snapshot_is_refused(
    rows: dict[str, set[str]],
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    with loader_grant(), connect(database, options=f"-c role={LOADER}") as loader:
        with pytest.raises(psycopg.errors.UniqueViolation, match="one_active_snapshot"):
            loader.execute(
                "UPDATE corpus.corpus_snapshots SET active = true"
                " WHERE snapshot_id = %s",
                (INACTIVE,),
            )
        loader.rollback()


def test_a_chunk_naming_an_unknown_snapshot_is_refused(
    rows: dict[str, set[str]],
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    values = {
        "embedding": str([0.0] * 1536),
        "procedure_id": "fixture-public",
        "procedure_version": "1",
        "access_label": "public",
        "own_text": "probe",
    }
    with loader_grant(), connect(database, options=f"-c role={LOADER}") as loader:
        loader.execute(PROBE_CHUNK, values | {"snapshot": ACTIVE})
        with pytest.raises(
            psycopg.errors.ForeignKeyViolation, match="chunks_corpus_snapshot_fkey"
        ):
            loader.execute(PROBE_CHUNK, values | {"snapshot": "no-such-snapshot"})
        loader.rollback()


def test_a_chunk_without_its_own_text_is_refused(
    rows: dict[str, set[str]],
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    values = {
        "embedding": str([0.0] * 1536),
        "procedure_id": "fixture-public",
        "procedure_version": "1",
        "access_label": "public",
        "snapshot": ACTIVE,
    }
    with loader_grant(), connect(database, options=f"-c role={LOADER}") as loader:
        loader.execute(PROBE_CHUNK, values | {"own_text": "probe"})
        with pytest.raises(psycopg.errors.NotNullViolation, match="own_text"):
            loader.execute(PROBE_CHUNK, values | {"own_text": None})
        loader.rollback()


def test_a_second_chunk_of_one_paragraph_in_a_snapshot_is_refused(
    rows: dict[str, set[str]],
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    columns = (
        "content, embedding, content_tsv, paragraph_id, part, section, source,"
        " legal_status, snapshot, access_label, corpus_snapshot, procedure_id,"
        " procedure_version, own_text"
    )
    with (
        loader_grant(),
        connect(database, options=f"-c role={LOADER}") as loader,
        pytest.raises(
            psycopg.errors.UniqueViolation, match="chunks_snapshot_paragraph"
        ),
    ):
        loader.execute(
            f"INSERT INTO corpus.chunks (chunk_id, {columns})"
            f" SELECT gen_random_uuid(), {columns} FROM corpus.chunks LIMIT 1"
        )


def test_a_second_chunk_of_one_paragraph_in_a_snapshot_is_refused_under_another_label(
    rows: dict[str, set[str]],
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
) -> None:
    columns = (
        "content, embedding, content_tsv, paragraph_id, part, section, source,"
        " legal_status, snapshot, corpus_snapshot, procedure_version, own_text"
    )
    with (
        loader_grant(),
        connect(database, options=f"-c role={LOADER}") as loader,
        pytest.raises(
            psycopg.errors.UniqueViolation, match="chunks_snapshot_paragraph"
        ),
    ):
        loader.execute(
            "INSERT INTO corpus.chunks"
            f" (chunk_id, access_label, procedure_id, {columns})"
            " SELECT gen_random_uuid(), 'restricted', 'fixture-restricted',"
            f" {columns} FROM corpus.chunks WHERE procedure_id = 'fixture-public'"
            " LIMIT 1"
        )
