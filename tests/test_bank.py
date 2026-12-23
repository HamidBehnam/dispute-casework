"""The mock bank: the verified ledger insert, its keys and constraints, the seed,
the pool, and the routes behind the key."""

import asyncio
import json
import logging
import secrets
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from typing import Any

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from dispute_casework import bank_build, bank_seed, mockbank
from dispute_casework.database import (
    ROLE_POOL_SIZES,
    DatabaseSettings,
    connect,
    role_pool,
)

KEY = secrets.token_urlsafe(32)
KEYED = {"Authorization": KEY}
PREPARER = uuid.UUID(int=11)
APPROVER = uuid.UUID(int=12)
SEED: dict[str, Any] = json.loads(bank_seed.SEED_FILE.read_text(encoding="utf-8"))


def scenario(name: str) -> dict[str, Any]:
    disputes: list[dict[str, Any]] = SEED["disputes"]
    return next(d for d in disputes if d["scenario"] == name)


DISPUTE = scenario("pos_debit")
OTHER_DISPUTE = scenario("atm")
# A second dispute on DISPUTE's account, written by the fixture below.
SAME_ACCOUNT_DISPUTE = DISPUTE | {"dispute_id": str(uuid.UUID(int=21))}

POST = (
    "INSERT INTO bank.ledger_entries"
    " (idempotency_key, account_id, dispute_id, event_type, amount)"
    " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (idempotency_key) DO NOTHING"
)


@pytest.fixture(scope="module", autouse=True)
def seeded(runner: DatabaseSettings, superuser: DatabaseSettings) -> Iterator[None]:
    bank_seed.load(runner, SEED)
    with connect(superuser) as connection:
        connection.execute(
            "INSERT INTO bank.disputes (dispute_id, account_id, transaction_id,"
            " amount, notice_received_on) VALUES (%s, %s, %s, %s, %s)",
            tuple(
                SAME_ACCOUNT_DISPUTE[column] for column in bank_seed.COLUMNS["disputes"]
            ),
        )
    yield
    with connect(superuser) as connection:
        connection.execute(
            "TRUNCATE bank.ledger_entries, bank.disputes, bank.statements,"
            " bank.transactions, bank.accounts,"
            " app.approvals, app.actions, app.audit_events, app.cases"
        )


@pytest.fixture(autouse=True)
def no_posts_or_actions(superuser: DatabaseSettings) -> Iterator[None]:
    yield
    with connect(superuser) as connection:
        connection.execute(
            "TRUNCATE bank.ledger_entries,"
            " app.approvals, app.actions, app.audit_events, app.cases"
        )


def credit(dispute: dict[str, Any], **changes: Any) -> dict[str, Any]:
    payload = {
        "kind": "provisional_credit",
        "account_id": dispute["account_id"],
        "dispute_id": dispute["dispute_id"],
        "amount": dispute["amount"],
    }
    return payload | changes


def action(
    superuser: DatabaseSettings,
    payload: dict[str, Any],
    decision: str | None = "approve",
) -> uuid.UUID:
    """An action on its own case, decided by the approver; written past row security."""
    case, action_id = uuid.uuid4(), uuid.uuid4()
    with connect(superuser) as connection:
        connection.execute(
            "INSERT INTO app.cases (case_id, preparer_oid, status)"
            " VALUES (%s, %s, 'awaiting_approval')",
            (case, PREPARER),
        )
        connection.execute(
            "INSERT INTO app.actions (action_id, case_id, preparer_oid, payload)"
            " VALUES (%s, %s, %s, %s)",
            (action_id, case, PREPARER, Jsonb(payload)),
        )
        if decision is not None:
            connection.execute(
                "INSERT INTO app.approvals (action_id, idempotency_key, approver_oid,"
                " preparer_oid, decision) VALUES (%s, %s, %s, %s, %s)",
                (action_id, str(uuid.uuid4()), APPROVER, PREPARER, decision),
            )
    return action_id


@contextmanager
def as_bank(database: DatabaseSettings) -> Iterator[Connection[Any]]:
    """A connection bound to bank_rw; what it leaves uncommitted is rolled back."""
    with connect(database, options="-c role=bank_rw") as connection:
        yield connection
        connection.rollback()


def post(
    connection: Connection[Any],
    token: uuid.UUID,
    payload: dict[str, Any],
    event_type: str = "PROVISIONAL_CREDIT",
) -> int:
    cursor = connection.execute(
        POST,
        (
            token,
            payload["account_id"],
            payload["dispute_id"],
            event_type,
            payload["amount"],
        ),
    )
    return cursor.rowcount


