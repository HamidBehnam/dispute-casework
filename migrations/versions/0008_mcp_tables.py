"""the case's dispute, tool-call audit columns and the write switch

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-16 12:00:00.000000

"""

from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from alembic import op
from langchain_postgres import PGEngine
from psycopg import Connection
from sqlalchemy.dialects.postgresql import UUID

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

OUTCOMES = ("allowed", "denied", "succeeded", "failed", "unknown")


def one_of(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade(
    make_engine: Callable[[], PGEngine], connect: Callable[..., Connection[Any]]
) -> None:
    # No foreign key: the dispute is a record of the bank, another service.
    op.add_column("cases", sa.Column("dispute_id", UUID(as_uuid=True)), schema="app")

    op.add_column(
        "audit_events",
        sa.Column("call_id", UUID(as_uuid=True), nullable=False),
        schema="app",
    )
    op.add_column(
        "audit_events", sa.Column("operation", sa.Text, nullable=False), schema="app"
    )
    op.add_column(
        "audit_events", sa.Column("outcome", sa.Text, nullable=False), schema="app"
    )
    op.add_column(
        "audit_events", sa.Column("action_id", UUID(as_uuid=True)), schema="app"
    )
    op.create_check_constraint(
        "audit_outcome",
        "audit_events",
        f"outcome IN ({one_of(OUTCOMES)})",
        schema="app",
    )
    op.execute(
        "GRANT INSERT (call_id, operation, outcome, action_id)"
        " ON app.audit_events TO app_rw"
    )

    # Read by every tool call and changed only by the administrators group, so
    # it carries no row security.
    op.create_table(
        "system_flags",
        sa.Column("writes_enabled", sa.Boolean, nullable=False),
        schema="app",
    )
    op.execute("CREATE UNIQUE INDEX system_flags_one_row ON app.system_flags ((true))")
    op.execute("INSERT INTO app.system_flags (writes_enabled) VALUES (false)")
    op.execute("ALTER TABLE app.system_flags OWNER TO app_owner")
    op.execute("GRANT SELECT ON app.system_flags TO app_rw")
