import os
import sys

# DeepEval reads these when it is imported, so they are set before any import
# that reaches it: no telemetry, no .env or key file read, nothing written.
DEEPEVAL_IMPORTED_BEFORE_SWITCHES = "deepeval" in sys.modules
os.environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "1"
os.environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
os.environ["DEEPEVAL_FILE_SYSTEM"] = "READ_ONLY"
os.environ["DEEPEVAL_DISABLE_LEGACY_KEYFILE"] = "1"
os.environ.pop("CONFIDENT_API_KEY", None)

import asyncio
import hashlib
import json
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from langchain_postgres import Column, PGEngine, PGVectorStore
from langchain_postgres.v2.hybrid_search_config import HybridSearchConfig
from langchain_postgres.v2.indexes import DistanceStrategy

from dispute_casework.corpus import SNAPSHOT_DIR, load, read_corpus
from dispute_casework.database import CONNECTION_LIMIT, LOADER, DatabaseSettings
from dispute_casework.engines import engine, tier_engines
from dispute_casework.foundry import FoundrySettings, embeddings
from dispute_casework.identity import IdentitySettings, issuer
from dispute_casework.retrieval import ID_COLUMN, TABLE, hybrid_config, open_store

DATABASE = "dcw"
SUPERUSER = "postgres"
RUNNER = "dcw_runner"
APPLICATION = "dcw_app"
MIGRATION_ROLES = [
    "corpus_loader",
    "tier_public",
    "tier_full",
    "lg_app",
    "app_rw",
    "bank_rw",
    "corpus_owner",
    "lg_owner",
    "bank_owner",
    "app_owner",
    "dcw_service",
]
RECORDED_ENDPOINT = "https://ai-dcw-eus2.cognitiveservices.azure.com"
STEP2_SCHEMA = "step2"
STEP2_METADATA_COLUMNS = [
    "paragraph_id",
    "part",
    "section",
    "source",
    "legal_status",
    "snapshot",
    "access_label",
]


def url(login: str) -> str:
    """The compose database; every local login's password is its name."""
    return f"postgresql://{login}:{login}@127.0.0.1:5432/{DATABASE}"


def body_as_hash(request: Any) -> Any:
    """Replaces a request body with the sha256 of its canonical JSON.

    Cassettes then hold no query or regulation text. vcrpy runs this on the
    live request too before it looks for a match, so the body matcher compares
    hashes on replay. It can run more than once on the same request, so a body
    that is already a hash is left as it is.
    """
    if request.body:
        body = json.loads(request.body)
        if body.keys() != {"sha256"}:
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(canonical.encode()).hexdigest()
            request.body = json.dumps({"sha256": digest})
    return request


def without_rate_limit_responses(response: dict[str, Any]) -> dict[str, Any] | None:
    """Keeps a 429 out of the cassette; the SDK's retry is recorded in its place."""
    return None if response["status"]["code"] == 429 else response


@pytest.fixture(scope="session")
def deepeval_imported_before_switches() -> bool:
    return DEEPEVAL_IMPORTED_BEFORE_SWITCHES


@pytest.fixture(scope="session")
def vcr_config() -> dict[str, Any]:
    return {
        "match_on": ["method", "uri", "body"],
        "filter_headers": [
            "authorization",
            "api-key",
            "user-agent",
            "x-stainless-arch",
            "x-stainless-os",
            "x-stainless-runtime",
            "x-stainless-runtime-version",
            "x-fern-platform",
            "x-fern-runtime",
        ],
        "before_record_request": body_as_hash,
        "before_record_response": without_rate_limit_responses,
        "decode_compressed_response": True,
    }


@pytest.fixture(scope="session")
def settings(record_mode: str) -> FoundrySettings:
    """Replay needs no credential; recording uses FOUNDRY_ENDPOINT and the CLI login.

    Session-scoped so that it reads the environment before the per-test
    fixture below removes the variables.
    """
    if record_mode == "none":
        return FoundrySettings(endpoint=RECORDED_ENDPOINT, key="replay")
    return FoundrySettings()


@pytest.fixture(autouse=True)
def no_foundry_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings built from keyword arguments still read the environment."""
    monkeypatch.delenv("FOUNDRY_ENDPOINT", raising=False)
    monkeypatch.delenv("FOUNDRY_KEY", raising=False)


@pytest.fixture
def closed_port() -> str:
    """An address nothing listens on."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    return f"127.0.0.1:{port}"


