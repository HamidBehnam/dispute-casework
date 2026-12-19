"""The engines langchain-postgres runs on: one per corpus tier, and those the corpus
load and the migrations open. A connection returns to the role its startup option
bound whenever the pool takes it back."""

from functools import partial
from typing import Any

from langchain_postgres import PGEngine
from sqlalchemy import event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry, PoolResetState

from dispute_casework.database import (
    TIER_MAX_OVERFLOW,
    TIER_POOL_SIZE,
    TIERS,
    DatabaseSettings,
    async_connection,
    check_pool_budget,
)


def reset_role_on_return(
    dbapi_connection: DBAPIConnection,
    record: ConnectionPoolEntry,
    state: PoolResetState,
) -> None:
    # Rolled back, reset and committed here; a connection being invalidated or
    # garbage collected is not returned to the pool.
    if state.asyncio_safe and not state.terminate_only:
        dbapi_connection.rollback()
        dbapi_connection.cursor().execute("RESET ROLE")
        dbapi_connection.commit()


class RoleBoundPool(AsyncAdaptedQueuePool):
    """A pool whose connections return to the role their startup option bound."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # SQLAlchemy 2.1 accepts asyncio pool listeners per instance only.
        event.listen(self, "reset", reset_role_on_return)


def engine(
    settings: DatabaseSettings, pool_size: int, max_overflow: int, **kwargs: Any
) -> PGEngine:
    connection_class, keywords = async_connection(settings)
    creator = partial(
        connection_class.connect, settings.url.get_secret_value(), **keywords | kwargs
    )
    # The URL names the dialect only; the creator carries every connection parameter.
    return PGEngine.from_connection_string(
        "postgresql+psycopg://",
        async_creator=creator,
        poolclass=RoleBoundPool,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_reset_on_return=None,
    )


def tier_engines(settings: DatabaseSettings) -> dict[str, PGEngine]:
    check_pool_budget()
    return {
        tier: engine(
            settings, TIER_POOL_SIZE, TIER_MAX_OVERFLOW, options=f"-c role={tier}"
        )
        for tier in TIERS
    }
