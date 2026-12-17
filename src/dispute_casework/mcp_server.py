"""The MCP server: every MCP request needs a token Entra issued for this server; its
protected-resource metadata, which names that tenant and scope, is open. Every tool
call is decided on its case before the tool runs, and recorded."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.dependencies import get_access_token, get_context
from fastmcp.server.http import StarletteWithLifespan
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from grpc.aio import AioRpcError
from psycopg import AsyncConnection
from psycopg.errors import InsufficientPrivilege
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool
from pydantic import AnyHttpUrl, BaseModel, ValidationError

from dispute_casework.authz import (
    PDP_ADDRESS,
    Case,
    allowed_labels,
    authorize,
    pdp_client,
    tier_for,
)
from dispute_casework.database import (
    MCP_APP_POOL_SIZE,
    MCP_TIER_POOL_SIZE,
    TIERS,
    DatabaseSettings,
    role_pool,
)
from dispute_casework.identity import (
    REQUIRED_SCOPE,
    IdentitySettings,
    Principal,
    issuer,
    mcp_token_verifier,
    principal_from,
)
from dispute_casework.mockbank import (
    Account,
    Activity,
    ActivityList,
    BankSettings,
    Dispute,
)

Pool = AsyncConnectionPool[AsyncConnection[DictRow]]

CASE_BY_ID = """
    SELECT case_id, preparer_oid, status,
        COALESCE((SELECT writes_enabled FROM app.system_flags), false) AS writes_enabled
    FROM app.cases
    WHERE case_id = %s
"""
# The query that finds each tool's case; a tool without one is refused.
CASE_QUERIES = {"account_activity": CASE_BY_ID, "citation_lookup": CASE_BY_ID}

RECORD_EVENT = """
    INSERT INTO app.audit_events (case_id, actor_oid, call_id, operation, outcome)
    VALUES (%s, %s, %s, %s, %s)
"""

DISPUTE_OF_CASE = """
    SELECT dispute_id FROM app.cases WHERE case_id = %s AND dispute_id IS NOT NULL
"""

# Row security shows a tier only its labels and the active snapshot.
PARAGRAPH_BY_ID = """
    SELECT paragraph_id, own_text AS text, section, source, legal_status, snapshot,
        corpus_snapshot, procedure_id, procedure_version
    FROM corpus.chunks
    WHERE paragraph_id = %s
"""

BANK_TIMEOUT_SECONDS = 10
BANK_UNAVAILABLE = "the bank is unavailable"

logger = logging.getLogger(__name__)


class McpSettings(BankSettings):
    """MCP_URL, the base URL clients call the server at, and BANK_URL, the bank's,
    beside the bank's key, from the environment."""

    mcp_url: AnyHttpUrl
    bank_url: AnyHttpUrl


class OpenedAccount(BaseModel):
    """The bank's account without its holder's name."""

    token: UUID
    kind: str
    opened_on: date


class AccountActivity(BaseModel):
    account: OpenedAccount
    entries: list[Activity]


class Citation(BaseModel):
    """One paragraph; its ID and corpus_snapshot together identify the text."""

    paragraph_id: str
    text: str
    section: str
    source: str
    legal_status: str
    snapshot: date
    corpus_snapshot: str
    procedure_id: str | None
    procedure_version: str | None


@asynccontextmanager
async def lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    settings, bank_settings = DatabaseSettings(), McpSettings()
    tiers = {tier: role_pool(settings, tier, MCP_TIER_POOL_SIZE) for tier in TIERS}
    async with (
        pdp_client(PDP_ADDRESS) as cerbos,
        role_pool(settings, "app_rw", MCP_APP_POOL_SIZE) as app,
        tiers["tier_public"],
        tiers["tier_full"],
        httpx.AsyncClient(
            base_url=str(bank_settings.bank_url),
            headers={"Authorization": bank_settings.bank_api_key.get_secret_value()},
            timeout=BANK_TIMEOUT_SECONDS,
        ) as bank,
    ):
        yield {"cerbos": cerbos, "app": app, "tiers": tiers, "bank": bank}


def caller() -> Principal:
    token = get_access_token()
    return principal_from(token.claims if token else {})


@asynccontextmanager
async def principal_transaction(
    pool: Pool, principal: Principal
) -> AsyncIterator[AsyncConnection[DictRow]]:
    """One transaction in which row security reads this principal.

    The settings end with the transaction, so none stays on the pooled connection.
    """
    async with pool.connection() as connection, connection.transaction():
        await connection.execute(
            "SELECT set_config('app.oid', %s, true), set_config('app.roles', %s, true)",
            [str(principal.oid), " ".join(sorted(principal.roles))],
        )
        yield connection


async def read_case(
    pool: Pool, principal: Principal, query: str, case_id: object
) -> Case | None:
    """The case as its caller sees it; none for an unseen one or an ID that is no UUID.

    The connection is back in the pool before the policy engine is asked.
    """
    try:
        key = UUID(str(case_id))
    except ValueError:
        return None
    async with principal_transaction(pool, principal) as connection:
        row = await (await connection.execute(query, [key])).fetchone()
    if row is None:
        return None
    return Case(
        str(row["case_id"]), row["preparer_oid"], row["status"], row["writes_enabled"]
    )


async def record_event(
    pool: Pool,
    principal: Principal,
    call_id: UUID,
    operation: str,
    case_id: str,
    outcome: str,
) -> None:
    async with principal_transaction(pool, principal) as connection:
        await connection.execute(
            RECORD_EVENT, [case_id, principal.oid, call_id, operation, outcome]
        )