@pytest.fixture(scope="session")
def database() -> DatabaseSettings:
    """A fresh database migrated by the runner; the application login holds dcw_service.

    The runner carries the attributes of the Azure administrator, which cannot
    grant BYPASSRLS; the application login carries the CONNECTION LIMIT of the
    Azure test user.
    """
    with psycopg.connect(url(SUPERUSER), dbname="postgres", autocommit=True) as root:
        root.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
        # The runner last: the memberships it granted depend on it as grantor.
        for role in (*MIGRATION_ROLES, APPLICATION, RUNNER):
            root.execute(f"DROP ROLE IF EXISTS {role}")
        root.execute(
            f"CREATE ROLE {RUNNER} LOGIN PASSWORD '{RUNNER}'"
            " NOSUPERUSER CREATEROLE CREATEDB INHERIT"
        )
        root.execute(
            f"CREATE ROLE {APPLICATION} LOGIN PASSWORD '{APPLICATION}'"
            f" CONNECTION LIMIT {CONNECTION_LIMIT}"
        )
        root.execute(f"CREATE DATABASE {DATABASE} OWNER {RUNNER}")
    with psycopg.connect(url(SUPERUSER), autocommit=True) as root:
        root.execute("CREATE EXTENSION IF NOT EXISTS vector")
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env=os.environ | {"DATABASE_URL": url(RUNNER)},
        cwd=Path(__file__).parents[1],
        check=True,
    )
    with psycopg.connect(url(RUNNER), autocommit=True) as runner:
        runner.execute(f"GRANT dcw_service TO {APPLICATION}")
    return DatabaseSettings(url=url(APPLICATION))


@pytest.fixture(scope="session")
def runner(database: DatabaseSettings) -> DatabaseSettings:
    return DatabaseSettings(url=url(RUNNER))


@pytest.fixture(scope="session")
def superuser(database: DatabaseSettings) -> DatabaseSettings:
    """Row security does not bind a superuser, so fixtures seed rows through it."""
    return DatabaseSettings(url=url(SUPERUSER))


@pytest.fixture(scope="session")
def loader_grant(
    database: DatabaseSettings,
) -> Callable[[], AbstractContextManager[None]]:
    """A grant of corpus_loader to the application login, for one load only."""

    @contextmanager
    def granted() -> Iterator[None]:
        with psycopg.connect(url(RUNNER), autocommit=True) as runner:
            runner.execute(f"GRANT {LOADER} TO {APPLICATION} WITH INHERIT FALSE")
            try:
                yield
            finally:
                runner.execute(f"REVOKE {LOADER} FROM {APPLICATION}")

    return granted


@pytest.fixture(scope="session")
def engines(database: DatabaseSettings) -> dict[str, PGEngine]:
    return tier_engines(database)


@pytest.fixture(scope="session")
def store(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    engines: dict[str, PGEngine],
    settings: FoundrySettings,
) -> PGVectorStore:
    """The step-2 snapshot loaded by the application login, read through tier_full."""
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)
    return open_store(engines["tier_full"], settings)


def step2_store_for(store_engine: PGEngine, settings: FoundrySettings) -> PGVectorStore:
    """The store configuration of the step-2 run, on its table in STEP2_SCHEMA."""
    return PGVectorStore.create_sync(
        store_engine,
        embeddings(settings),
        TABLE,
        schema_name=STEP2_SCHEMA,
        id_column=ID_COLUMN,
        metadata_columns=STEP2_METADATA_COLUMNS,
        distance_strategy=DistanceStrategy.COSINE_DISTANCE,
        hybrid_search_config=hybrid_config(""),
    )


