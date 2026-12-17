"""The mock bank: an issuer's records served in the shape of Lithic's API, and its
one write, the provisional credit of an approved action.

Every route requires the key the MCP server holds. The write runs in one
transaction as bank_rw, whose policies show it only approved actions and let a
ledger row in only for an approved action with exactly that action's payload,
so the database refuses any other post for any statement sent as bank_rw.
"""

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid5

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from psycopg import AsyncConnection
from psycopg.rows import DictRow
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from dispute_casework.database import BANK_POOL_SIZE, DatabaseSettings, role_pool

BANK_API_KEY_MIN_LENGTH = 32
# A management operation's event gets its own token, derived from the
# operation's, so it is distinct from it and the same on every replay.
EVENT_TOKEN_NAMESPACE = UUID("0ef67dce-d531-4101-a889-529a0a551127")

ACCOUNT = (
    "SELECT account_id AS token, kind, holder_name, opened_on"
    " FROM bank.accounts WHERE account_id = %s"
)
STATEMENTS = (
    "SELECT statement_id AS token, account_id AS financial_account_token,"
    " period_start AS statement_start_date, period_end AS statement_end_date, sent_on"
    " FROM bank.statements WHERE account_id = %s ORDER BY period_end DESC"
)
ACTIVITY = (
    "SELECT transaction_id AS token, posted_on AS date, amount, descriptor, channel,"
    " merchant_country FROM bank.transactions WHERE account_id = %(account)s"
    " UNION ALL"
    " SELECT idempotency_key, effective_on, amount, 'PROVISIONAL CREDIT',"
    " 'management_operation', NULL FROM bank.ledger_entries"
    " WHERE account_id = %(account)s"
    " ORDER BY date DESC, token"
)
DISPUTE = (
    "SELECT d.dispute_id AS token, d.account_id AS account_token,"
    " d.transaction_id AS transaction_token, d.amount, d.notice_received_on,"
    " coalesce(sum(l.amount), 0) AS provisional"
    " FROM bank.disputes d LEFT JOIN bank.ledger_entries l USING (dispute_id)"
    " WHERE d.dispute_id = %s GROUP BY d.dispute_id"
)
APPROVED_DISPUTE = (
    "SELECT (payload->>'dispute_id')::uuid AS dispute_id FROM app.actions"
    " WHERE action_id = %s AND pg_input_is_valid(payload->>'dispute_id', 'uuid')"
)
ENTRY_COLUMNS = (
    "idempotency_key AS token, account_id AS financial_account_token,"
    " dispute_id AS dispute_token, event_type, amount, effective_on AS effective_date,"
    " created_at AS created"
)
POST = (
    "INSERT INTO bank.ledger_entries"
    " (idempotency_key, account_id, dispute_id, event_type, amount)"
    " VALUES (%(token)s, %(account)s, %(dispute)s, 'PROVISIONAL_CREDIT', %(amount)s)"
    f" ON CONFLICT DO NOTHING RETURNING {ENTRY_COLUMNS}"
)
POSTED = f"SELECT {ENTRY_COLUMNS} FROM bank.ledger_entries WHERE idempotency_key = %s"
TOKEN_LOCK = "SELECT pg_advisory_xact_lock(%s)"


class BankSettings(BaseSettings):
    """BANK_API_KEY, the key the MCP server sends, from the environment."""

    model_config = SettingsConfigDict(frozen=True, hide_input_in_errors=True)

    bank_api_key: SecretStr = Field(min_length=BANK_API_KEY_MIN_LENGTH)


class Account(BaseModel):
    token: UUID
    kind: str
    holder_name: str
    opened_on: date


class Statement(BaseModel):
    token: UUID
    financial_account_token: UUID
    statement_start_date: date
    statement_end_date: date
    sent_on: date


class Activity(BaseModel):
    token: UUID
    date: date
    amount: int
    descriptor: str
    channel: str
    merchant_country: str | None


