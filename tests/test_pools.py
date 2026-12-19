"""The pools: the budget, the login's connection limit and the role reset on checkin."""

import asyncio
import re
import secrets
from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastmcp import FastMCP
from psycopg.rows import DictRow
from sqlalchemy import text

from dispute_casework import database as pools
from dispute_casework import mcp_server, mockbank
from dispute_casework.database import (
    CONNECTION_LIMIT,
    ROLE_POOL_SIZES,
    TIERS,
    DatabaseSettings,
    checkpointer_pool,
    connect,
    role_pool,
)
from dispute_casework.engines import engine, tier_engines


def test_startup_refuses_pools_over_the_connection_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pools.check_pool_budget()
    monkeypatch.setattr(pools, "CHECKPOINTER_POOL_SIZE", CONNECTION_LIMIT)
    settings = DatabaseSettings(url="postgresql://unused:unused@127.0.0.1:5432/unused")
    for start in (
        pools.check_pool_budget,
        partial(tier_engines, settings),
        partial(checkpointer_pool, settings),
        partial(role_pool, settings, "app_rw"),
    ):
        with pytest.raises(RuntimeError, match=f"allows {CONNECTION_LIMIT}"):
            start()


@pytest.mark.parametrize(
    "one_more",
    [
        lambda monkeypatch: monkeypatch.setitem(
            pools.ROLE_POOL_SIZES, "bank_rw", pools.ROLE_POOL_SIZES["bank_rw"] + 1
        ),
        lambda monkeypatch: monkeypatch.setattr(
            pools, "CORPUS_LOAD_CONNECTIONS", pools.CORPUS_LOAD_CONNECTIONS + 1
        ),
    ],
    ids=["bank_rw", "CORPUS_LOAD_CONNECTIONS"],
)
def test_the_budget_counts_the_bank_and_a_corpus_load(
    monkeypatch: pytest.MonkeyPatch, one_more: Callable[[pytest.MonkeyPatch], None]
) -> None:
    """The budget is full: one more connection for either share is refused."""
    pools.check_pool_budget()
    one_more(monkeypatch)
    with pytest.raises(RuntimeError, match=f"can open {CONNECTION_LIMIT + 1} "):
        pools.check_pool_budget()


