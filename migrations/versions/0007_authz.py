"""allow-list and per-role write reach

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-11 12:00:00.000000

"""

from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from alembic import op
from langchain_postgres import PGEngine
from psycopg import Connection
from sqlalchemy.dialects.postgresql import UUID

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

APPROVER_STATES = (
    "awaiting_approval",
    "approved",
    "returned",
    "rejected",
    "executed",
    "closed",
)
PRINCIPAL = "NULLIF(current_setting('app.oid', true), '')::uuid"
ALLOWED = f"EXISTS (SELECT 1 FROM app.allowed_users u WHERE u.oid = {PRINCIPAL})"


def holds(role: str) -> str:
    return (
        f"'{role}' = ANY(string_to_array("
        "NULLIF(current_setting('app.roles', true), ''), ' '))"
    )


def one_of(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade(
    make_engine: Callable[[], PGEngine], connect: Callable[..., Connection[Any]]
) -> None:
    op.create_table(
        "allowed_users",
        sa.Column("oid", UUID(as_uuid=True), primary_key=True),
        schema="app",
    )
    # Not forced: the account script writes the list as the owner.
    op.execute("ALTER TABLE app.allowed_users ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE app.allowed_users OWNER TO app_owner")
    op.execute(
        "CREATE POLICY allowed_users_self ON app.allowed_users FOR SELECT TO app_rw"
        f" USING (oid = {PRINCIPAL})"
    )
    op.execute("GRANT SELECT ON app.allowed_users TO app_rw")

    op.execute(
        f"ALTER POLICY cases_select ON app.cases USING ({ALLOWED} AND ("
        f"({holds('preparer')} AND preparer_oid = {PRINCIPAL})"
        f" OR ({holds('approver')} AND status IN ({one_of(APPROVER_STATES)})"
        f" AND preparer_oid <> {PRINCIPAL})"
        f" OR {holds('restricted_viewer')}))"
    )
    op.execute(
        f"ALTER POLICY cases_insert ON app.cases WITH CHECK ({ALLOWED}"
        f" AND {holds('preparer')} AND preparer_oid = {PRINCIPAL})"
    )

    # Roles add up for reads and for writes, and each write needs the writing
    # role's own reach: restricted_viewer's sight of every case widens no write.
    op.execute(
        "ALTER POLICY approvals_insert ON app.approvals"
        f" WITH CHECK ({holds('approver')} AND approver_oid = {PRINCIPAL}"
        " AND EXISTS (SELECT 1 FROM app.actions a"
        " JOIN app.cases c ON c.case_id = a.case_id"
        " WHERE a.action_id = approvals.action_id"
        f" AND c.status IN ({one_of(APPROVER_STATES)})))"
    )
    op.execute(
        "ALTER POLICY audit_events_insert ON app.audit_events"
        f" WITH CHECK (actor_oid = {PRINCIPAL} AND ("
        f"({holds('preparer')} AND EXISTS (SELECT 1 FROM app.cases c"
        " WHERE c.case_id = audit_events.case_id"
        f" AND c.preparer_oid = {PRINCIPAL}))"
        f" OR ({holds('approver')} AND EXISTS (SELECT 1 FROM app.cases c"
        " WHERE c.case_id = audit_events.case_id"
        f" AND c.status IN ({one_of(APPROVER_STATES)})"
        f" AND c.preparer_oid <> {PRINCIPAL}))))"
    )
