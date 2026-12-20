"""The MCP server on uvicorn at 127.0.0.1, asked over HTTP with tokens signed here."""

import asyncio
import contextlib
import json
import secrets
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.exceptions import McpError, ToolError
from langchain_postgres import PGVectorStore
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send
from test_policy import logged_output

from dispute_casework import bank_seed, mcp_server, mockbank
from dispute_casework import identity as identity_module
from dispute_casework.authz import Case, authorize
from dispute_casework.corpus import (
    DEFAULT_SNAPSHOT_DIR,
    MANIFEST,
    SNAPSHOT_DIR,
    load,
    read_corpus,
    sha256,
)
from dispute_casework.database import (
    ROLE_POOL_SIZES,
    DatabaseSettings,
    connect,
    role_pool,
)
from dispute_casework.deadlines import Deadlines, compute_deadlines
from dispute_casework.foundry import FoundrySettings
from dispute_casework.identity import IdentitySettings, Principal, issuer
from dispute_casework.mcp_server import (
    CASE_BY_ID,
    McpSettings,
    create_app,
    principal_transaction,
)

pytestmark = pytest.mark.block_network(allowed_hosts=["127.0.0.1"])

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "tests", "version": "1"},
    },
}


# The policy allows a preparer this tool on their own case. Most tests put a body of
# their own in its place, so the gate is asked a question the policy knows.
TOOL = "citation_lookup"
OPERATION = f"call:{TOOL}"

PREPARER = uuid.UUID(int=1)
OTHER = uuid.UUID(int=2)
STRANGER = uuid.UUID(int=3)
STATUSES = ("in_review", "awaiting_approval", "approved")
CASES = {
    (preparer, status): uuid.uuid4()
    for preparer in (PREPARER, OTHER)
    for status in STATUSES
}
CASE = str(CASES[PREPARER, "in_review"])
OTHERS_CASE = str(CASES[OTHER, "in_review"])
STRANGERS_CASE = str(uuid.uuid4())
OTHERS_APPROVED_CASE = str(CASES[OTHER, "approved"])
CREDIT_PARAGRAPH = "1005.11(c)(2)(i)(A)"
CREDIT_TEXT = (
    "(A) The institution requires but does not receive written confirmation within"
    " 10 business days of an oral notice of error; or"
)

BANK_KEY = secrets.token_urlsafe(32)
SEED: dict[str, Any] = json.loads(bank_seed.SEED_FILE.read_text(encoding="utf-8"))
DISPUTES = {dispute["scenario"]: dispute for dispute in SEED["disputes"]}
DISPUTE_CASES = {scenario: str(uuid.uuid4()) for scenario in DISPUTES}
OTHERS_DISPUTE_CASE = str(uuid.uuid4())
ATM = DISPUTES["atm"]
ORACLE = json.loads(
    (Path(__file__).parent / "deadline_oracle.json").read_text(encoding="utf-8")
)
HAND_COUNTED = {case["id"]: case for case in ORACLE["cases"]}
LATER_DATES = (
    "provisionally_credited_on",
    "investigation_completed_on",
    "error_found_on",
)
CALLERS_DATES = LATER_DATES[1:]
ATM_PATH = f"/v2/disputes/{ATM['dispute_id']}"
ATM_DISPUTE = {
    "token": ATM["dispute_id"],
    "account_token": ATM["account_id"],
    "transaction": {"token": ATM["transaction_id"]},
    "amount": ATM["amount"],
    "notice_received_on": ATM["notice_received_on"],
    "amounts": {"cardholder": {"provisional": 0}},
}

Token = Callable[..., str]
AddTool = Callable[..., None]


@pytest.fixture(scope="module", autouse=True)
def seeded(superuser: DatabaseSettings) -> Iterator[None]:
    """The allow-list and the case rows, written past row security."""
    with connect(superuser) as connection:
        connection.cursor().executemany(
            "INSERT INTO app.allowed_users (oid) VALUES (%s)", [(PREPARER,), (OTHER,)]
        )
        connection.cursor().executemany(
            "INSERT INTO app.cases (case_id, preparer_oid, status) VALUES (%s, %s, %s)",
            [(case_id, *key) for key, case_id in CASES.items()]
            + [(STRANGERS_CASE, STRANGER, "in_review")],
        )
    yield
    with connect(superuser) as connection:
        connection.execute(
            "TRUNCATE app.approvals, app.audit_events, app.actions, app.cases,"
            " app.allowed_users"
        )


@pytest.fixture(autouse=True)
def no_events(superuser: DatabaseSettings) -> None:
    with connect(superuser) as connection:
        connection.execute("TRUNCATE app.audit_events")


@pytest.fixture
def listener() -> Iterator[socket.socket]:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        yield listener


@pytest.fixture
def bank_listener() -> Iterator[socket.socket]:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        yield listener


@pytest.fixture
def base_url(
    listener: socket.socket,
    bank_listener: socket.socket,
    monkeypatch: pytest.MonkeyPatch,
    identity: IdentitySettings,
    jwks_url: str,
    database: DatabaseSettings,
) -> str:
    base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    monkeypatch.setenv("IDENTITY_TENANT_ID", identity.identity_tenant_id)
    monkeypatch.setenv("API_CLIENT_ID", identity.api_client_id)
    monkeypatch.setenv("MCP_CLIENT_ID", identity.mcp_client_id)
    monkeypatch.setenv("MCP_URL", base_url)
    bank_url = f"http://127.0.0.1:{bank_listener.getsockname()[1]}"
    monkeypatch.setenv("BANK_URL", bank_url)
    monkeypatch.setenv("BANK_API_KEY", BANK_KEY)
    monkeypatch.setenv("DATABASE_URL", database.url.get_secret_value())
    monkeypatch.setattr(identity_module, "jwks_uri", lambda tenant_id: jwks_url)
    return base_url


@contextmanager
def running(app: ASGIApp, listener: socket.socket) -> Iterator[None]:
    server = uvicorn.Server(uvicorn.Config(app, log_config=None))
    thread = threading.Thread(target=server.run, args=([listener],))
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        yield
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()


@contextmanager
def serving(listener: socket.socket) -> Iterator[FastMCP]:
    app = create_app()
    with running(app, listener):
        yield app.state.fastmcp_server


@pytest.fixture
def server(listener: socket.socket, base_url: str) -> Iterator[FastMCP]:
    with serving(listener) as server:
        yield server


@pytest.fixture(scope="module")
def bank_records(
    seeded: None, runner: DatabaseSettings, superuser: DatabaseSettings
) -> Iterator[None]:
    """The bank's seed, one case of PREPARER's for each of its disputes, and an
    approved one of OTHER's."""
    bank_seed.load(runner, SEED)
    with connect(superuser) as connection:
        connection.cursor().executemany(
            "INSERT INTO app.cases (case_id, preparer_oid, status, dispute_id)"
            " VALUES (%s, %s, %s, %s)",
            [
                (case_id, PREPARER, "in_review", DISPUTES[scenario]["dispute_id"])
                for scenario, case_id in DISPUTE_CASES.items()
            ]
            + [(OTHERS_DISPUTE_CASE, OTHER, "approved", ATM["dispute_id"])],
        )
    yield
    with connect(superuser) as connection:
        connection.execute(
            "TRUNCATE bank.ledger_entries, bank.disputes, bank.statements,"
            " bank.transactions, bank.accounts"
        )


@dataclass
class Bank:
    """The mock bank, its requests recorded; `answers` replaces its answer per path."""

    app: ASGIApp
    requests: list[Request] = field(default_factory=list)
    answers: dict[str, ASGIApp] = field(default_factory=dict)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        answer = self.app
        if scope["type"] == "http":
            self.requests.append(Request(scope))
            answer = self.answers.get(scope["path"], self.app)
        await answer(scope, receive, send)


@pytest.fixture
def bank(
    bank_records: None, base_url: str, bank_listener: socket.socket
) -> Iterator[Bank]:
    bank = Bank(mockbank.create_app())
    with running(bank, bank_listener):
        yield bank


@pytest.fixture
def token_for(
    identity: IdentitySettings,
    claims: Callable[..., dict[str, Any]],
    sign: Callable[[dict[str, Any]], str],
) -> Token:
    def build(oid: uuid.UUID | str | None, *roles: str) -> str:
        oid = str(oid) if oid else None
        return sign(claims(identity.mcp_client_id, oid=oid, roles=list(roles)))

    return build


@pytest.fixture
def token(token_for: Token) -> str:
    return token_for(PREPARER, "preparer")


@pytest.fixture
def add_tool(monkeypatch: pytest.MonkeyPatch) -> AddTool:
    """Gives a tool name a body of the test's own, with its case found by case_id."""

    def add(server: FastMCP, body: Callable[..., Any], name: str = TOOL) -> None:
        server.tool(body, name=name)
        monkeypatch.setitem(mcp_server.CASE_QUERIES, name, ("case_id", CASE_BY_ID))

    return add


@pytest.fixture
def bodies_run(server: FastMCP, add_tool: AddTool) -> list[str]:
    """The case IDs the test's own body of TOOL ran for."""
    ran: list[str] = []

    def probe(case_id: str) -> bool:
        ran.append(case_id)
        return True

    add_tool(server, probe)
    return ran


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The actions the policy engine was asked about."""
    actions: list[str] = []

    async def recording(
        cerbos: Any, principal: Principal, action: str, case: Case
    ) -> bool:
        actions.append(action)
        return await authorize(cerbos, principal, action, case)

    monkeypatch.setattr(mcp_server, "authorize", recording)
    return actions


@pytest.fixture
def without_audit_insert(superuser: DatabaseSettings) -> Iterator[Callable[[], None]]:
    """Takes app_rw's INSERT on the audit table when called, until the test ends."""

    def revoke() -> None:
        with connect(superuser) as connection:
            connection.execute("REVOKE INSERT ON app.audit_events FROM app_rw")

    yield revoke
    with connect(superuser) as connection:
        connection.execute(
            "GRANT INSERT (case_id, actor_oid, call_id, operation, outcome, action_id)"
            " ON app.audit_events TO app_rw"
        )