class CardholderAmounts(BaseModel):
    provisional: int


class DisputeAmounts(BaseModel):
    cardholder: CardholderAmounts


class DisputedTransaction(BaseModel):
    token: UUID


class Dispute(BaseModel):
    token: UUID
    account_token: UUID
    transaction: DisputedTransaction
    amount: int
    notice_received_on: date
    amounts: DisputeAmounts


class StatementList(BaseModel):
    data: list[Statement]


class ActivityList(BaseModel):
    data: list[Activity]


class ManagementOperationRequest(BaseModel):
    """Lithic's request, less effective_date: the bank sets the posting date."""

    model_config = ConfigDict(extra="forbid")

    token: UUID
    category: Literal["MANAGEMENT_DISPUTE"]
    event_type: Literal["PROVISIONAL_CREDIT"]
    direction: Literal["CREDIT"]
    financial_account_token: UUID
    amount: int = Field(ge=1, strict=True)


class ManagementOperationEvent(BaseModel):
    token: UUID
    type: Literal["PROVISIONAL_CREDIT"]
    amount: int
    result: Literal["APPROVED"] = "APPROVED"
    detailed_results: list[Literal["APPROVED"]] = ["APPROVED"]
    memo: Literal["PROVISIONAL CREDIT"] = "PROVISIONAL CREDIT"
    effective_date: date
    created: datetime


class ExternalResource(BaseModel):
    external_resource_type: Literal["DISPUTE"] = "DISPUTE"
    external_resource_token: UUID


class ManagementOperation(BaseModel):
    """Lithic's management_operation_transaction (API version 2026-07-01).

    A provisional credit posts in one transaction and has no pending phase, so
    it is SETTLED with its whole amount settled. The bank's amounts are US
    dollar cents.
    """

    token: UUID
    family: Literal["MANAGEMENT_OPERATION"] = "MANAGEMENT_OPERATION"
    category: Literal["MANAGEMENT_DISPUTE"] = "MANAGEMENT_DISPUTE"
    direction: Literal["CREDIT"] = "CREDIT"
    status: Literal["SETTLED"] = "SETTLED"
    result: Literal["APPROVED"] = "APPROVED"
    currency: Literal["USD"] = "USD"
    financial_account_token: UUID
    settled_amount: int
    pending_amount: Literal[0] = 0
    events: list[ManagementOperationEvent]
    external_resource: ExternalResource
    transaction_series: None = None
    created: datetime
    updated: datetime


Connection = AsyncConnection[DictRow]