def test_an_approved_action_posts_once_with_its_payload(
    database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    token = action(superuser, credit(DISPUTE))
    with as_bank(database) as connection:
        assert post(connection, token, credit(DISPUTE)) == 1
        assert post(connection, token, credit(DISPUTE)) == 0
        rows = connection.execute(
            "SELECT count(*) FROM bank.ledger_entries WHERE idempotency_key = %s",
            (token,),
        ).fetchone()
    assert rows == (1,)


@pytest.mark.parametrize("decision", ["return", "reject", None])
def test_an_action_that_is_not_approved_does_not_post(
    database: DatabaseSettings, superuser: DatabaseSettings, decision: str | None
) -> None:
    token = action(superuser, credit(DISPUTE), decision)
    with (
        as_bank(database) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"),
    ):
        post(connection, token, credit(DISPUTE))


def test_an_approved_payload_does_not_post_under_another_token(
    database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    action(superuser, credit(DISPUTE))
    with (
        as_bank(database) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"),
    ):
        post(connection, uuid.uuid4(), credit(DISPUTE))


@pytest.mark.parametrize(
    ("approved", "posted"),
    [
        (credit(DISPUTE, kind="fee_reversal"), credit(DISPUTE)),
        (credit(DISPUTE, account_id=OTHER_DISPUTE["account_id"]), credit(DISPUTE)),
        (credit(DISPUTE), credit(SAME_ACCOUNT_DISPUTE)),
        (credit(DISPUTE), credit(DISPUTE, amount=DISPUTE["amount"] + 1)),
    ],
    ids=["kind", "account", "dispute", "amount"],
)
def test_a_post_other_than_the_approved_payload_is_refused(
    database: DatabaseSettings,
    superuser: DatabaseSettings,
    approved: dict[str, Any],
    posted: dict[str, Any],
) -> None:
    """Each post differs from its approved payload in one field only, and passes
    every key, so the policy's matching key alone refuses it."""
    token = action(superuser, approved)
    with (
        as_bank(database) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"),
    ):
        post(connection, token, posted)


def test_a_second_credit_on_one_dispute_is_refused(
    database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    first, second = (action(superuser, credit(DISPUTE)) for _ in range(2))
    with as_bank(database) as connection:
        post(connection, first, credit(DISPUTE))
        with pytest.raises(
            psycopg.errors.UniqueViolation, match="one_provisional_credit_per_dispute"
        ):
            post(connection, second, credit(DISPUTE))


def test_another_event_type_cannot_escape_the_one_credit_rule(
    database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    first, second = (action(superuser, credit(DISPUTE)) for _ in range(2))
    with as_bank(database) as connection:
        post(connection, first, credit(DISPUTE))
        with pytest.raises(psycopg.errors.CheckViolation, match="ledger_event_type"):
            post(connection, second, credit(DISPUTE), event_type="FEE_REVERSAL")


@pytest.mark.parametrize("column", ["account_id", "dispute_id"])
def test_a_post_without_an_account_or_dispute_is_refused(
    database: DatabaseSettings, superuser: DatabaseSettings, column: str
) -> None:
    """The approved payload carries the same null, so only NOT NULL refuses it."""
    payload = credit(DISPUTE, **{column: None})
    token = action(superuser, payload)
    with (
        as_bank(database) as connection,
        pytest.raises(psycopg.errors.NotNullViolation, match=column),
    ):
        post(connection, token, payload)


def test_a_negative_credit_is_refused(
    database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    payload = credit(DISPUTE, amount=-500)
    token = action(superuser, payload)
    with (
        as_bank(database) as connection,
        pytest.raises(psycopg.errors.CheckViolation, match="ledger_amount"),
    ):
        post(connection, token, payload)


def test_a_ledger_entry_names_a_dispute_on_its_own_account(
    database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    payload = credit(DISPUTE, account_id=OTHER_DISPUTE["account_id"])
    token = action(superuser, payload)
    with (
        as_bank(database) as connection,
        pytest.raises(
            psycopg.errors.ForeignKeyViolation, match="ledger_entries_dispute_fkey"
        ),
    ):
        post(connection, token, payload)


def test_a_dispute_names_a_transaction_on_its_own_account(
    superuser: DatabaseSettings,
) -> None:
    with (
        connect(superuser) as connection,
        pytest.raises(psycopg.errors.ForeignKeyViolation, match="disputes"),
    ):
        connection.execute(
            "INSERT INTO bank.disputes (dispute_id, account_id, transaction_id,"
            " amount, notice_received_on) VALUES (%s, %s, %s, 100, '2026-05-01')",
            (uuid.uuid4(), OTHER_DISPUTE["account_id"], DISPUTE["transaction_id"]),
        )


STATEMENT = next(
    s for s in SEED["statements"] if s["account_id"] == DISPUTE["account_id"]
)


@pytest.mark.parametrize(
    ("insert", "values", "refusal", "constraint"),
    [
        (
            "accounts (account_id, kind, holder_name, opened_on)",
            (uuid.uuid4(), "savings", "A Holder", "2026-01-05"),
            psycopg.errors.CheckViolation,
            "account_kind",
        ),
        (
            "transactions (transaction_id, account_id, posted_on, amount,"
            " descriptor, channel, merchant_country)",
            (
                uuid.uuid4(),
                DISPUTE["account_id"],
                "2026-03-02",
                0,
                "SHOP",
                "card",
                "USA",
            ),
            psycopg.errors.CheckViolation,
            "transaction_amount",
        ),
        (
            "transactions (transaction_id, account_id, posted_on, amount,"
            " descriptor, channel, merchant_country)",
            (
                uuid.uuid4(),
                DISPUTE["account_id"],
                "2026-03-02",
                -100,
                "SHOP",
                "wire",
                "USA",
            ),
            psycopg.errors.CheckViolation,
            "transaction_channel",
        ),
        (
            "statements (statement_id, account_id, period_start, period_end, sent_on)",
            (
                uuid.uuid4(),
                DISPUTE["account_id"],
                "2027-02-01",
                "2027-01-31",
                "2027-02-01",
            ),
            psycopg.errors.CheckViolation,
            "statement_dates",
        ),
        (
            "statements (statement_id, account_id, period_start, period_end, sent_on)",
            (
                uuid.uuid4(),
                DISPUTE["account_id"],
                "2027-01-01",
                "2027-01-31",
                "2027-01-30",
            ),
            psycopg.errors.CheckViolation,
            "statement_dates",
        ),
        (
            "statements (statement_id, account_id, period_start, period_end, sent_on)",
            (
                uuid.uuid4(),
                DISPUTE["account_id"],
                STATEMENT["period_start"],
                STATEMENT["period_end"],
                STATEMENT["sent_on"],
            ),
            psycopg.errors.UniqueViolation,
            "statements_account_id_period_end_key",
        ),
        (
            "disputes (dispute_id, account_id, transaction_id, amount,"
            " notice_received_on)",
            (
                uuid.uuid4(),
                DISPUTE["account_id"],
                DISPUTE["transaction_id"],
                0,
                "2026-04-20",
            ),
            psycopg.errors.CheckViolation,
            "dispute_amount",
        ),
    ],
    ids=[
        "account-kind",
        "transaction-amount",
        "transaction-channel",
        "statement-period-ends-before-it-starts",
        "statement-sent-before-its-period-ends",
        "two-statements-for-one-period",
        "dispute-amount",
    ],
)
def test_a_record_that_breaks_its_table_rule_is_refused(
    superuser: DatabaseSettings,
    insert: str,
    values: tuple[Any, ...],
    refusal: type[psycopg.Error],
    constraint: str,
) -> None:
    """Each row breaks one rule only, so that rule's constraint alone refuses it."""
    with connect(superuser) as connection, pytest.raises(refusal, match=constraint):
        connection.execute(
            f"INSERT INTO bank.{insert} VALUES ({', '.join(['%s'] * len(values))})",
            values,
        )


def test_a_ledger_entry_is_dated_by_new_york_whatever_the_session_zone(
    database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    """Kiritimati is 18 or 19 hours ahead of New York and Pago Pago 6 or 7
    behind, so at any hour one of the two sessions is on another date."""
    for zone, dispute in (
        ("Pacific/Kiritimati", DISPUTE),
        ("Pacific/Pago_Pago", OTHER_DISPUTE),
    ):
        token = action(superuser, credit(dispute))
        with as_bank(database) as connection:
            connection.execute(f"SET TimeZone = '{zone}'")
            post(connection, token, credit(dispute))
            dated = connection.execute(
                "SELECT effective_on = (now() AT TIME ZONE 'America/New_York')::date"
                " FROM bank.ledger_entries WHERE idempotency_key = %s",
                (token,),
            ).fetchone()
        assert dated == (True,), zone


def waits_on_a_lock(superuser: DatabaseSettings, pid: int) -> bool:
    """Whether the backend is blocked on a lock within five seconds."""
    deadline = time.monotonic() + 5
    with connect(superuser, autocommit=True) as connection:
        while time.monotonic() < deadline:
            row = connection.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,)
            ).fetchone()
            if row == ("Lock",):
                return True
            time.sleep(0.05)
    return False


def test_two_concurrent_posts_of_one_action_write_one_row(
    database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    """The second post waits on the first's uncommitted key, then writes nothing.

    The first connection is the innermost context, so on any failure it rolls
    back first and releases the second post before anything waits on it.
    """
    token = action(superuser, credit(DISPUTE))
    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        as_bank(database) as second,
        as_bank(database) as first,
    ):
        assert post(first, token, credit(DISPUTE)) == 1
        blocked = executor.submit(post, second, token, credit(DISPUTE))
        assert waits_on_a_lock(superuser, second.info.backend_pid)
        first.commit()
        assert blocked.result(timeout=10) == 0
        second.commit()
    with connect(superuser) as connection:
        rows = connection.execute(
            "SELECT count(*) FROM bank.ledger_entries WHERE idempotency_key = %s",
            (token,),
        ).fetchone()
    assert rows == (1,)


WAITING_ON_LOCKS = (
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE wait_event_type = 'Lock' AND datname = current_database()"
)


@pytest.mark.parametrize(
    ("changes", "answered"),
    [({}, 200), ({"amount": DISPUTE["amount"] + 1}, 422)],
    ids=["identical", "other-amount"],
)
def test_a_post_racing_another_of_its_token_is_answered_as_if_second(
    client: TestClient,
    superuser: DatabaseSettings,
    changes: dict[str, Any],
    answered: int,
) -> None:
    """The first post waits at its insert on a held table lock; the second is
    sent once the first waits, and is let go only once it waits too.

    The lock is the innermost context, so on any failure it is released first
    and neither post is left waiting.
    """
    token = action(superuser, credit(DISPUTE))
    body = operation(token, credit(DISPUTE))
    with (
        ThreadPoolExecutor(max_workers=2) as executor,
        connect(superuser, autocommit=True) as watcher,
        connect(superuser) as lock,
    ):
        lock.execute("LOCK TABLE bank.ledger_entries IN SHARE MODE")
        sent = []
        for waiting, sent_body in enumerate((body, body | changes), start=1):
            sent.append(
                executor.submit(
                    client.post,
                    "/v1/management_operations",
                    json=sent_body,
                    headers=KEYED,
                )
            )
            deadline = time.monotonic() + 5
            while (
                watcher.execute(WAITING_ON_LOCKS).fetchone() != (waiting,)
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            assert watcher.execute(WAITING_ON_LOCKS).fetchone() == (waiting,)
        lock.rollback()
        first, second = (answer.result(timeout=10) for answer in sent)
    assert (first.status_code, second.status_code) == (200, answered)
    if answered == 200:
        assert first.json() == second.json()
    with connect(superuser) as connection:
        rows = connection.execute(
            "SELECT count(*) FROM bank.ledger_entries WHERE idempotency_key = %s",
            (token,),
        ).fetchone()
    assert rows == (1,)


def test_a_post_answers_its_token_posted_by_a_statement_without_the_lock(
    client: TestClient, database: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    """A bank_rw statement that takes no token lock holds the token's entry
    uncommitted; the post waits at its insert and, once that entry commits,
    answers it.

    The bank_rw connection is the innermost context, so on any failure it rolls
    back first and the post is not left waiting.
    """
    token = action(superuser, credit(DISPUTE))
    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        connect(superuser, autocommit=True) as watcher,
        as_bank(database) as other,
    ):
        assert post(other, token, credit(DISPUTE)) == 1
        sent = executor.submit(
            client.post,
            "/v1/management_operations",
            json=operation(token, credit(DISPUTE)),
            headers=KEYED,
        )
        deadline = time.monotonic() + 5
        while (
            watcher.execute(WAITING_ON_LOCKS).fetchone() != (1,)
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert watcher.execute(WAITING_ON_LOCKS).fetchone() == (1,)
        other.commit()
        answer = sent.result(timeout=10)
    assert answer.status_code == 200
    with connect(superuser) as connection:
        rows = connection.execute(
            "SELECT count(*) FROM bank.ledger_entries WHERE idempotency_key = %s",
            (token,),
        ).fetchone()
    assert rows == (1,)


def test_the_seed_file_is_what_the_generator_writes() -> None:
    assert bank_build.render() == bank_seed.SEED_FILE.read_text(encoding="utf-8")


@pytest.mark.parametrize("table", list(bank_seed.COLUMNS))
def test_the_loader_writes_every_seed_row_as_it_is(
    superuser: DatabaseSettings, table: str
) -> None:
    """Each seed row is in its table with every column as the file has it."""
    columns = bank_seed.COLUMNS[table]
    with connect(superuser) as connection:
        rows = connection.execute(
            f"SELECT {', '.join(columns)} FROM bank.{table}"
        ).fetchall()
    loaded = {
        tuple(v.isoformat() if isinstance(v, date) else str(v) for v in row)
        for row in rows
    }
    seeded = {tuple(str(row[column]) for column in columns) for row in SEED[table]}
    assert seeded <= loaded


def test_the_loader_refuses_a_bank_that_holds_rows(runner: DatabaseSettings) -> None:
    with pytest.raises(RuntimeError, match="already holds rows"):
        bank_seed.load(runner, SEED)


def test_a_bank_pool_connection_returns_to_bank_rw(
    database: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One connection in the pool, so the second checkout gets the first one back.
    monkeypatch.setitem(ROLE_POOL_SIZES, "bank_rw", 1)

    async def switch_then_check_out_again() -> tuple[str, str]:
        async with role_pool(database, "bank_rw") as pool:
            async with pool.connection() as connection:
                await connection.execute("SET ROLE app_rw")
                switched = await connection.execute("SELECT current_user")
                switched_to: DictRow | None = await switched.fetchone()
            async with pool.connection() as connection:
                returned = await connection.execute("SELECT current_user")
                returned_to: DictRow | None = await returned.fetchone()
        assert switched_to is not None and returned_to is not None
        return switched_to["current_user"], returned_to["current_user"]

    assert asyncio.run(switch_then_check_out_again()) == ("app_rw", "bank_rw")


@pytest.fixture
def client(
    database: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", database.url.get_secret_value())
    monkeypatch.setenv("BANK_API_KEY", KEY)
    with TestClient(mockbank.create_app()) as client:
        yield client


def operation(token: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "token": str(token),
        "category": "MANAGEMENT_DISPUTE",
        "event_type": "PROVISIONAL_CREDIT",
        "direction": "CREDIT",
        "financial_account_token": payload["account_id"],
        "amount": payload["amount"],
    }


@pytest.mark.parametrize(
    "key",
    [None, "", "x" * len(KEY), KEY[:-1]],
    ids=["absent", "empty", "wrong", "one-character-short"],
)
def test_every_route_refuses_a_request_without_the_key(
    client: TestClient, key: str | None
) -> None:
    headers = {} if key is None else {"Authorization": key}
    assert isinstance(client.app, FastAPI)
    routes = [r for r in client.app.routes if isinstance(r, APIRoute)]
    assert len(routes) == 5
    for route in routes:
        path = route.path.format(
            financial_account_token=DISPUTE["account_id"],
            dispute_token=DISPUTE["dispute_id"],
        )
        assert route.methods is not None
        (method,) = route.methods
        answer = client.request(method, path, headers=headers, json={})
        assert answer.status_code == 401, route.path
        assert answer.headers["WWW-Authenticate"] == "APIKey"


@pytest.mark.parametrize("path", ["/openapi.json", "/docs", "/redoc"])
def test_no_schema_or_docs_route_is_served(client: TestClient, path: str) -> None:
    """Those routes are not API routes, so the key check would not cover them."""
    assert client.get(path).status_code == 404


def test_the_key_is_compared_with_compare_digest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    compared: list[tuple[bytes, bytes]] = []
    real_compare = secrets.compare_digest

    def compare(a: bytes, b: bytes) -> bool:
        compared.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(secrets, "compare_digest", compare)
    client.get(f"/v2/disputes/{DISPUTE['dispute_id']}", headers=KEYED)
    # Compared as a flag, so a failure prints no key.
    compared_the_key = compared == [(KEY.encode(), KEY.encode())]
    assert compared_the_key


@pytest.mark.parametrize(
    "key", ["", "k" * (mockbank.BANK_API_KEY_MIN_LENGTH - 1)], ids=["empty", "short"]
)
def test_the_bank_does_not_start_on_an_empty_or_short_key(
    database: DatabaseSettings, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", database.url.get_secret_value())
    monkeypatch.setenv("BANK_API_KEY", key)
    with pytest.raises(ValidationError) as refused:
        mockbank.create_app()
    if key:
        assert key not in str(refused.value)


def test_the_read_routes_answer_from_the_seed(client: TestClient) -> None:
    account = DISPUTE["account_id"]
    answer = client.get(f"/v1/financial_accounts/{account}", headers=KEYED)
    holder = next(a for a in SEED["accounts"] if a["account_id"] == account)
    assert answer.status_code == 200
    assert answer.json() == {
        "token": account,
        "kind": holder["kind"],
        "holder_name": holder["holder_name"],
        "opened_on": holder["opened_on"],
    }
    statements = client.get(
        f"/v1/financial_accounts/{account}/statements", headers=KEYED
    ).json()["data"]
    seeded = [s for s in SEED["statements"] if s["account_id"] == account]
    assert [s["token"] for s in statements] == [
        s["statement_id"]
        for s in sorted(seeded, key=lambda s: s["period_end"], reverse=True)
    ]
    activity = client.get(
        "/v1/account_activity",
        params={"financial_account_token": account},
        headers=KEYED,
    ).json()["data"]
    assert DISPUTE["transaction_id"] in {item["token"] for item in activity}
    assert len(activity) == sum(
        t["account_id"] == account for t in SEED["transactions"]
    )
    dispute = client.get(f"/v2/disputes/{DISPUTE['dispute_id']}", headers=KEYED)
    assert dispute.json()["amounts"] == {"cardholder": {"provisional": 0}}


def test_a_dispute_names_its_transaction_as_lithic_nests_it(client: TestClient) -> None:
    answer = client.get(f"/v2/disputes/{DISPUTE['dispute_id']}", headers=KEYED)
    assert answer.json() == {
        "token": DISPUTE["dispute_id"],
        "account_token": DISPUTE["account_id"],
        "transaction": {"token": DISPUTE["transaction_id"]},
        "amount": DISPUTE["amount"],
        "notice_received_on": DISPUTE["notice_received_on"],
        "amounts": {"cardholder": {"provisional": 0}},
    }


@pytest.mark.parametrize(
    "path",
    [
        "/v1/financial_accounts/{unknown}",
        "/v1/financial_accounts/{unknown}/statements",
        "/v1/account_activity?financial_account_token={unknown}",
        "/v2/disputes/{unknown}",
    ],
)
def test_an_unknown_record_answers_404(client: TestClient, path: str) -> None:
    answer = client.get(path.format(unknown=uuid.uuid4()), headers=KEYED)
    assert answer.status_code == 404


def test_a_post_answers_200_and_a_replay_the_same_body(
    client: TestClient, superuser: DatabaseSettings
) -> None:
    token = action(superuser, credit(DISPUTE))
    body = operation(token, credit(DISPUTE))
    first = client.post("/v1/management_operations", json=body, headers=KEYED)
    replay = client.post("/v1/management_operations", json=body, headers=KEYED)
    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json()
    answer = first.json()
    (event,) = answer["events"]
    assert (
        answer["token"],
        answer["financial_account_token"],
        answer["external_resource"]["external_resource_token"],
        answer["settled_amount"],
        event["type"],
        event["amount"],
    ) == (
        str(token),
        DISPUTE["account_id"],
        DISPUTE["dispute_id"],
        DISPUTE["amount"],
        "PROVISIONAL_CREDIT",
        DISPUTE["amount"],
    )
    dispute = client.get(f"/v2/disputes/{DISPUTE['dispute_id']}", headers=KEYED)
    assert dispute.json()["amounts"]["cardholder"]["provisional"] == DISPUTE["amount"]


def posted_credit(client: TestClient, superuser: DatabaseSettings) -> dict[str, Any]:
    token = action(superuser, credit(DISPUTE))
    answer = client.post(
        "/v1/management_operations",
        json=operation(token, credit(DISPUTE)),
        headers=KEYED,
    )
    assert answer.status_code == 200
    body: dict[str, Any] = answer.json()
    return body


def test_a_posted_credit_has_lithic_management_operation_fields(
    client: TestClient, superuser: DatabaseSettings
) -> None:
    """S1's required fields of management_operation_transaction and of its
    event, plus external_resource; no optional field is sent."""
    answer = posted_credit(client, superuser)
    assert answer.keys() == {
        "token",
        "family",
        "category",
        "direction",
        "status",
        "result",
        "currency",
        "financial_account_token",
        "settled_amount",
        "pending_amount",
        "events",
        "external_resource",
        "transaction_series",
        "created",
        "updated",
    }
    (event,) = answer["events"]
    assert event.keys() == {
        "token",
        "type",
        "amount",
        "result",
        "detailed_results",
        "memo",
        "effective_date",
        "created",
    }


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("family", "MANAGEMENT_OPERATION"),
        ("status", "SETTLED"),
        ("result", "APPROVED"),
        ("currency", "USD"),
        ("pending_amount", 0),
        ("transaction_series", None),
        (
            "external_resource",
            {
                "external_resource_type": "DISPUTE",
                "external_resource_token": DISPUTE["dispute_id"],
            },
        ),
    ],
)
def test_a_posted_credit_states_each_value(
    client: TestClient, superuser: DatabaseSettings, field: str, expected: Any
) -> None:
    assert posted_credit(client, superuser)[field] == expected


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("result", "APPROVED"),
        ("detailed_results", ["APPROVED"]),
        ("memo", "PROVISIONAL CREDIT"),
    ],
)
def test_a_posted_credit_event_states_each_value(
    client: TestClient, superuser: DatabaseSettings, field: str, expected: Any
) -> None:
    (event,) = posted_credit(client, superuser)["events"]
    assert event[field] == expected


def test_a_posted_credit_event_token_is_derived_from_the_operation_token(
    client: TestClient, superuser: DatabaseSettings
) -> None:
    answer = posted_credit(client, superuser)
    (event,) = answer["events"]
    derived = uuid.uuid5(mockbank.EVENT_TOKEN_NAMESPACE, answer["token"])
    assert event["token"] == str(derived) != answer["token"]


def test_a_post_that_fails_after_its_insert_writes_nothing(
    database: DatabaseSettings,
    superuser: DatabaseSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read, the insert and the answer share one transaction."""

    def fail(entry: Any) -> mockbank.ManagementOperation:
        raise RuntimeError("the answer could not be built")

    monkeypatch.setattr(mockbank.ManagementOperation, "model_validate", fail)
    monkeypatch.setenv("DATABASE_URL", database.url.get_secret_value())
    monkeypatch.setenv("BANK_API_KEY", KEY)
    token = action(superuser, credit(DISPUTE))
    with TestClient(mockbank.create_app(), raise_server_exceptions=False) as client:
        answer = client.post(
            "/v1/management_operations",
            json=operation(token, credit(DISPUTE)),
            headers=KEYED,
        )
    with connect(superuser) as connection:
        rows = connection.execute(
            "SELECT count(*) FROM bank.ledger_entries WHERE idempotency_key = %s",
            (token,),
        ).fetchone()
    assert (answer.status_code, rows) == (500, (0,))


@pytest.fixture
def commit_fails(superuser: DatabaseSettings) -> Iterator[None]:
    """A deferred trigger that refuses every ledger insert when it commits."""
    with connect(superuser) as connection:
        connection.execute(
            "CREATE FUNCTION bank.refuse_at_commit() RETURNS trigger"
            " LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'refused at commit'; END $$"
        )
        connection.execute(
            "CREATE CONSTRAINT TRIGGER refuse_at_commit AFTER INSERT"
            " ON bank.ledger_entries DEFERRABLE INITIALLY DEFERRED"
            " FOR EACH ROW EXECUTE FUNCTION bank.refuse_at_commit()"
        )
    yield
    with connect(superuser) as connection:
        connection.execute("DROP TRIGGER refuse_at_commit ON bank.ledger_entries")
        connection.execute("DROP FUNCTION bank.refuse_at_commit()")


def test_a_post_whose_commit_fails_is_not_answered_200(
    database: DatabaseSettings,
    superuser: DatabaseSettings,
    monkeypatch: pytest.MonkeyPatch,
    commit_fails: None,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database.url.get_secret_value())
    monkeypatch.setenv("BANK_API_KEY", KEY)
    token = action(superuser, credit(DISPUTE))
    with TestClient(mockbank.create_app(), raise_server_exceptions=False) as client:
        answer = client.post(
            "/v1/management_operations",
            json=operation(token, credit(DISPUTE)),
            headers=KEYED,
        )
    assert answer.status_code == 500


@pytest.mark.parametrize(
    ("decision", "changes"),
    [
        ("return", {}),
        (None, {}),
        ("approve", {"amount": DISPUTE["amount"] + 1}),
        ("approve", {"account_id": OTHER_DISPUTE["account_id"]}),
    ],
    ids=["returned", "no-approval", "other-amount", "other-account"],
)
def test_a_post_that_is_not_an_approved_credit_answers_404(
    client: TestClient,
    superuser: DatabaseSettings,
    decision: str | None,
    changes: dict[str, Any],
) -> None:
    token = action(superuser, credit(DISPUTE), decision)
    body = operation(token, credit(DISPUTE, **changes))
    answer = client.post("/v1/management_operations", json=body, headers=KEYED)
    assert answer.status_code == 404


@pytest.mark.parametrize(
    "changes",
    [
        {"effective_date": "2026-05-01"},
        {"category": "MANAGEMENT_FEE"},
        {"event_type": "PROVISIONAL_CREDIT_REVERSAL"},
        {"direction": "DEBIT"},
        {"amount": 0},
        {"amount": float("nan")},
        {"amount": float("inf")},
        {"amount": "12"},
        {"token": "not-a-uuid"},
    ],
    ids=[
        "effective-date",
        "category",
        "event-type",
        "direction",
        "amount",
        "nan",
        "infinity",
        "amount-as-string",
        "token",
    ],
)
def test_a_malformed_post_answers_400(
    client: TestClient, superuser: DatabaseSettings, changes: dict[str, Any]
) -> None:
    """Sent as Python's JSON, which writes NaN and Infinity as bare literals."""
    token = action(superuser, credit(DISPUTE))
    body = json.dumps(operation(token, credit(DISPUTE)) | changes)
    answer = client.post(
        "/v1/management_operations",
        content=body,
        headers=KEYED | {"Content-Type": "application/json"},
    )
    assert answer.status_code == 400
    assert not any({"input", "ctx"} & error.keys() for error in answer.json()["detail"])


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": DISPUTE["amount"] + 1},
        {"financial_account_token": OTHER_DISPUTE["account_id"]},
    ],
    ids=["other-amount", "other-account"],
)
def test_a_replay_with_other_fields_answers_422(
    client: TestClient, superuser: DatabaseSettings, changes: dict[str, Any]
) -> None:
    token = action(superuser, credit(DISPUTE))
    body = operation(token, credit(DISPUTE))
    first = client.post("/v1/management_operations", json=body, headers=KEYED)
    replay = client.post(
        "/v1/management_operations", json=body | changes, headers=KEYED
    )
    assert (first.status_code, replay.status_code) == (200, 422)


def test_a_second_credit_on_a_dispute_answers_400(
    client: TestClient, superuser: DatabaseSettings
) -> None:
    first, second = (action(superuser, credit(DISPUTE)) for _ in range(2))
    answers = [
        client.post(
            "/v1/management_operations",
            json=operation(token, credit(DISPUTE)),
            headers=KEYED,
        )
        for token in (first, second)
    ]
    assert [answer.status_code for answer in answers] == [200, 400]
    assert answers[1].json() == {"detail": "one provisional credit per dispute"}
    with connect(superuser) as connection:
        rows = connection.execute(
            "SELECT count(*) FROM bank.ledger_entries WHERE dispute_id = %s",
            (DISPUTE["dispute_id"],),
        ).fetchone()
    assert rows == (1,)


WITHOUT_DISPUTE = {
    key: value for key, value in credit(DISPUTE).items() if key != "dispute_id"
}


@pytest.mark.parametrize(
    "approved",
    [
        credit(DISPUTE, dispute_id=None),
        WITHOUT_DISPUTE,
        credit(DISPUTE, dispute_id="not-a-uuid"),
        credit(DISPUTE, account_id=None),
        credit(DISPUTE, dispute_id=OTHER_DISPUTE["dispute_id"]),
    ],
    ids=[
        "null-dispute",
        "no-dispute",
        "dispute-not-a-uuid",
        "null-account",
        "dispute-on-another-account",
    ],
)
def test_an_approved_payload_the_bank_cannot_post_answers_404(
    client: TestClient, superuser: DatabaseSettings, approved: dict[str, Any]
) -> None:
    """The post carries the dispute's own account and amount, so only the
    approved payload's own defect stands in the way."""
    token = action(superuser, approved)
    body = operation(token, credit(DISPUTE))
    answer = client.post("/v1/management_operations", json=body, headers=KEYED)
    assert answer.status_code == 404


def test_the_key_is_never_logged_or_answered(
    client: TestClient,
    superuser: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    token = action(superuser, credit(DISPUTE))
    answers = [
        client.get(f"/v2/disputes/{DISPUTE['dispute_id']}", headers=KEYED),
        client.get(
            f"/v2/disputes/{DISPUTE['dispute_id']}", headers={"Authorization": KEY[:-1]}
        ),
        client.post(
            "/v1/management_operations",
            json=operation(token, credit(DISPUTE)),
            headers=KEYED,
        ),
    ]
    assert [answer.status_code for answer in answers] == [200, 401, 200]
    assert caplog.records
    assert KEY not in caplog.text
    assert KEY[:-1] not in caplog.text
    assert all(KEY[:-1] not in answer.text for answer in answers)