def set_switch(superuser: DatabaseSettings, value: bool | None) -> None:
    """None leaves app.system_flags without its row."""
    with connect(superuser) as connection:
        connection.execute("DELETE FROM app.system_flags")
        if value is not None:
            connection.execute("INSERT INTO app.system_flags VALUES (%s)", [value])


@pytest.fixture
def switch(superuser: DatabaseSettings) -> Iterator[Callable[[bool | None], None]]:
    yield lambda value: set_switch(superuser, value)
    set_switch(superuser, False)


def events(superuser: DatabaseSettings) -> list[tuple[Any, ...]]:
    with connect(superuser) as connection:
        return connection.execute(
            "SELECT case_id::text, actor_oid, operation, outcome"
            " FROM app.audit_events ORDER BY occurred_at"
        ).fetchall()


def call_ids(superuser: DatabaseSettings) -> set[Any]:
    with connect(superuser) as connection:
        rows = connection.execute("SELECT call_id FROM app.audit_events").fetchall()
    return {call_id for (call_id,) in rows}


def logged(caplog: pytest.LogCaptureFixture) -> list[tuple[Any, ...]]:
    """The values of each line the server logged: for the gate's, principal,
    operation, case and outcome."""
    return [
        record.args
        for record in caplog.records
        if record.name == mcp_server.__name__ and isinstance(record.args, tuple)
    ]


def initialize(base_url: str, **headers: str) -> httpx.Response:
    return httpx.post(
        f"{base_url}/mcp",
        json=INITIALIZE,
        headers={"Accept": "application/json, text/event-stream"} | headers,
    )


def call(
    base_url: str, token: str, tool: str, *, timeout: float = 10, **arguments: Any
) -> Any:
    async def request() -> Any:
        url = f"{base_url}/mcp"
        async with Client(
            url, auth=token, mode="2026-07-28", timeout=timeout
        ) as client:
            return (await client.call_tool(tool, arguments)).data

    return asyncio.run(request())


def refusal(base_url: str, token: str, tool: str, **arguments: Any) -> str:
    with pytest.raises(ToolError) as refused:
        call(base_url, token, tool, **arguments)
    return str(refused.value)


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize("api_token", [False, True], ids=["no-token", "api-audience"])
def test_a_request_without_an_mcp_token_is_refused(
    api_token: bool,
    base_url: str,
    token: str,
    identity: IdentitySettings,
    claims: Callable[..., dict[str, Any]],
    sign: Callable[[dict[str, Any]], str],
) -> None:
    headers = (
        {"Authorization": f"Bearer {sign(claims(identity.api_client_id))}"}
        if api_token
        else {}
    )
    assert initialize(base_url, **headers).status_code == 401
    assert initialize(base_url, Authorization=f"Bearer {token}").status_code == 200


@pytest.mark.usefixtures("server")
def test_the_protected_resource_document(
    base_url: str, identity: IdentitySettings
) -> None:
    document_url = f"{base_url}/.well-known/oauth-protected-resource/mcp"
    scope = f"api://{identity.mcp_client_id}/access_as_user"

    document = httpx.get(document_url).json()
    assert document["resource"] == f"{base_url}/mcp"
    assert document["authorization_servers"] == [issuer(identity.identity_tenant_id)]
    assert document["scopes_supported"] == [scope]
    assert document["bearer_methods_supported"] == ["header"]

    challenge = initialize(base_url).headers["WWW-Authenticate"]
    assert f'resource_metadata="{document_url}"' in challenge
    assert f'scope="{scope}"' in challenge


@pytest.mark.usefixtures("server")
def test_a_foreign_origin_is_refused(base_url: str, token: str) -> None:
    bearer = f"Bearer {token}"
    foreign = initialize(
        base_url, Authorization=bearer, Origin="https://foreign.example"
    )
    assert foreign.status_code == 403
    own = initialize(base_url, Authorization=bearer, Origin=base_url)
    assert own.status_code == 200


@pytest.mark.usefixtures("base_url")
@pytest.mark.parametrize(
    ("address", "host", "status"),
    [
        ("127.0.0.1", "127.0.0.1", 401),
        ("127.0.0.1", "foreign.example", 421),
        ("127.0.0.1", "10.0.0.5", 421),
        ("10.0.0.5", "10.0.0.5", 401),
        ("10.0.0.5", "foreign.example", 421),
    ],
)
def test_a_host_other_than_loopback_or_the_connections_own_address_is_refused(
    address: str, host: str, status: int
) -> None:
    """An admitted request goes on to the token check, which refuses it with 401."""

    async def post() -> httpx.Response:
        # ASGITransport gives the application the URL's host as the server's address.
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.post(f"http://{address}/mcp", headers={"Host": host})

    assert asyncio.run(post()).status_code == status


@pytest.mark.usefixtures("server")
def test_a_handshake_client_gets_no_session_id(base_url: str, token: str) -> None:
    answer = initialize(base_url, Authorization=f"Bearer {token}")
    assert answer.status_code == 200
    assert "mcp-session-id" not in answer.headers


def test_a_tool_argument_of_another_type_is_refused(
    server: FastMCP, base_url: str, token: str, add_tool: AddTool
) -> None:
    def echo(case_id: str, flag: bool) -> bool:
        return flag

    add_tool(server, echo)
    assert call(base_url, token, TOOL, case_id=CASE, flag=True) is True
    assert "validation error" in refusal(
        base_url, token, TOOL, case_id=CASE, flag="true"
    )


def test_an_internal_error_is_masked(
    server: FastMCP, base_url: str, token: str, add_tool: AddTool
) -> None:
    def fail(case_id: str) -> None:
        raise RuntimeError("internal detail")

    add_tool(server, fail)
    assert refusal(base_url, token, TOOL, case_id=CASE) == (
        f"Error calling tool {TOOL!r}"
    )