@pytest.mark.parametrize("role", ["app_rw", *TIERS])
def test_the_budget_counts_the_mcp_server(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """The server holds one pool for the case tables and one for each tier."""
    pools.check_pool_budget()
    monkeypatch.setitem(pools.ROLE_POOL_SIZES, role, pools.ROLE_POOL_SIZES[role] + 1)
    with pytest.raises(RuntimeError, match=f"can open {CONNECTION_LIMIT + 1} "):
        pools.check_pool_budget()


def test_the_server_and_the_bank_build_each_pool_at_the_size_the_budget_counts(
    database: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", database.url.get_secret_value())
    monkeypatch.setenv("MCP_URL", "http://127.0.0.1:8003")
    monkeypatch.setenv("BANK_URL", "http://127.0.0.1:8002")
    monkeypatch.setenv("BANK_API_KEY", secrets.token_urlsafe(32))
    sizes = {}

    # Whatever else the bank passes reaches role_pool, a size included.
    def recording(settings: DatabaseSettings, role: str, *rest: Any) -> Any:
        pool = role_pool(settings, role, *rest)
        sizes[role] = pool.max_size
        return pool

    monkeypatch.setattr(mockbank, "role_pool", recording)
    mockbank.create_app()

    async def serve() -> None:
        async with mcp_server.lifespan(FastMCP()) as state:
            sizes["app_rw"] = state["app"].max_size
            sizes.update({tier: pool.max_size for tier, pool in state["tiers"].items()})

    asyncio.run(serve())
    assert sizes == ROLE_POOL_SIZES


def test_the_administrator_gives_the_login_the_limit_the_budget_checks() -> None:
    part_b = Path(__file__).parents[1] / "infra/postgres/admin/part-b.sql"
    granted = re.findall(r"CONNECTION LIMIT (\d+)", part_b.read_text(encoding="utf-8"))
    assert granted == [str(CONNECTION_LIMIT)]


def test_the_login_refuses_a_connection_over_its_limit(
    database: DatabaseSettings,
) -> None:
    with ExitStack() as held:
        first = held.enter_context(connect(database))
        open_already = first.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE usename = current_user"
        ).fetchone()
        assert open_already is not None
        for _ in range(CONNECTION_LIMIT - open_already[0]):
            held.enter_context(connect(database))
        with pytest.raises(psycopg.OperationalError, match="too many connections"):
            connect(database)


def backend_states(database: DatabaseSettings, application_name: str) -> list[str]:
    with connect(database) as connection:
        rows = connection.execute(
            "SELECT state FROM pg_stat_activity WHERE application_name = %s",
            (application_name,),
        ).fetchall()
    return [state for (state,) in rows]


@pytest.mark.parametrize(
    "first_checkout_ends_with",
    [
        "the commit",
        "a statement after the commit",
        "a driver-level statement left open after the commit",
    ],
)
def test_a_tier_engine_connection_returns_to_its_bound_role(
    database: DatabaseSettings, first_checkout_ends_with: str
) -> None:
    """One connection in the pool, so the second checkout gets the first one back.

    The switch is committed: an uncommitted SET ROLE is undone by the rollback
    at checkin and would prove nothing.
    """
    bound = engine(
        database,
        pool_size=1,
        max_overflow=0,
        options="-c role=tier_public -c application_name=test_pools",
    )
    # The vendor exposes the AsyncEngine behind a PGEngine as _pool only.
    async_engine = bound._pool

    async def switch_then_check_out_again() -> tuple[str, str, str, list[str]]:
        async with async_engine.connect() as connection:
            await connection.execute(text("SET ROLE tier_full"))
            await connection.commit()
            if first_checkout_ends_with == "a statement after the commit":
                await connection.execute(text("SELECT current_user"))
            if first_checkout_ends_with.startswith("a driver-level statement"):
                driver = (await connection.get_raw_connection()).driver_connection
                assert driver is not None
                await driver.execute("SET application_name = 'leftover'")
        states = backend_states(database, "test_pools")
        async with async_engine.connect() as connection:
            returned = await connection.execute(text("SELECT current_user"))
            returned_to: str = returned.scalar_one()
            await connection.rollback()
            held = await connection.execute(text("SELECT current_user"))
            held_after_rollback: str = held.scalar_one()
            name = await connection.execute(
                text("SELECT current_setting('application_name')")
            )
            application_name: str = name.scalar_one()
        states += backend_states(database, "test_pools")
        await async_engine.dispose()
        return returned_to, held_after_rollback, application_name, states

    assert asyncio.run(switch_then_check_out_again()) == (
        "tier_public",
        "tier_public",
        "test_pools",
        ["idle", "idle"],
    )


def test_a_checkpointer_connection_returns_to_its_bound_role(
    database: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One connection in the pool, so the second checkout gets the first one back.
    monkeypatch.setattr(pools, "CHECKPOINTER_POOL_SIZE", 1)

    async def switch_then_check_out_again() -> tuple[str, str]:
        async with checkpointer_pool(database) as pool:
            async with pool.connection() as connection:
                await connection.execute("SET ROLE tier_full")
                switched = await connection.execute("SELECT current_user")
                switched_to: DictRow | None = await switched.fetchone()
            async with pool.connection() as connection:
                returned = await connection.execute("SELECT current_user")
                returned_to: DictRow | None = await returned.fetchone()
        assert switched_to is not None and returned_to is not None
        return switched_to["current_user"], returned_to["current_user"]

    assert asyncio.run(switch_then_check_out_again()) == ("tier_full", "lg_app")


@pytest.mark.parametrize("role", ["app_rw", *TIERS])
def test_an_mcp_connection_returns_to_its_bound_role(
    database: DatabaseSettings, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    # One connection in the pool, so the second checkout gets the first one back.
    monkeypatch.setitem(pools.ROLE_POOL_SIZES, role, 1)

    async def switch_then_check_out_again() -> tuple[str, str]:
        async with role_pool(database, role) as pool:
            async with pool.connection() as connection:
                await connection.execute("SET ROLE lg_app")
                switched = await connection.execute("SELECT current_user")
                switched_to: DictRow | None = await switched.fetchone()
            async with pool.connection() as connection:
                returned = await connection.execute("SELECT current_user")
                returned_to: DictRow | None = await returned.fetchone()
        assert switched_to is not None and returned_to is not None
        return switched_to["current_user"], returned_to["current_user"]

    assert asyncio.run(switch_then_check_out_again()) == ("lg_app", role)
