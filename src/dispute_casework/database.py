"""Connections to the one Postgres database.

An application connection binds its role through the libpq startup option
and is returned to that role whenever a pool takes it back; nothing here
issues SET ROLE. The migrations run as a login that holds the owner roles
and connect through the same functions, binding an owner role at connect
only where the objects a revision creates must be owned by that role. A
DATABASE_URL without a password signs in with an Entra token from the
credential that AZURE_TOKEN_CREDENTIALS names.
"""

from typing import Any, Self, cast

from azure.identity import DefaultAzureCredential
from azure.identity.aio import DefaultAzureCredential as AsyncDefaultAzureCredential
from azure_postgresql_auth.psycopg3 import AsyncEntraConnection, EntraConnection
from psycopg import AsyncConnection, Connection
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

CONNECTION_LIMIT = 20
TIERS = ("tier_public", "tier_full")
TIER_POOL_SIZE = 2
TIER_MAX_OVERFLOW = 2
LOADER = "corpus_loader"
CHECKPOINTER_OPTIONS = "-c role=lg_app -c search_path=lg"
CHECKPOINTER_CONNECTION: dict[str, Any] = {
    "autocommit": True,
    "prepare_threshold": 0,
    "row_factory": dict_row,
}
CHECKPOINTER_POOL_SIZE = 4
# The bank's pool, then the MCP server's: one for the case tables and one per tier.
ROLE_POOL_SIZES = {"bank_rw": 2, "app_rw": 2, "tier_public": 1, "tier_full": 1}
# corpus.load holds its lock session and a one-connection engine as the same login.
CORPUS_LOAD_CONNECTIONS = 2


class DatabaseSettings(BaseSettings):
    """DATABASE_URL as a libpq connection URI."""

    model_config = SettingsConfigDict(
        env_prefix="DATABASE_", env_ignore_empty=True, frozen=True
    )

    url: SecretStr

    @property
    def entra(self) -> bool:
        return "password" not in conninfo_to_dict(self.url.get_secret_value())


def named_user(url: str) -> dict[str, Any]:
    """The user of the URL as a keyword; the vendor otherwise takes the token's.

    A member signing in as an Entra group presents the group's name, which no
    claim of the member's token carries.
    """
    user = conninfo_to_dict(url).get("user")
    return {"user": user} if user else {}


class AsyncTokenConnection(AsyncEntraConnection):
    """An Entra connection whose credential is opened and closed around the connect."""

    @classmethod
    async def connect(cls, *args: Any, **kwargs: Any) -> Self:
        async with AsyncDefaultAzureCredential(require_envvar=True) as credential:
            connection = await super().connect(*args, credential=credential, **kwargs)
        # The vendor annotates its connect with its own class, not Self.
        return cast(Self, connection)


def connect(settings: DatabaseSettings, **kwargs: Any) -> Connection[Any]:
    url = settings.url.get_secret_value()
    if not settings.entra:
        return Connection.connect(url, **kwargs)
    with DefaultAzureCredential(require_envvar=True) as credential:
        return EntraConnection.connect(
            url, credential=credential, **named_user(url) | kwargs
        )


def async_connection(
    settings: DatabaseSettings,
) -> tuple[type[AsyncConnection[Any]], dict[str, Any]]:
    """The connection class and its keyword arguments, for a creator or a pool."""
    if settings.entra:
        return AsyncTokenConnection, named_user(settings.url.get_secret_value())
    return AsyncConnection, {}


async def reset_role(connection: AsyncConnection[Any]) -> None:
    await connection.execute("RESET ROLE")


def checkpointer_pool(
    settings: DatabaseSettings,
) -> AsyncConnectionPool[AsyncConnection[DictRow]]:
    check_pool_budget()
    connection_class, keywords = async_connection(settings)
    return AsyncConnectionPool(
        settings.url.get_secret_value(),
        connection_class=connection_class,
        kwargs=keywords | CHECKPOINTER_CONNECTION | {"options": CHECKPOINTER_OPTIONS},
        reset=reset_role,
        min_size=1,
        max_size=CHECKPOINTER_POOL_SIZE,
        open=False,
    )


def role_pool(
    settings: DatabaseSettings, role: str
) -> AsyncConnectionPool[AsyncConnection[DictRow]]:
    """Autocommit connections bound to one role, as many as the budget counts for it;
    the caller opens its transactions."""
    check_pool_budget()
    connection_class, keywords = async_connection(settings)
    return AsyncConnectionPool(
        settings.url.get_secret_value(),
        connection_class=connection_class,
        kwargs=keywords
        | {"autocommit": True, "row_factory": dict_row, "options": f"-c role={role}"},
        reset=reset_role,
        min_size=1,
        max_size=ROLE_POOL_SIZES[role],
        open=False,
    )


def check_pool_budget() -> None:
    """Refuses to start when every process's pools and a corpus load could exceed
    the login's CONNECTION LIMIT, which all of them share."""
    pooled = (
        len(TIERS) * (TIER_POOL_SIZE + TIER_MAX_OVERFLOW)
        + CHECKPOINTER_POOL_SIZE
        + sum(ROLE_POOL_SIZES.values())
        + CORPUS_LOAD_CONNECTIONS
    )
    if pooled > CONNECTION_LIMIT:
        raise RuntimeError(
            f"the pools can open {pooled} connections; "
            f"the login allows {CONNECTION_LIMIT}"
        )