@pytest.mark.parametrize(
    ("oid", "role"),
    [(None, "preparer"), ("no-uuid", "preparer"), (PREPARER, "administrator")],
    ids=["no-oid", "malformed-oid", "unknown-role"],
)
def test_claims_that_make_no_principal_are_refused(
    oid: uuid.UUID | str | None,
    role: str,
    base_url: str,
    token_for: Token,
    bodies_run: list[str],
    asked: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    answer = refusal(base_url, token_for(oid, role), TOOL, case_id=CASE)
    assert answer == "the token names no valid principal"
    assert asked == bodies_run == []
    assert logged(caplog) == [(None, OPERATION, CASE, "no valid principal")]


def test_a_call_without_an_access_token_names_no_principal(
    base_url: str,
    add_tool: AddTool,
    asked: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """In process no token verifier runs, so the gate itself refuses the call."""
    server = create_app().state.fastmcp_server
    ran = []

    def probe(case_id: str) -> None:
        ran.append(case_id)

    add_tool(server, probe)

    async def request() -> None:
        async with Client(server) as client:
            await client.call_tool(TOOL, {"case_id": CASE})

    with pytest.raises(ToolError) as refused:
        asyncio.run(request())
    assert str(refused.value) == "the token names no valid principal"
    assert asked == ran == []
    assert logged(caplog) == [(None, OPERATION, CASE, "no valid principal")]


@pytest.mark.parametrize(
    "tool", ["account_activity", "deadlines", "citation_lookup", "post_action"]
)
def test_each_tool_is_asked_as_its_own_action(
    tool: str,
    server: FastMCP,
    base_url: str,
    token: str,
    add_tool: AddTool,
    asked: list[str],
) -> None:
    def body(case_id: str) -> None:
        pass

    add_tool(server, body, tool)
    with contextlib.suppress(ToolError):
        call(base_url, token, tool, case_id=CASE)
    assert asked == [f"call:{tool}"]


def test_a_tool_without_a_case_query_is_refused(
    server: FastMCP,
    base_url: str,
    token: str,
    asked: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    ran = []

    @server.tool
    def unlisted(case_id: str) -> None:
        ran.append(case_id)

    assert refusal(base_url, token, "unlisted", case_id=CASE) == "not allowed"
    assert ran == asked == []
    assert logged(caplog) == [(None, "call:unlisted", CASE, "no case query")]


# Rows of the decision table: the caller's roles, then the answer per case.
OK, DENIED, UNSEEN = "ran", "not allowed", "no such case"
READS = {
    "preparer": (OK, OK, UNSEEN, UNSEEN),
    "approver": (UNSEEN, UNSEEN, UNSEEN, DENIED),
    "restricted_viewer": (DENIED, DENIED, DENIED, DENIED),
    "preparer approver": (OK, OK, UNSEEN, DENIED),
    "preparer restricted_viewer": (OK, OK, DENIED, DENIED),
    "approver restricted_viewer": (DENIED, DENIED, DENIED, DENIED),
    "preparer approver restricted_viewer": (OK, OK, DENIED, DENIED),
}
READ_CASES = [
    (PREPARER, "in_review"),
    (PREPARER, "approved"),
    (OTHER, "in_review"),
    (OTHER, "approved"),
]
POSTS = {
    "preparer": (DENIED, DENIED, UNSEEN, UNSEEN, UNSEEN),
    "approver": (UNSEEN, UNSEEN, UNSEEN, DENIED, OK),
    "restricted_viewer": (DENIED, DENIED, DENIED, DENIED, DENIED),
    "preparer approver": (DENIED, DENIED, UNSEEN, DENIED, OK),
    "preparer restricted_viewer": (DENIED, DENIED, DENIED, DENIED, DENIED),
    "approver restricted_viewer": (DENIED, DENIED, DENIED, DENIED, OK),
    "preparer approver restricted_viewer": (DENIED, DENIED, DENIED, DENIED, OK),
}
POST_CASES = [
    (PREPARER, "in_review"),
    (PREPARER, "approved"),
    (OTHER, "in_review"),
    (OTHER, "awaiting_approval"),
    (OTHER, "approved"),
]


def answers(
    base_url: str, token: str, tool: str, cases: list[tuple[uuid.UUID, str]]
) -> tuple[str, ...]:
    def answer(case_id: uuid.UUID) -> str:
        try:
            return str(call(base_url, token, tool, case_id=str(case_id)))
        except ToolError as refused:
            return str(refused)

    return tuple(answer(CASES[key]) for key in cases)


@pytest.mark.parametrize("roles", READS)
def test_the_tool_matrix(
    roles: str,
    server: FastMCP,
    base_url: str,
    token_for: Token,
    add_tool: AddTool,
    switch: Callable[[bool | None], None],
) -> None:
    def run(case_id: str) -> str:
        return OK

    add_tool(server, run, "account_activity")
    add_tool(server, run, "post_action")
    token = token_for(PREPARER, *roles.split())

    switch(True)
    assert answers(base_url, token, "account_activity", READ_CASES) == READS[roles]
    assert answers(base_url, token, "post_action", POST_CASES) == POSTS[roles]
    for value in (False, None):
        switch(value)
        assert answers(base_url, token, "account_activity", READ_CASES) == READS[roles]
        assert answers(base_url, token, "post_action", POST_CASES) == tuple(
            DENIED if answer == OK else answer for answer in POSTS[roles]
        )


def test_a_denied_call_runs_no_body(
    base_url: str, token_for: Token, bodies_run: list[str]
) -> None:
    # An approver may write events on this case, so only the refusal stops the body.
    approver = token_for(PREPARER, "approver")
    answer = refusal(base_url, approver, TOOL, case_id=OTHERS_APPROVED_CASE)
    assert answer == "not allowed"
    assert bodies_run == []


def test_a_silent_pdp_refuses_the_call_and_holds_no_connection(
    listener: socket.socket,
    base_url: str,
    token: str,
    add_tool: AddTool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pools = {}

    def recording(settings: DatabaseSettings, role: str) -> Any:
        pools[role] = role_pool(settings, role)
        return pools[role]

    ran = []

    def probe(case_id: str) -> None:
        ran.append(case_id)

    monkeypatch.setattr(mcp_server, "role_pool", recording)
    with socket.create_server(("127.0.0.1", 0)) as pdp:
        pdp.settimeout(5)
        address = f"127.0.0.1:{pdp.getsockname()[1]}"
        monkeypatch.setattr(mcp_server, "PDP_ADDRESS", address)
        with serving(listener) as server, ThreadPoolExecutor() as executor:
            add_tool(server, probe)
            answer = executor.submit(refusal, base_url, token, TOOL, case_id=CASE)
            # The question has been sent once its connection is accepted.
            with pdp.accept()[0]:
                idle = False
                deadline = time.monotonic() + 2
                while not idle and time.monotonic() < deadline:
                    time.sleep(0.01)
                    stats = pools["app_rw"].get_stats()
                    idle = stats["pool_available"] == stats["pool_size"]
                assert not answer.done()
                assert idle
                assert answer.result() == "authorization is unavailable"
    assert ran == []
    assert logged(caplog) == [(PREPARER, OPERATION, CASE, "unanswered")]


def test_an_absent_pdp_refuses_the_call(
    listener: socket.socket,
    base_url: str,
    token: str,
    add_tool: AddTool,
    closed_port: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = []

    def probe(case_id: str) -> None:
        ran.append(case_id)

    monkeypatch.setattr(mcp_server, "PDP_ADDRESS", closed_port)
    with serving(listener) as server:
        add_tool(server, probe)
        answer = refusal(base_url, token, TOOL, case_id=CASE)
    assert answer == "authorization is unavailable"
    assert ran == []


def test_a_database_that_cannot_answer_refuses_the_call(
    base_url: str, token: str, bodies_run: list[str], superuser: DatabaseSettings
) -> None:
    with connect(superuser) as connection:
        connection.execute("REVOKE SELECT ON app.system_flags FROM app_rw")
    try:
        answer = refusal(base_url, token, TOOL, case_id=CASE)
    finally:
        with connect(superuser) as connection:
            connection.execute("GRANT SELECT ON app.system_flags TO app_rw")
    assert answer == "authorization is unavailable"
    assert bodies_run == []


@pytest.mark.parametrize(
    ("oid", "roles", "case_id"),
    [
        (PREPARER, ["preparer"], str(uuid.UUID(int=9))),
        (PREPARER, ["preparer"], "no-uuid"),
        (PREPARER, ["preparer"], OTHERS_CASE),
        (STRANGER, ["preparer", "restricted_viewer"], STRANGERS_CASE),
        (PREPARER, [], CASE),
    ],
    ids=["missing", "no-uuid", "unseen", "off-the-allow-list", "no-role"],
)
def test_unseen_and_missing_cases_answer_alike(
    oid: uuid.UUID,
    roles: list[str],
    case_id: str,
    base_url: str,
    token_for: Token,
    bodies_run: list[str],
    asked: list[str],
) -> None:
    answer = refusal(base_url, token_for(oid, *roles), TOOL, case_id=case_id)
    assert answer == "no such case"
    assert asked == bodies_run == []


def test_an_unseen_case_is_logged(
    base_url: str,
    token: str,
    bodies_run: list[str],
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    refusal(base_url, token, TOOL, case_id=OTHERS_CASE)
    assert logged(caplog) == [(PREPARER, OPERATION, OTHERS_CASE, "no such case")]
    assert events(superuser) == []


def test_the_case_is_read_as_the_caller(
    base_url: str, token_for: Token, bodies_run: list[str]
) -> None:
    assert call(base_url, token_for(PREPARER, "preparer"), TOOL, case_id=CASE)
    other = token_for(OTHER, "preparer")
    assert refusal(base_url, other, TOOL, case_id=CASE) == "no such case"
    approver = token_for(PREPARER, "approver")
    assert refusal(base_url, approver, TOOL, case_id=CASE) == "no such case"
    assert bodies_run == [CASE]


def test_the_principals_settings_and_the_reads_share_one_transaction(
    database: DatabaseSettings,
) -> None:
    principal = Principal(oid=PREPARER, roles=frozenset({"preparer"}))

    async def read() -> Any:
        async with (
            role_pool(database, "app_rw") as pool,
            principal_transaction(pool, principal) as connection,
        ):
            return await (await connection.execute(CASE_BY_ID, [CASE])).fetchone()

    row = asyncio.run(read())
    assert row is not None
    assert row["preparer_oid"] == PREPARER


def test_no_principal_setting_outlives_its_transaction(
    database: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = Principal(oid=PREPARER, roles=frozenset({"preparer"}))
    # One connection, so the second checkout gets the one the first returned.
    monkeypatch.setitem(ROLE_POOL_SIZES, "app_rw", 1)

    async def settings_left() -> Any:
        async with role_pool(database, "app_rw") as pool:
            async with principal_transaction(pool, principal):
                pass
            async with pool.connection() as connection:
                cursor = await connection.execute(
                    "SELECT current_setting('app.oid', true) AS oid,"
                    " current_setting('app.roles', true) AS roles"
                )
                return await cursor.fetchone()

    assert asyncio.run(settings_left()) == {"oid": "", "roles": ""}


def test_a_call_that_cannot_be_recorded_does_not_run(
    base_url: str,
    token: str,
    bodies_run: list[str],
    without_audit_insert: Callable[[], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    without_audit_insert()
    answer = refusal(base_url, token, TOOL, case_id=CASE)
    assert answer == "authorization is unavailable"
    assert bodies_run == []
    assert logged(caplog) == [(PREPARER, OPERATION, CASE, "allowed")]


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_each_call_leaves_its_events(
    outcome: str,
    server: FastMCP,
    base_url: str,
    token: str,
    add_tool: AddTool,
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def probe(case_id: str) -> None:
        if outcome == "failed":
            raise ToolError("refused by the tool")

    add_tool(server, probe)
    if outcome == "failed":
        answer = refusal(base_url, token, TOOL, case_id=CASE)
        assert answer == "refused by the tool"
    else:
        call(base_url, token, TOOL, case_id=CASE)
    assert events(superuser) == [
        (CASE, PREPARER, OPERATION, "allowed"),
        (CASE, PREPARER, OPERATION, outcome),
    ]
    assert [action_id for _, action_id, _ in post_events(superuser)] == [None, None]
    assert len(call_ids(superuser)) == 1
    assert logged(caplog) == []


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_a_lost_event_keeps_the_result(
    outcome: str,
    server: FastMCP,
    base_url: str,
    token: str,
    add_tool: AddTool,
    without_audit_insert: Callable[[], None],
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The body takes the grant away: the first event is committed, the second fails."""

    def probe(case_id: str) -> str:
        without_audit_insert()
        if outcome == "failed":
            raise ToolError("refused by the tool")
        return "result"

    add_tool(server, probe)
    if outcome == "failed":
        answer = refusal(base_url, token, TOOL, case_id=CASE)
        assert answer == "refused by the tool"
    else:
        assert call(base_url, token, TOOL, case_id=CASE) == "result"
    assert events(superuser) == [(CASE, PREPARER, OPERATION, "allowed")]
    assert logged(caplog) == [(PREPARER, OPERATION, CASE, outcome)]


def test_a_cancelled_call_is_logged(
    server: FastMCP,
    base_url: str,
    token: str,
    add_tool: AddTool,
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def probe(case_id: str) -> None:
        await asyncio.sleep(30)

    add_tool(server, probe)
    with pytest.raises(McpError):
        call(base_url, token, TOOL, timeout=1, case_id=CASE)
    deadline = time.monotonic() + 5
    while not logged(caplog) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert logged(caplog) == [(PREPARER, OPERATION, CASE, "unknown")]
    assert events(superuser) == [(CASE, PREPARER, OPERATION, "allowed")]


def test_a_call_cancelled_while_the_pdp_is_silent_is_logged(
    listener: socket.socket,
    base_url: str,
    token: str,
    add_tool: AddTool,
    monkeypatch: pytest.MonkeyPatch,
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The client gives up after 1 s, well inside the engine's own time-out, so
    only the cancellation can end the question."""
    ran = []

    def probe(case_id: str) -> None:
        ran.append(case_id)

    with socket.create_server(("127.0.0.1", 0)) as pdp:
        monkeypatch.setattr(
            mcp_server, "PDP_ADDRESS", f"127.0.0.1:{pdp.getsockname()[1]}"
        )
        with serving(listener) as server:
            add_tool(server, probe)
            with pytest.raises(McpError):
                call(base_url, token, TOOL, timeout=1, case_id=CASE)
            deadline = time.monotonic() + 2
            while not logged(caplog) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert logged(caplog) == [(PREPARER, OPERATION, CASE, "cancelled")]
    assert ran == []
    assert events(superuser) == []


def test_a_call_cancelled_while_its_event_waits_is_logged(
    base_url: str,
    token: str,
    bodies_run: list[str],
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The test's own transaction locks the audit table, so the first event waits."""
    with connect(superuser) as connection:
        connection.execute("LOCK TABLE app.audit_events IN ACCESS EXCLUSIVE MODE")
        with pytest.raises(McpError):
            call(base_url, token, TOOL, timeout=1, case_id=CASE)
        deadline = time.monotonic() + 2
        while not logged(caplog) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert logged(caplog) == [(PREPARER, OPERATION, CASE, "cancelled")]
    assert bodies_run == []
    assert events(superuser) == []


def test_a_denial_is_recorded(
    base_url: str,
    token_for: Token,
    bodies_run: list[str],
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    approver = token_for(PREPARER, "approver")
    answer = refusal(base_url, approver, TOOL, case_id=OTHERS_APPROVED_CASE)
    assert answer == "not allowed"
    assert events(superuser) == [(OTHERS_APPROVED_CASE, PREPARER, OPERATION, "denied")]
    assert logged(caplog) == []


def test_a_viewers_denial_is_logged(
    base_url: str,
    token_for: Token,
    bodies_run: list[str],
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    viewer = token_for(PREPARER, "restricted_viewer")
    assert refusal(base_url, viewer, TOOL, case_id=CASE) == "not allowed"
    assert logged(caplog) == [(PREPARER, OPERATION, CASE, "denied")]
    assert events(superuser) == []


def test_a_denied_call_is_in_the_pdps_decision_log(
    base_url: str,
    token_for: Token,
    bodies_run: list[str],
    superuser: DatabaseSettings,
) -> None:
    case_id = str(uuid.uuid4())
    with connect(superuser) as connection:
        connection.execute(
            "INSERT INTO app.cases (case_id, preparer_oid, status)"
            " VALUES (%s, %s, 'in_review')",
            [case_id, OTHER],
        )
    viewer = token_for(PREPARER, "restricted_viewer")
    assert refusal(base_url, viewer, TOOL, case_id=case_id) == "not allowed"

    output = logged_output(
        lambda record: record["checkResources"]["outputs"][0]["resourceId"] == case_id
    )
    assert output["actions"][OPERATION]["effect"] == "EFFECT_DENY"


def test_a_denial_whose_event_fails_is_still_a_denial(
    base_url: str,
    token_for: Token,
    bodies_run: list[str],
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A constraint of the test's own refuses the event: an error other than a
    missing privilege."""
    with connect(superuser) as connection:
        connection.execute(
            "ALTER TABLE app.audit_events"
            " ADD CONSTRAINT no_denial CHECK (outcome <> 'denied') NOT VALID"
        )
    try:
        approver = token_for(PREPARER, "approver")
        answer = refusal(base_url, approver, TOOL, case_id=OTHERS_APPROVED_CASE)
    finally:
        with connect(superuser) as connection:
            connection.execute("ALTER TABLE app.audit_events DROP CONSTRAINT no_denial")
    assert answer == "not allowed"
    assert bodies_run == []
    assert logged(caplog) == [(PREPARER, OPERATION, OTHERS_APPROVED_CASE, "denied")]
    assert events(superuser) == []


@pytest.mark.usefixtures("server")
def test_the_tool_schemas(base_url: str, token: str) -> None:
    async def tools() -> Any:
        async with Client(f"{base_url}/mcp", auth=token, mode="2026-07-28") as client:
            return await client.list_tools()

    listed = {tool.name: tool for tool in asyncio.run(tools())}
    assert set(listed) == {
        "account_activity",
        "deadlines",
        "citation_lookup",
        "post_action",
    }

    activity = listed["account_activity"]
    assert activity.input_schema["additionalProperties"] is False
    assert activity.input_schema["required"] == ["case_id"]
    assert activity.input_schema["properties"] == {
        "case_id": {"type": "string", "format": "uuid"}
    }

    limits = listed["deadlines"]
    described = {
        name: " ".join(schema.pop("description").split())
        for name, schema in limits.input_schema["properties"].items()
    }
    assert described == {
        "case_id": "The case whose dispute the limits are for.",
        "written_confirmation_required": "The bank asked the consumer for written"
        " confirmation of an oral notice of error.",
        "existing_customer": "Each customer on the account has had, within 30"
        " calendar days before the account was established, another account at the"
        " depositary bank for at least 30 calendar days (12 CFR 229.13(a)(2), the"
        " Regulation CC definition comment 1005.7(b)(10)-2 names), so the account is"
        " not a new account and the new-account periods do not apply.",
        "investigation_completed_on": "The day the investigation was completed,"
        " once it is known.",
        "error_found_on": "The day the bank determined that an error occurred, once"
        " it is known.",
    }
    assert limits.description == (
        "The Regulation E time limits for the case's dispute, each with its"
        " paragraph.\n\nThe date of a provisional credit is the bank's."
    )
    later_date = {
        "anyOf": [{"type": "string", "format": "date"}, {"type": "null"}],
        "default": None,
    }
    assert limits.input_schema["additionalProperties"] is False
    assert limits.input_schema["required"] == [
        "case_id",
        "written_confirmation_required",
        "existing_customer",
    ]
    assert limits.input_schema["properties"] == {
        "case_id": {"type": "string", "format": "uuid"},
        "written_confirmation_required": {"type": "boolean"},
        "existing_customer": {"type": "boolean"},
        "investigation_completed_on": later_date,
        "error_found_on": later_date,
    }

    lookup = listed["citation_lookup"]
    assert lookup.input_schema["additionalProperties"] is False
    assert lookup.input_schema["required"] == ["case_id", "paragraph_id"]
    assert lookup.input_schema["properties"] == {
        "case_id": {"type": "string", "format": "uuid"},
        "paragraph_id": {"type": "string"},
    }
    assert set(lookup.output_schema["properties"]) == {
        "paragraph_id",
        "text",
        "section",
        "source",
        "legal_status",
        "snapshot",
        "corpus_snapshot",
        "procedure_id",
        "procedure_version",
    }

    post = listed["post_action"]
    assert post.input_schema["additionalProperties"] is False
    assert post.input_schema["required"] == ["action_id"]
    assert post.input_schema["properties"] == {
        "action_id": {"type": "string", "format": "uuid"}
    }
    assert set(post.output_schema["properties"]) == {
        "token",
        "amount",
        "effective_date",
        "dispute_id",
    }


@pytest.mark.usefixtures("server")
def test_a_citation_is_the_paragraphs_own_text(
    base_url: str, token: str, store: PGVectorStore
) -> None:
    citation = call(
        base_url, token, "citation_lookup", case_id=CASE, paragraph_id=CREDIT_PARAGRAPH
    )
    assert citation.text == CREDIT_TEXT


@pytest.fixture(scope="module")
def default_loaded(
    store: PGVectorStore,
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
) -> Iterator[None]:
    """The default snapshot, which holds both labels; then the step-2 one again."""
    with loader_grant():
        load(database, DEFAULT_SNAPSHOT_DIR, settings)
    yield
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)


@pytest.fixture
def restricted_paragraph(default_loaded: None) -> str:
    _, chunks, _ = read_corpus(DEFAULT_SNAPSHOT_DIR)
    return next(
        chunk["paragraph_id"]
        for chunk in chunks
        if chunk.get("access_label") == "restricted"
    )


async def public_only(cerbos: Any, principal: Principal) -> frozenset[str]:
    return frozenset({"public"})


@pytest.mark.usefixtures("server", "default_loaded")
def test_a_citation_on_the_default_snapshot_is_the_paragraphs_own_text(
    base_url: str, token: str
) -> None:
    citation = call(
        base_url, token, "citation_lookup", case_id=CASE, paragraph_id=CREDIT_PARAGRAPH
    )
    assert citation.text == CREDIT_TEXT


@pytest.mark.usefixtures("server", "default_loaded")
def test_a_citation_names_the_active_snapshot(base_url: str, token: str) -> None:
    citation = call(
        base_url, token, "citation_lookup", case_id=CASE, paragraph_id=CREDIT_PARAGRAPH
    )
    assert citation.corpus_snapshot == sha256(DEFAULT_SNAPSHOT_DIR / MANIFEST)


@pytest.mark.usefixtures("server")
def test_a_citation_is_read_on_the_tier_of_the_labels(
    base_url: str,
    token: str,
    restricted_paragraph: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def cite(paragraph_id: str) -> Any:
        return call(
            base_url, token, "citation_lookup", case_id=CASE, paragraph_id=paragraph_id
        )

    assert cite(restricted_paragraph).paragraph_id == restricted_paragraph
    monkeypatch.setattr(mcp_server, "allowed_labels", public_only)
    assert cite(CREDIT_PARAGRAPH).paragraph_id == CREDIT_PARAGRAPH
    with pytest.raises(ToolError, match="no such paragraph"):
        cite(restricted_paragraph)


@pytest.fixture
def inactive_paragraph(
    default_loaded: None, superuser: DatabaseSettings
) -> Iterator[str]:
    """A public paragraph that only a snapshot that is not active holds."""
    with connect(superuser) as connection:
        connection.execute(
            "INSERT INTO corpus.corpus_snapshots (snapshot_id, ecfr_date)"
            " VALUES ('inactive', '2026-01-01')"
        )
        connection.execute(
            "INSERT INTO corpus.chunks (chunk_id, content, embedding, paragraph_id,"
            " part, section, source, legal_status, snapshot, access_label,"
            " corpus_snapshot, own_text, content_tsv)"
            " SELECT gen_random_uuid(), content, embedding, 'inactive-1', part,"
            " section, source, legal_status, snapshot, access_label, 'inactive',"
            " own_text, content_tsv FROM corpus.chunks WHERE paragraph_id = %s",
            [CREDIT_PARAGRAPH],
        )
    yield "inactive-1"
    with connect(superuser) as connection:
        connection.execute(
            "DELETE FROM corpus.chunks WHERE corpus_snapshot = 'inactive'"
        )
        connection.execute(
            "DELETE FROM corpus.corpus_snapshots WHERE snapshot_id = 'inactive'"
        )


@pytest.mark.usefixtures("server")
def test_a_hidden_paragraph_answers_as_an_absent_one(
    base_url: str,
    token: str,
    restricted_paragraph: str,
    inactive_paragraph: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_server, "allowed_labels", public_only)
    for paragraph_id in (restricted_paragraph, inactive_paragraph, "absent"):
        answer = refusal(
            base_url, token, "citation_lookup", case_id=CASE, paragraph_id=paragraph_id
        )
        assert answer == "no such paragraph"


def entry(transaction: dict[str, Any]) -> dict[str, Any]:
    """A seeded transaction as the bank lists it."""
    return {
        "token": transaction["transaction_id"],
        "date": transaction["posted_on"],
        **{
            column: transaction[column]
            for column in ("amount", "descriptor", "channel", "merchant_country")
        },
    }


def structured(base_url: str, token: str, tool: str, **arguments: Any) -> Any:
    """The tool's result as the JSON it was sent in."""

    async def request() -> Any:
        async with Client(f"{base_url}/mcp", auth=token, mode="2026-07-28") as client:
            return (await client.call_tool(tool, arguments)).structured_content

    return asyncio.run(request())


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize("scenario", ["atm", "billing_error"])
def test_account_activity_reads_the_cases_account(
    scenario: str, base_url: str, token: str, bank: Bank
) -> None:
    account_id = DISPUTES[scenario]["account_id"]
    account = next(a for a in SEED["accounts"] if a["account_id"] == account_id)

    result = structured(
        base_url, token, "account_activity", case_id=DISPUTE_CASES[scenario]
    )
    assert result["account"] == {
        "token": account_id,
        "kind": account["kind"],
        "opened_on": account["opened_on"],
    }
    by_token = sorted(result["entries"], key=lambda listed: listed["token"])
    assert by_token == sorted(
        (
            entry(transaction)
            for transaction in SEED["transactions"]
            if transaction["account_id"] == account_id
        ),
        key=lambda listed: listed["token"],
    )


@pytest.mark.usefixtures("server")
def test_a_case_without_a_dispute_is_refused(
    base_url: str, token: str, bank: Bank
) -> None:
    answer = refusal(base_url, token, "account_activity", case_id=CASE)
    assert answer == "the case names no dispute"
    assert bank.requests == []


@pytest.mark.usefixtures("server")
def test_a_denied_call_reaches_no_bank(
    base_url: str, token_for: Token, bank: Bank
) -> None:
    # An approver may write events on this case, so only the refusal stops the read.
    approver = token_for(PREPARER, "approver")
    with contextlib.suppress(ToolError):
        call(base_url, approver, "account_activity", case_id=OTHERS_DISPUTE_CASE)
    assert bank.requests == []

    preparer = token_for(OTHER, "preparer")
    call(base_url, preparer, "account_activity", case_id=OTHERS_DISPUTE_CASE)
    assert bank.requests != []


@pytest.mark.usefixtures("server")
def test_the_bank_gets_only_its_key(base_url: str, token: str, bank: Bank) -> None:
    call(base_url, token, "account_activity", case_id=DISPUTE_CASES["atm"])
    assert [request.headers["Authorization"] for request in bank.requests] == [
        BANK_KEY
    ] * 3
    assert not any(token in str(request.headers) for request in bank.requests)


UNAVAILABLE = "the bank is unavailable"
REFUSED = "the bank refused this server's request"


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (Response(status_code=404), "the bank has no such record"),
        (Response(status_code=401), REFUSED),
        (JSONResponse({"detail": [{"type": "uuid_parsing"}]}, 400), REFUSED),
        (Response(status_code=500), UNAVAILABLE),
        (Response(status_code=503), UNAVAILABLE),
        (Response(status_code=307, headers={"Location": "/"}), UNAVAILABLE),
        (JSONResponse(ATM_DISPUTE, 203), UNAVAILABLE),
        (Response("no JSON"), UNAVAILABLE),
        (JSONResponse({"token": ATM["dispute_id"]}), UNAVAILABLE),
        (Response("no gzip", headers={"Content-Encoding": "gzip"}), UNAVAILABLE),
    ],
    ids=[
        "404",
        "401",
        "400",
        "500",
        "503",
        "another-status",
        "another-success",
        "no-json",
        "another-model",
        "undecodable",
    ],
)
def test_each_bank_answer_to_a_read_is_named(
    answer: Response,
    text: str,
    base_url: str,
    token: str,
    bank: Bank,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bank.answers[ATM_PATH] = answer
    case_id = DISPUTE_CASES["atm"]
    assert refusal(base_url, token, "account_activity", case_id=case_id) == text
    assert logged(caplog) == ([(answer.status_code,)] if text == REFUSED else [])


def test_a_silent_bank_is_unavailable(
    listener: socket.socket,
    base_url: str,
    token: str,
    bank: Bank,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def silent(scope: Scope, receive: Receive, send: Send) -> None:
        await asyncio.sleep(3)

    bank.answers[ATM_PATH] = silent
    monkeypatch.setattr(mcp_server, "BANK_TIMEOUT_SECONDS", 0.2)
    with serving(listener):
        answer = refusal(
            base_url,
            token,
            "account_activity",
            timeout=2,
            case_id=DISPUTE_CASES["atm"],
        )
    assert answer == UNAVAILABLE


@pytest.mark.usefixtures("bank_records")
def test_an_absent_bank_is_unavailable(
    listener: socket.socket,
    base_url: str,
    token: str,
    closed_port: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BANK_URL", f"http://{closed_port}")
    with serving(listener):
        answer = refusal(
            base_url, token, "account_activity", case_id=DISPUTE_CASES["atm"]
        )
    assert answer == UNAVAILABLE


@pytest.mark.usefixtures("base_url")
def test_the_bank_key_is_not_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = McpSettings()
    assert settings.bank_api_key.get_secret_value() == BANK_KEY
    assert BANK_KEY not in f"{settings!r} {settings} {settings.model_dump_json()}"

    short = BANK_KEY[:-12]
    monkeypatch.setenv("BANK_API_KEY", short)
    with pytest.raises(ValidationError) as refused:
        create_app()
    assert "bank_api_key" in str(refused.value)
    assert short not in str(refused.value)


@pytest.fixture
def computed_from(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The arguments of each call of compute_deadlines, which still runs."""
    calls: list[dict[str, Any]] = []

    def recording(**arguments: Any) -> Deadlines:
        calls.append(arguments)
        return compute_deadlines(**arguments)

    monkeypatch.setattr(mcp_server, "compute_deadlines", recording)
    return calls


def limits(base_url: str, token: str, scenario: str, **arguments: Any) -> Any:
    flags = {"written_confirmation_required": False, "existing_customer": False}
    case_id = DISPUTE_CASES[scenario]
    return structured(
        base_url, token, "deadlines", **({"case_id": case_id} | flags | arguments)
    )


def limits_refusal(base_url: str, token: str, scenario: str, **arguments: Any) -> str:
    with pytest.raises(ToolError) as refused:
        limits(base_url, token, scenario, **arguments)
    return str(refused.value)


def activity_with(*added: dict[str, Any], **changes: Any) -> JSONResponse:
    """The activity of ATM's account, its disputed transaction changed."""
    listed = [
        entry(transaction | changes)
        if transaction["transaction_id"] == ATM["transaction_id"]
        else entry(transaction)
        for transaction in SEED["transactions"]
        if transaction["account_id"] == ATM["account_id"]
    ]
    return JSONResponse({"data": [*listed, *added]})


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("scenario", "case_id"),
    [
        ("pos_debit", "seed-pos-debit"),
        ("atm", "seed-atm"),
        ("foreign_initiated", "seed-foreign-initiated"),
        ("puerto_rico", "seed-puerto-rico"),
        ("new_account", "seed-new-account"),
        ("notice_on_day_60", "seed-notice-day-60"),
        ("notice_on_day_61", "seed-notice-day-61"),
    ],
)
def test_the_seeded_scenarios_map_to_their_deadlines(
    scenario: str,
    case_id: str,
    base_url: str,
    token: str,
    bank: Bank,
    computed_from: list[dict[str, Any]],
) -> None:
    result = limits(base_url, token, scenario)

    facts = {name: None for name in LATER_DATES} | HAND_COUNTED[case_id]["arguments"]
    (arguments,) = computed_from
    assert {
        name: value.isoformat() if isinstance(value, date) else value
        for name, value in arguments.items()
    } == facts

    expected = HAND_COUNTED[case_id]["expected"]
    assert result["notice_timely"] is expected["notice_timely"]
    assert {
        row["duty"]: [row["due_on"], row["paragraph_id"]] for row in result["deadlines"]
    } == expected["deadlines"]


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("country", "in_state"),
    [
        *((code, True) for code in ("USA", "PRI", "GUM", "VIR", "ASM", "MNP", "UMI")),
        ("CAN", False),
    ],
)
def test_the_territories_count_as_states(
    country: str,
    in_state: bool,
    base_url: str,
    token: str,
    bank: Bank,
    computed_from: list[dict[str, Any]],
) -> None:
    bank.answers["/v1/account_activity"] = activity_with(merchant_country=country)
    limits(base_url, token, "atm")
    assert computed_from[0]["initiated_in_state"] is in_state


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("posted_on", "sent_on"),
    [
        ("2026-05-01", date(2026, 6, 1)),
        ("2026-05-31", date(2026, 6, 1)),
        ("2025-12-31", None),
        ("2027-01-04", None),
    ],
    ids=["first-day", "last-day", "in-no-period", "after-the-last-statement"],
)
def test_the_statement_is_the_one_whose_period_holds_the_transaction(
    posted_on: str,
    sent_on: date | None,
    base_url: str,
    token: str,
    bank: Bank,
    computed_from: list[dict[str, Any]],
) -> None:
    bank.answers["/v1/account_activity"] = activity_with(posted_on=posted_on)
    limits(base_url, token, "atm")
    assert computed_from[0]["statement_sent_on"] == sent_on


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("posted_on", "channel"),
    [("2026-05-04", "deposit"), ("2026-01-02", "card")],
    ids=["later-deposit", "earlier-card-entry"],
)
def test_the_first_deposit_is_the_earliest(
    posted_on: str,
    channel: str,
    base_url: str,
    token: str,
    bank: Bank,
    computed_from: list[dict[str, Any]],
) -> None:
    added = {
        "token": str(uuid.uuid4()),
        "date": posted_on,
        "amount": 100,
        "descriptor": channel.upper(),
        "channel": channel,
        "merchant_country": None,
    }
    bank.answers["/v1/account_activity"] = activity_with(added)
    limits(base_url, token, "atm")
    assert computed_from[0]["first_deposit_on"] == date(2026, 1, 5)


NEW_ACCOUNT = DISPUTES["new_account"]


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("added", "first_deposit_on", "new_account"),
    [
        ({"channel": "atm", "amount": 50000}, date(2026, 9, 1), True),
        ({"channel": "ach", "amount": 50000}, date(2026, 9, 1), True),
        ({"channel": "deposit", "amount": 1}, date(2026, 9, 1), True),
        ({"channel": "card", "amount": 500}, date(2026, 10, 20), False),
        (
            {
                "channel": "management_operation",
                "descriptor": "PROVISIONAL CREDIT",
                "merchant_country": None,
                "amount": 50000,
            },
            date(2026, 10, 20),
            False,
        ),
        (None, date(2026, 10, 20), False),
    ],
    ids=[
        "atm-credit",
        "ach-credit",
        "one-cent-deposit",
        "card-credit",
        "provisional-credit",
        "debits-only",
    ],
)
def test_the_first_deposit_is_the_first_credit_on_a_deposit_channel(
    added: dict[str, Any] | None,
    first_deposit_on: date,
    new_account: bool,
    base_url: str,
    token: str,
    bank: Bank,
    computed_from: list[dict[str, Any]],
) -> None:
    """The new account's branch deposit is moved after its disputed ATM withdrawal of
    2026-09-15, so only an earlier credit opens the new-account periods."""
    listed = [
        entry(transaction | {"posted_on": "2026-10-20"})
        if transaction["channel"] == "deposit"
        else entry(transaction)
        for transaction in SEED["transactions"]
        if transaction["account_id"] == NEW_ACCOUNT["account_id"]
    ]
    if added is not None:
        listed.append(
            {
                "token": str(uuid.uuid4()),
                "date": "2026-09-01",
                "descriptor": added["channel"].upper(),
                "merchant_country": "USA",
                **added,
            }
        )
    bank.answers["/v1/account_activity"] = JSONResponse({"data": listed})

    result = limits(base_url, token, "new_account")

    assert computed_from[0]["first_deposit_on"] == first_deposit_on
    paragraphs = {row["duty"]: row["paragraph_id"] for row in result["deadlines"]}
    assert paragraphs["determine_error"] == (
        "1005.11(c)(3)(i)" if new_account else "1005.11(c)(1)"
    )
    assert paragraphs["complete_investigation"] == (
        "1005.11(c)(3)(ii)" if new_account else "1005.11(c)(2)"
    )


@pytest.fixture
def another_atm_dispute(
    bank_records: None, superuser: DatabaseSettings
) -> Iterator[str]:
    """A second dispute on ATM's account, of another of its transactions."""
    dispute_id = str(uuid.uuid4())
    transaction_id = next(
        transaction["transaction_id"]
        for transaction in SEED["transactions"]
        if transaction["account_id"] == ATM["account_id"]
        and transaction["transaction_id"] != ATM["transaction_id"]
    )
    with connect(superuser) as connection:
        connection.execute(
            "INSERT INTO bank.disputes"
            " (dispute_id, account_id, transaction_id, amount, notice_received_on)"
            " VALUES (%s, %s, %s, 100, '2026-05-20')",
            [dispute_id, ATM["account_id"], transaction_id],
        )
    yield dispute_id
    with connect(superuser) as connection:
        connection.execute(
            "DELETE FROM bank.ledger_entries WHERE dispute_id = %s", [dispute_id]
        )
        connection.execute(
            "DELETE FROM bank.disputes WHERE dispute_id = %s", [dispute_id]
        )


@pytest.fixture
def credited(
    bank_records: None, superuser: DatabaseSettings
) -> Iterator[Callable[..., None]]:
    """Writes, past row security, an action on PREPARER's case of the ATM dispute whose
    payload credits the given dispute, and the bank's entry for it on the given day."""

    def add(dispute_id: str, effective_on: date) -> None:
        action_id = uuid.uuid4()
        payload = ATM_CREDIT | {"dispute_id": dispute_id}
        with connect(superuser) as connection:
            connection.execute(
                "INSERT INTO app.actions (action_id, case_id, preparer_oid, payload)"
                " VALUES (%s, %s, %s, %s)",
                [action_id, DISPUTE_CASES["atm"], PREPARER, Jsonb(payload)],
            )
            connection.execute(
                "INSERT INTO bank.ledger_entries (idempotency_key, account_id,"
                " dispute_id, event_type, amount, effective_on)"
                " VALUES (%s, %s, %s, 'PROVISIONAL_CREDIT', %s, %s)",
                [action_id, ATM["account_id"], dispute_id, ATM["amount"], effective_on],
            )

    yield add
    with connect(superuser) as connection:
        connection.execute("TRUNCATE bank.ledger_entries, app.approvals, app.actions")


@pytest.mark.usefixtures("server")
def test_without_a_credit_the_credit_date_is_none(
    base_url: str, token: str, bank: Bank, computed_from: list[dict[str, Any]]
) -> None:
    limits(base_url, token, "atm")
    assert computed_from[0]["provisionally_credited_on"] is None


@pytest.mark.usefixtures("server")
def test_the_credit_date_is_the_banks_entry_for_the_dispute(
    base_url: str,
    token: str,
    bank: Bank,
    credited: Callable[..., None],
    computed_from: list[dict[str, Any]],
) -> None:
    credited(ATM["dispute_id"], date(2026, 5, 26))
    limits(base_url, token, "atm")
    assert computed_from[0]["provisionally_credited_on"] == date(2026, 5, 26)


@pytest.mark.usefixtures("server")
def test_a_credit_for_another_dispute_of_the_account_is_not_taken(
    base_url: str,
    token: str,
    bank: Bank,
    another_atm_dispute: str,
    credited: Callable[..., None],
    computed_from: list[dict[str, Any]],
) -> None:
    credited(another_atm_dispute, date(2026, 5, 26))
    limits(base_url, token, "atm")
    assert computed_from[0]["provisionally_credited_on"] is None


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("channel", "pos_debit_card"),
    [("card", True), ("atm", False), ("ach", False), ("deposit", False)],
)
def test_only_a_card_entry_is_a_point_of_sale_debit_card_transfer(
    channel: str,
    pos_debit_card: bool,
    base_url: str,
    token: str,
    bank: Bank,
    computed_from: list[dict[str, Any]],
) -> None:
    bank.answers["/v1/account_activity"] = activity_with(channel=channel)
    limits(base_url, token, "atm")
    assert computed_from[0]["pos_debit_card"] is pos_debit_card


def test_the_lifespans_bank_client_has_a_ten_second_limit(base_url: str) -> None:
    async def bank_timeout() -> httpx.Timeout:
        async with mcp_server.lifespan(FastMCP("timeout")) as resources:
            bank: httpx.AsyncClient = resources["bank"]
            return bank.timeout

    assert asyncio.run(bank_timeout()) == httpx.Timeout(10)


@pytest.mark.usefixtures("server")
def test_an_existing_customer_has_no_new_account_periods(
    base_url: str, token: str, bank: Bank
) -> None:
    result = limits(base_url, token, "new_account", existing_customer=True)
    paragraphs = {row["duty"]: row["paragraph_id"] for row in result["deadlines"]}
    assert paragraphs == {
        "notice_of_error": "1005.11(b)(1)(i)",
        "determine_error": "1005.11(c)(1)",
        "provisional_credit": "1005.11(c)(2)(i)",
        "complete_investigation": "1005.11(c)(2)",
    }


@pytest.mark.usefixtures("server")
def test_a_credit_card_account_is_refused(
    base_url: str, token: str, bank: Bank
) -> None:
    answer = limits_refusal(base_url, token, "billing_error")
    assert answer == "Regulation E does not cover a credit card account"


@pytest.mark.usefixtures("server")
def test_a_transaction_without_a_country_is_refused(
    base_url: str, token: str, bank: Bank
) -> None:
    bank.answers["/v1/account_activity"] = activity_with(merchant_country=None)
    answer = limits_refusal(base_url, token, "atm")
    assert answer == "the bank holds no country for this transaction"


@pytest.mark.usefixtures("server")
def test_activity_without_the_disputed_transaction_is_unavailable(
    base_url: str, token: str, bank: Bank
) -> None:
    listed = [
        entry(transaction)
        for transaction in SEED["transactions"]
        if transaction["account_id"] == ATM["account_id"]
        and transaction["transaction_id"] != ATM["transaction_id"]
    ]
    bank.answers["/v1/account_activity"] = JSONResponse({"data": listed})
    assert limits_refusal(base_url, token, "atm") == "the bank is unavailable"


@pytest.mark.usefixtures("server")
def test_a_plain_date_reaches_the_deadline_rule(
    base_url: str, token: str, bank: Bank, computed_from: list[dict[str, Any]]
) -> None:
    given = dict(zip(CALLERS_DATES, ("2026-05-27", "2026-05-28"), strict=True))
    limits(base_url, token, "atm", written_confirmation_required=True, **given)
    (arguments,) = computed_from
    assert arguments["written_confirmation_required"] is True
    for name, text in given.items():
        assert type(arguments[name]) is date
        assert arguments[name].isoformat() == text


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("name", "value"),
    [
        # A Unix time of 2026-05-27, which a strict date takes by itself.
        *((name, "1779840000") for name in CALLERS_DATES),
        ("provisionally_credited_on", "2026-05-27"),
        ("error_found_on", 1779840000),
        ("error_found_on", "20260527"),
        ("error_found_on", "2026-W22-3"),
        ("error_found_on", "٢٠٢٦-05-27"),
        ("error_found_on", "2026-05-27T00:00:00"),
        ("error_found_on", "2026-02-30"),
        ("written_confirmation_required", "true"),
        ("written_confirmation_required", 1),
        ("existing_customer", "true"),
        ("existing_customer", 1),
        ("account_id", ATM["account_id"]),
    ],
)
def test_deadline_arguments_are_strict(
    name: str,
    value: Any,
    base_url: str,
    token: str,
    bank: Bank,
    computed_from: list[dict[str, Any]],
) -> None:
    answer = limits_refusal(base_url, token, "atm", **{name: value})
    assert "1 validation error" in answer
    assert name in answer
    assert bank.requests == computed_from == []


@pytest.mark.usefixtures("server")
def test_a_refusal_of_the_deadline_rule_is_passed_on(
    base_url: str, token: str, bank: Bank
) -> None:
    answer = limits_refusal(base_url, token, "atm", error_found_on="2026-05-19")
    assert answer == "2026-05-19 is before the notice of error, received 2026-05-20"


@pytest.mark.usefixtures("server")
def test_rows_name_their_path(
    base_url: str, token: str, bank: Bank, credited: Callable[..., None]
) -> None:
    credited(ATM["dispute_id"], date(2026, 6, 4))
    result = limits(
        base_url,
        token,
        "atm",
        written_confirmation_required=True,
        investigation_completed_on="2026-06-10",
        error_found_on="2026-06-10",
    )
    assert {row["duty"]: row["applies"] for row in result["deadlines"]} == {
        "notice_of_error": "always",
        "written_confirmation": "always",
        "determine_error": "to_finish_in_time",
        "provisional_credit": "if_more_time_is_taken",
        "complete_investigation": "if_more_time_is_taken",
        "inform_of_provisional_credit": "if_more_time_is_taken",
        "report_results": "always",
        "correct_error": "always",
    }
    assert {
        row["duty"]: row["not_required_if"]
        for row in result["deadlines"]
        if row["not_required_if"]
    } == {"provisional_credit": ["1005.11(c)(2)(i)(A)", "1005.11(c)(2)(i)(B)"]}


POST_PATH = "/v1/management_operations"
ATM_CREDIT = {
    "kind": "provisional_credit",
    "account_id": ATM["account_id"],
    "dispute_id": ATM["dispute_id"],
    "amount": ATM["amount"],
}
ANOTHER_ACCOUNT = next(
    account["account_id"]
    for account in SEED["accounts"]
    if account["account_id"] != ATM["account_id"]
)
UNPOSTABLE = "the approved payload cannot be posted"
UNKNOWN = "the outcome is unknown; call again with the same action"


@pytest.fixture
def approver(token_for: Token) -> str:
    """The approver who may post the actions on OTHER's approved case."""
    return token_for(PREPARER, "approver")


@pytest.fixture
def approved(
    bank_records: None,
    superuser: DatabaseSettings,
    switch: Callable[[bool | None], None],
) -> Iterator[Callable[..., str]]:
    """Writes an action on OTHER's approved case of the ATM dispute, past row
    security, with an approval of the given decision or none; writes are switched
    on."""

    def add(payload: Any = ATM_CREDIT, decision: str | None = "approve") -> str:
        action_id = str(uuid.uuid4())
        with connect(superuser) as connection:
            connection.execute(
                "INSERT INTO app.actions (action_id, case_id, preparer_oid, payload)"
                " VALUES (%s, %s, %s, %s)",
                [action_id, OTHERS_DISPUTE_CASE, OTHER, Jsonb(payload)],
            )
            if decision is not None:
                connection.execute(
                    "INSERT INTO app.approvals (action_id, idempotency_key,"
                    " approver_oid, preparer_oid, decision)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    [action_id, action_id, PREPARER, OTHER, decision],
                )
        return action_id

    switch(True)
    yield add
    with connect(superuser) as connection:
        connection.execute("TRUNCATE bank.ledger_entries, app.approvals, app.actions")


def ledger(superuser: DatabaseSettings) -> list[tuple[Any, ...]]:
    with connect(superuser) as connection:
        return connection.execute(
            "SELECT idempotency_key::text, account_id::text, dispute_id::text, amount"
            " FROM bank.ledger_entries"
        ).fetchall()


def post_events(superuser: DatabaseSettings) -> list[tuple[Any, ...]]:
    with connect(superuser) as connection:
        return connection.execute(
            "SELECT case_id::text, action_id::text, outcome FROM app.audit_events"
            " ORDER BY occurred_at"
        ).fetchall()


@pytest.mark.usefixtures("server")
def test_the_switch_off_denies_post_action(
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    switch: Callable[[bool | None], None],
    bank: Bank,
) -> None:
    action_id = approved()
    switch(False)
    assert refusal(base_url, approver, "post_action", action_id=action_id) == (
        "not allowed"
    )
    assert bank.requests == []
    switch(True)
    assert structured(base_url, approver, "post_action", action_id=action_id)


@pytest.mark.usefixtures("server")
def test_a_missing_switch_row_denies_post_action(
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    switch: Callable[[bool | None], None],
    bank: Bank,
) -> None:
    action_id = approved()
    switch(None)
    assert refusal(base_url, approver, "post_action", action_id=action_id) == (
        "not allowed"
    )
    assert bank.requests == []
    switch(True)
    assert structured(base_url, approver, "post_action", action_id=action_id)


@pytest.fixture
def case_status(superuser: DatabaseSettings) -> Iterator[Callable[[str], None]]:
    """Moves OTHER's approved case of the ATM dispute to another status until the
    test ends."""

    def move(status: str) -> None:
        with connect(superuser) as connection:
            connection.execute(
                "UPDATE app.cases SET status = %s WHERE case_id = %s",
                [status, OTHERS_DISPUTE_CASE],
            )

    yield move
    move("approved")


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    "status", ["awaiting_approval", "returned", "rejected", "executed", "closed"]
)
def test_a_case_not_in_approved_denies_post_action(
    status: str,
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    case_status: Callable[[str], None],
    bank: Bank,
    superuser: DatabaseSettings,
) -> None:
    action_id = approved()
    case_status(status)
    assert refusal(base_url, approver, "post_action", action_id=action_id) == (
        "not allowed"
    )
    assert bank.requests == []
    assert post_events(superuser) == [(OTHERS_DISPUTE_CASE, action_id, "denied")]


@pytest.mark.usefixtures("server")
def test_the_cases_preparer_is_denied_post_action(
    base_url: str,
    token_for: Token,
    approved: Callable[..., str],
    bank: Bank,
    superuser: DatabaseSettings,
) -> None:
    action_id = approved()
    preparer = token_for(OTHER, "preparer", "approver")
    answer = refusal(base_url, preparer, "post_action", action_id=action_id)
    assert answer == "not allowed"
    assert bank.requests == []
    assert post_events(superuser) == [(OTHERS_DISPUTE_CASE, action_id, "denied")]


@pytest.mark.usefixtures("server")
def test_a_missing_action_is_no_such_case(
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
    asked: list[str],
) -> None:
    approved()
    answer = refusal(base_url, approver, "post_action", action_id=str(uuid.uuid4()))
    assert answer == "no such case"
    assert asked == bank.requests == []


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize("decision", [None, "return", "reject"])
def test_an_unapproved_action_is_not_posted(
    decision: str | None,
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
) -> None:
    approved()
    action_id = approved(decision=decision)
    answer = refusal(base_url, approver, "post_action", action_id=action_id)
    assert answer == "the action is not approved"
    assert bank.requests == []


@pytest.mark.usefixtures("server")
def test_an_approved_cent_is_posted(
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
    superuser: DatabaseSettings,
) -> None:
    action_id = approved(ATM_CREDIT | {"amount": 1})
    posted = structured(base_url, approver, "post_action", action_id=action_id)
    assert posted["amount"] == 1
    assert ledger(superuser) == [(action_id, ATM["account_id"], ATM["dispute_id"], 1)]


@pytest.mark.usefixtures("server")
def test_the_largest_bigint_amount_is_posted(
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
    superuser: DatabaseSettings,
) -> None:
    action_id = approved(ATM_CREDIT | {"amount": 2**63 - 1})
    posted = structured(base_url, approver, "post_action", action_id=action_id)
    assert posted["amount"] == 2**63 - 1
    assert ledger(superuser) == [
        (action_id, ATM["account_id"], ATM["dispute_id"], 2**63 - 1)
    ]


@pytest.mark.usefixtures("server")
def test_the_answer_is_the_banks_entry(
    base_url: str, approver: str, approved: Callable[..., str], bank: Bank
) -> None:
    posted_at = datetime(2026, 6, 1, 14, tzinfo=UTC)
    entry = mockbank.ManagementOperation(
        token=uuid.uuid4(),
        financial_account_token=ATM["account_id"],
        settled_amount=ATM["amount"] + 1,
        events=[
            mockbank.ManagementOperationEvent(
                token=uuid.uuid4(),
                type="PROVISIONAL_CREDIT",
                amount=ATM["amount"] + 1,
                effective_date=posted_at.date(),
                created=posted_at,
            )
        ],
        external_resource=mockbank.ExternalResource(
            external_resource_token=uuid.uuid4()
        ),
        created=posted_at,
        updated=posted_at,
    )
    bank.answers[POST_PATH] = JSONResponse(entry.model_dump(mode="json"))
    action_id = approved()
    assert structured(base_url, approver, "post_action", action_id=action_id) == {
        "token": str(entry.token),
        "amount": entry.settled_amount,
        "effective_date": "2026-06-01",
        "dispute_id": str(entry.external_resource.external_resource_token),
    }


def bank_entry(*effective_dates: date) -> mockbank.ManagementOperation:
    """A bank entry for the ATM credit with one event on each date."""
    posted_at = datetime(2026, 6, 1, 14, tzinfo=UTC)
    return mockbank.ManagementOperation(
        token=uuid.uuid4(),
        financial_account_token=ATM["account_id"],
        settled_amount=ATM["amount"],
        events=[
            mockbank.ManagementOperationEvent(
                token=uuid.uuid4(),
                type="PROVISIONAL_CREDIT",
                amount=ATM["amount"],
                effective_date=effective_date,
                created=posted_at,
            )
            for effective_date in effective_dates
        ],
        external_resource=mockbank.ExternalResource(
            external_resource_token=ATM["dispute_id"]
        ),
        created=posted_at,
        updated=posted_at,
    )


@pytest.mark.usefixtures("server")
def test_an_answer_without_an_event_is_unknown(
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
    superuser: DatabaseSettings,
) -> None:
    bank.answers[POST_PATH] = JSONResponse(bank_entry().model_dump(mode="json"))
    action_id = approved()
    assert refusal(base_url, approver, "post_action", action_id=action_id) == UNKNOWN
    assert [outcome for *_, outcome in post_events(superuser)] == [
        "allowed",
        "unknown",
    ]


@pytest.mark.usefixtures("server")
def test_the_answer_is_dated_by_the_first_event(
    base_url: str, approver: str, approved: Callable[..., str], bank: Bank
) -> None:
    entry = bank_entry(date(2026, 6, 1), date(2026, 6, 2))
    bank.answers[POST_PATH] = JSONResponse(entry.model_dump(mode="json"))
    action_id = approved()
    posted = structured(base_url, approver, "post_action", action_id=action_id)
    assert posted["effective_date"] == "2026-06-01"


@pytest.mark.usefixtures("server")
def test_a_repeated_post_answers_the_first_entry(
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
    superuser: DatabaseSettings,
) -> None:
    action_id = approved()
    first = structured(base_url, approver, "post_action", action_id=action_id)
    assert first["token"] == action_id
    assert first["amount"] == ATM["amount"]
    assert first["dispute_id"] == ATM["dispute_id"]
    assert structured(base_url, approver, "post_action", action_id=action_id) == first
    assert ledger(superuser) == [
        (action_id, ATM["account_id"], ATM["dispute_id"], ATM["amount"])
    ]
    assert post_events(superuser) == [
        (OTHERS_DISPUTE_CASE, action_id, outcome)
        for outcome in ("allowed", "succeeded") * 2
    ]


def committed_then_silent(bank: ASGIApp) -> ASGIApp:
    """The bank posts and commits, and its answer never arrives."""

    async def answer(scope: Scope, receive: Receive, send: Send) -> None:
        async def lost(message: Any) -> None:
            pass

        await bank(scope, receive, lost)
        await asyncio.sleep(3)

    return answer


@pytest.mark.parametrize(
    "answer",
    [
        None,
        Response(status_code=500),
        Response(status_code=307, headers={"Location": "/"}),
        JSONResponse({"detail": "one provisional credit per dispute"}, 201),
        JSONResponse({"token": ATM["dispute_id"]}),
        Response("not json", status_code=400),
    ],
    ids=[
        "time-out-after-the-commit",
        "500",
        "another-status",
        "another-status-with-a-text",
        "another-model",
        "400-unreadable",
    ],
)
def test_a_lost_answer_is_answered_by_the_next_call(
    answer: ASGIApp | None,
    listener: socket.socket,
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
    superuser: DatabaseSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    action_id = approved()
    bank.answers[POST_PATH] = answer or committed_then_silent(bank.app)
    monkeypatch.setattr(mcp_server, "BANK_TIMEOUT_SECONDS", 0.5)
    with serving(listener):
        lost = refusal(
            base_url, approver, "post_action", timeout=2, action_id=action_id
        )
        assert lost == UNKNOWN
        deadline = time.monotonic() + 5
        while answer is None and not ledger(superuser):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        bank.answers.clear()
        result = structured(base_url, approver, "post_action", action_id=action_id)
    assert result["token"] == action_id
    assert len(ledger(superuser)) == 1
    assert [outcome for *_, outcome in post_events(superuser)] == [
        "allowed",
        "unknown",
        "allowed",
        "succeeded",
    ]


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (
            Response(status_code=404),
            "the bank holds no approved action with this payload",
        ),
        (
            JSONResponse({"detail": "one provisional credit per dispute"}, 400),
            "the dispute already has a provisional credit",
        ),
        (JSONResponse({"detail": [{"type": "uuid_parsing"}]}, 400), REFUSED),
        (Response(status_code=401), REFUSED),
        (
            JSONResponse({"detail": "the token was posted with other fields"}, 422),
            "this action was posted with other fields",
        ),
    ],
    ids=["404", "400-text", "400-list", "401", "422"],
)
def test_each_bank_refusal_is_named(
    answer: Response,
    text: str,
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bank.answers[POST_PATH] = answer
    action_id = approved()
    assert refusal(base_url, approver, "post_action", action_id=action_id) == text
    assert logged(caplog) == ([(answer.status_code,)] if text == REFUSED else [])
    assert [outcome for *_, outcome in post_events(superuser)] == [
        "allowed",
        "failed",
    ]


@pytest.mark.usefixtures("server")
def test_the_banks_own_refusals_are_named(
    base_url: str, approver: str, approved: Callable[..., str], bank: Bank
) -> None:
    elsewhere = approved(ATM_CREDIT | {"account_id": ANOTHER_ACCOUNT})
    assert refusal(base_url, approver, "post_action", action_id=elsewhere) == (
        "the bank holds no approved action with this payload"
    )
    assert structured(base_url, approver, "post_action", action_id=approved())
    assert refusal(base_url, approver, "post_action", action_id=approved()) == (
        "the dispute already has a provisional credit"
    )


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize(
    "payload",
    [
        ATM_CREDIT | {"kind": "fee_reversal"},
        ATM_CREDIT | {"amount": str(ATM["amount"])},
        ATM_CREDIT | {"amount": 0},
        ATM_CREDIT | {"amount": 2**63},
        ATM_CREDIT | {"memo": "extra"},
        {key: value for key, value in ATM_CREDIT.items() if key != "account_id"},
        # UUIDs are ordered: one dispute sorts above the case's, one below.
        ATM_CREDIT | {"dispute_id": DISPUTES["billing_error"]["dispute_id"]},
        ATM_CREDIT | {"dispute_id": DISPUTES["pos_debit"]["dispute_id"]},
    ],
    ids=[
        "another-kind",
        "amount-as-text",
        "zero-amount",
        "amount-past-bigint",
        "extra-key",
        "no-account",
        "another-dispute",
        "a-dispute-sorting-below",
    ],
)
def test_an_unfit_payload_is_not_posted(
    payload: dict[str, Any],
    base_url: str,
    approver: str,
    approved: Callable[..., str],
    bank: Bank,
) -> None:
    action_id = approved(payload)
    assert refusal(base_url, approver, "post_action", action_id=action_id) == (
        UNPOSTABLE
    )
    assert bank.requests == []