@pytest.fixture(scope="session")
def step2_store(
    database: DatabaseSettings,
    runner: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    engines: dict[str, PGEngine],
    settings: FoundrySettings,
) -> PGVectorStore:
    """The step-2 corpus on the table layout it was recorded on, read through tier_full.

    The vendor's searches order tied rows as Postgres returns them, which
    depends on how the rows lie in the table; a wider row moves them. The
    recorded exit run is replayed on revision 0002's columns, created and
    loaded as that run's were, so that its results file stays what it produced.
    """
    with psycopg.connect(url(RUNNER), autocommit=True) as connection:
        connection.execute(f"CREATE SCHEMA {STEP2_SCHEMA} AUTHORIZATION corpus_owner")
    runner_engine = engine(runner, pool_size=1, max_overflow=0)
    try:
        runner_engine.init_vectorstore_table(
            TABLE,
            1536,
            schema_name=STEP2_SCHEMA,
            id_column=ID_COLUMN,
            metadata_columns=[
                Column("paragraph_id", "TEXT", nullable=False),
                Column("part", "TEXT", nullable=False),
                Column("section", "TEXT", nullable=False),
                Column("source", "TEXT", nullable=False),
                Column("legal_status", "TEXT", nullable=False),
                Column("snapshot", "DATE", nullable=False),
                Column("access_label", "TEXT", nullable=False),
            ],
            store_metadata=False,
            overwrite_existing=False,
            hybrid_search_config=HybridSearchConfig(tsv_column="content_tsv"),
        )
    finally:
        asyncio.run(runner_engine.close())
    table = f"{STEP2_SCHEMA}.{TABLE}"
    with psycopg.connect(url(RUNNER), autocommit=True) as connection:
        for statement in (
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
            f"CREATE POLICY tier_full ON {table} FOR SELECT TO tier_full"
            " USING (access_label = ANY(ARRAY['public', 'restricted']))",
            f"CREATE POLICY corpus_loader ON {table} FOR ALL TO corpus_loader"
            " USING (true) WITH CHECK (true)",
            f"ALTER TABLE {table} OWNER TO corpus_owner",
            f"GRANT USAGE ON SCHEMA {STEP2_SCHEMA} TO tier_full, corpus_loader",
            f"GRANT SELECT, INSERT, UPDATE ON {table} TO corpus_loader",
            f"GRANT SELECT ON {table} TO tier_full",
        ):
            connection.execute(statement)
    manifest, chunks, vectors = read_corpus(SNAPSHOT_DIR)
    snapshot = manifest["snapshot"]
    with loader_grant():
        loader = engine(
            database, pool_size=1, max_overflow=0, options=f"-c role={LOADER}"
        )
        try:
            step2_store_for(loader, settings).add_embeddings(
                texts=[chunk["content"] for chunk in chunks],
                embeddings=vectors.tolist(),
                metadatas=[
                    {
                        name: chunk[name]
                        for name in STEP2_METADATA_COLUMNS
                        if name in chunk
                    }
                    | {
                        "snapshot": date.fromisoformat(snapshot),
                        "access_label": "public",
                    }
                    for chunk in chunks
                ],
                ids=[
                    str(
                        uuid.uuid5(
                            uuid.NAMESPACE_URL, f"{snapshot}:{chunk['paragraph_id']}"
                        )
                    )
                    for chunk in chunks
                ],
            )
        finally:
            asyncio.run(loader.close())
    return step2_store_for(engines["tier_full"], settings)


SIGNING_KID = "test-key"


@pytest.fixture(scope="session")
def signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def jwks_url(signing_key: rsa.RSAPrivateKey) -> Iterator[str]:
    """The signing key's public half, served as a JWKS the way Entra serves its keys."""
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    body = json.dumps({"keys": [jwk | {"kid": SIGNING_KID, "use": "sig"}]}).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/keys"
    server.shutdown()


@pytest.fixture(scope="session")
def identity() -> IdentitySettings:
    return IdentitySettings(
        identity_tenant_id=str(uuid.uuid4()),
        api_client_id=str(uuid.uuid4()),
        mcp_client_id=str(uuid.uuid4()),
    )


@pytest.fixture
def claims(identity: IdentitySettings) -> Callable[..., dict[str, Any]]:
    """Entra v2 access token claims for one audience; an override of None drops one."""

    def build(audience: str, **overrides: Any) -> dict[str, Any]:
        now = int(time.time())
        claims = {
            "iss": issuer(identity.identity_tenant_id),
            "aud": audience,
            "exp": now + 3600,
            "nbf": now - 60,
            "iat": now - 60,
            "ver": "2.0",
            "tid": identity.identity_tenant_id,
            "oid": str(uuid.uuid4()),
            "azp": str(uuid.uuid4()),
            "scp": "access_as_user",
            "roles": ["preparer"],
        } | overrides
        return {name: value for name, value in claims.items() if value is not None}

    return build


@pytest.fixture
def sign(signing_key: rsa.RSAPrivateKey) -> Callable[[dict[str, Any]], str]:
    def encode(claims: dict[str, Any]) -> str:
        return jwt.encode(
            claims, signing_key, algorithm="RS256", headers={"kid": SIGNING_KID}
        )

    return encode