def log_call(
    principal: Principal | None, operation: str, case_id: object, outcome: str
) -> None:
    """The line for an outcome that no audit event holds."""
    logger.warning(
        "tool call without an audit event: principal=%s operation=%r case=%r"
        " outcome=%r",
        principal.oid if principal else None,
        operation,
        case_id,
        outcome,
    )


class CaseGate(Middleware):
    """Decides each tool call on its case, as its caller, and records it.

    Its refusals are ToolErrors, since a client of the older handshake protocol
    would get any other exception's own text.
    """

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, ToolResult]
    ) -> ToolResult:
        tool = context.message.name
        operation = f"call:{tool}"
        case_id = (context.message.arguments or {}).get("case_id")
        if tool not in CASE_QUERIES:
            log_call(None, operation, case_id, "no case query")
            raise ToolError("not allowed")
        try:
            principal = caller()
        except ValidationError:
            log_call(None, operation, case_id, "no valid principal")
            raise ToolError("the token names no valid principal") from None

        resources = get_context().lifespan_context
        pool: Pool = resources["app"]
        log = partial(log_call, principal, operation, case_id)

        try:
            case = await read_case(pool, principal, CASE_QUERIES[tool], case_id)
            if case is None:
                log("no such case")
                raise ToolError("no such case")
            record = partial(
                record_event, pool, principal, uuid4(), operation, case.case_id
            )
            if not await authorize(resources["cerbos"], principal, operation, case):
                try:
                    await record("denied")
                except InsufficientPrivilege:
                    # A case seen only as a restricted viewer admits no event.
                    log("denied")
                raise ToolError("not allowed")
            await record("allowed")
        except AioRpcError, psycopg.Error:
            log("unanswered")
            raise ToolError("authorization is unavailable") from None

        async def record_or_log(outcome: str) -> None:
            try:
                await record(outcome)
            except psycopg.Error:
                log(outcome)

        try:
            result = await call_next(context)
        except asyncio.CancelledError:
            log("unknown")
            raise
        except Exception:
            await record_or_log("failed")
            raise
        await record_or_log("succeeded")
        return result


async def read_bank[Answer: BaseModel](
    answer: type[Answer], path: str, **parameters: str
) -> Answer:
    bank: httpx.AsyncClient = get_context().lifespan_context["bank"]
    try:
        response = await bank.get(path, params=parameters)
        if response.status_code == 200:
            return answer.model_validate_json(response.content)
    except httpx.RequestError, ValidationError:
        raise ToolError(BANK_UNAVAILABLE) from None
    if response.status_code == 404:
        raise ToolError("the bank has no such record")
    if response.status_code in (400, 401):
        logger.warning("the bank refused a read: status=%s", response.status_code)
        raise ToolError("the bank refused this server's request")
    raise ToolError(BANK_UNAVAILABLE)


async def read_dispute(case_id: UUID) -> Dispute:
    """The bank's record of the one dispute the case is about."""
    pool: Pool = get_context().lifespan_context["app"]
    async with principal_transaction(pool, caller()) as connection:
        row = await (await connection.execute(DISPUTE_OF_CASE, [case_id])).fetchone()
    if row is None:
        raise ToolError("the case names no dispute")
    return await read_bank(Dispute, f"/v2/disputes/{row['dispute_id']}")


async def account_activity(case_id: UUID) -> AccountActivity:
    """The account of the case's dispute and every entry on it, newest first.

    Amounts are US dollar cents; an amount below zero left the account.
    """
    dispute = await read_dispute(case_id)
    account = await read_bank(
        Account, f"/v1/financial_accounts/{dispute.account_token}"
    )
    activity = await read_bank(
        ActivityList,
        "/v1/account_activity",
        financial_account_token=str(dispute.account_token),
    )
    return AccountActivity(
        account=OpenedAccount(
            token=account.token, kind=account.kind, opened_on=account.opened_on
        ),
        entries=activity.data,
    )


async def citation_lookup(case_id: UUID, paragraph_id: str) -> Citation:
    """One paragraph of the regulation, its commentary or a bank procedure, by its ID.

    case_id is the case the paragraph is cited for.
    """
    resources = get_context().lifespan_context
    labels = await allowed_labels(resources["cerbos"], caller())
    pool: Pool = resources["tiers"][tier_for(labels)]
    async with pool.connection() as connection:
        row = await (
            await connection.execute(PARAGRAPH_BY_ID, [paragraph_id])
        ).fetchone()
    if row is None:
        raise ToolError("no such paragraph")
    return Citation(**row)


def create_app() -> StarletteWithLifespan:
    identity = IdentitySettings()
    # A client asks Entra for the scope by this URI; the token's scp has the short name.
    scope_uri = f"api://{identity.mcp_client_id}/{REQUIRED_SCOPE}"
    server = FastMCP(
        "dispute-casework",
        auth=RemoteAuthProvider(
            token_verifier=mcp_token_verifier(identity),
            authorization_servers=[AnyHttpUrl(issuer(identity.identity_tenant_id))],
            base_url=McpSettings().mcp_url,
            scopes_supported=[scope_uri],
            challenge_scopes=[scope_uri],
        ),
        lifespan=lifespan,
        middleware=[CaseGate()],
        tools=[account_activity, citation_lookup],
        strict_input_validation=True,
        mask_error_details=True,
    )
    return server.http_app(stateless_http=True, host_origin_protection=True)