def create_app() -> FastAPI:
    expected = BankSettings().bank_api_key.get_secret_value().encode()
    pool = role_pool(DatabaseSettings(), "bank_rw", BANK_POOL_SIZE)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with pool:
            yield

    def require_key(
        key: Annotated[str, Security(APIKeyHeader(name="Authorization"))],
    ) -> None:
        if not secrets.compare_digest(key.encode(), expected):
            raise HTTPException(status_code=401, headers={"WWW-Authenticate": "APIKey"})

    async def connection() -> AsyncIterator[Connection]:
        async with pool.connection() as connection, connection.transaction():
            yield connection

    # Function scope ends the transaction before the response is sent, so an
    # answer is never given for a write that fails to commit.
    Database = Annotated[Connection, Depends(connection, scope="function")]

    async def one(database: Connection, query: str, *parameters: Any) -> DictRow:
        row = await (await database.execute(query, parameters)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        return row

    app = FastAPI(
        dependencies=[Depends(require_key)], openapi_url=None, lifespan=lifespan
    )

    # Lithic answers a malformed request with 400. The rejected input is left
    # out: it is the caller's own, and a NaN in it cannot be written as JSON.
    @app.exception_handler(RequestValidationError)
    async def bad_request(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        errors = [
            {key: value for key, value in each.items() if key not in ("input", "ctx")}
            for each in error.errors()
        ]
        return JSONResponse(status_code=400, content={"detail": errors})

    @app.get("/v1/financial_accounts/{financial_account_token}")
    async def account(financial_account_token: UUID, database: Database) -> Account:
        return Account.model_validate(
            await one(database, ACCOUNT, financial_account_token)
        )

    @app.get("/v1/financial_accounts/{financial_account_token}/statements")
    async def statements(
        financial_account_token: UUID, database: Database
    ) -> StatementList:
        await one(database, ACCOUNT, financial_account_token)
        rows = await (
            await database.execute(STATEMENTS, (financial_account_token,))
        ).fetchall()
        return StatementList(data=[Statement.model_validate(row) for row in rows])

    @app.get("/v1/account_activity")
    async def account_activity(
        financial_account_token: UUID, database: Database
    ) -> ActivityList:
        await one(database, ACCOUNT, financial_account_token)
        cursor = await database.execute(ACTIVITY, {"account": financial_account_token})
        rows = await cursor.fetchall()
        return ActivityList(data=[Activity.model_validate(row) for row in rows])

    @app.get("/v2/disputes/{dispute_token}")
    async def dispute(dispute_token: UUID, database: Database) -> Dispute:
        row = await one(database, DISPUTE, dispute_token)
        transaction = {"token": row.pop("transaction_token")}
        provisional = {"cardholder": {"provisional": row.pop("provisional")}}
        return Dispute.model_validate(
            row | {"transaction": transaction, "amounts": provisional}
        )

    @app.post("/v1/management_operations")
    async def post_management_operation(
        operation: ManagementOperationRequest, database: Database
    ) -> ManagementOperation:
        # Posts of one token run one after another, so a post that races
        # another of its token is answered as if it came second.
        token_key = int.from_bytes(operation.token.bytes[:8], signed=True)
        await database.execute(TOKEN_LOCK, (token_key,))
        approved = await one(database, APPROVED_DISPUTE, operation.token)
        posted = await database.execute(POSTED, (operation.token,))
        entry = await posted.fetchone()
        if entry is None:
            try:
                cursor = await database.execute(
                    POST,
                    {
                        "token": operation.token,
                        "account": operation.financial_account_token,
                        "dispute": approved["dispute_id"],
                        "amount": operation.amount,
                    },
                )
            except (
                psycopg.errors.InsufficientPrivilege,
                psycopg.errors.ForeignKeyViolation,
            ) as refused:
                # The ledger's policy refused a post that is not the approved
                # payload, or the approved payload names another account's dispute.
                raise HTTPException(status_code=404) from refused
            entry = await cursor.fetchone()
            if entry is None:
                # A statement that took no token lock posted the token since
                # the read above.
                posted = await database.execute(POSTED, (operation.token,))
                entry = await posted.fetchone()
            if entry is None:
                # The insert met another action's credit on the same dispute.
                raise HTTPException(
                    status_code=400, detail="one provisional credit per dispute"
                )
        replayed = (
            entry["financial_account_token"],
            entry["dispute_token"],
            entry["amount"],
        )
        if replayed != (
            operation.financial_account_token,
            approved["dispute_id"],
            operation.amount,
        ):
            # Lithic's answer to a repeated idempotency key with another body.
            raise HTTPException(
                status_code=422, detail="the token was posted with other fields"
            )
        return ManagementOperation.model_validate(
            {
                "token": entry["token"],
                "financial_account_token": entry["financial_account_token"],
                "settled_amount": entry["amount"],
                "events": [
                    {
                        "token": uuid5(EVENT_TOKEN_NAMESPACE, str(entry["token"])),
                        "type": entry["event_type"],
                        "amount": entry["amount"],
                        "effective_date": entry["effective_date"],
                        "created": entry["created"],
                    }
                ],
                "external_resource": {
                    "external_resource_token": entry["dispute_token"]
                },
                "created": entry["created"],
                "updated": entry["created"],
            }
        )

    return app
