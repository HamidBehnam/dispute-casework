"""bank tables

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-29 12:00:00.000000

"""

from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from alembic import op
from langchain_postgres import PGEngine
from psycopg import Connection
from sqlalchemy.dialects.postgresql import UUID

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

ACCOUNT_KINDS = ("checking", "credit_card")
CHANNELS = ("card", "atm", "ach", "deposit")
BANK_TABLES = ("accounts", "transactions", "statements", "disputes", "ledger_entries")
LEDGER_INSERT_COLUMNS = "idempotency_key, account_id, dispute_id, event_type, amount"


def one_of(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def primary_key(name: str) -> sa.Column[Any]:
    return sa.Column(name, UUID(as_uuid=True), primary_key=True)


def reference(name: str) -> sa.Column[Any]:
    return sa.Column(name, UUID(as_uuid=True), nullable=False)


def cents(name: str) -> sa.Column[Any]:
    return sa.Column(name, sa.BigInteger, nullable=False)


def upgrade(
    make_engine: Callable[[], PGEngine], connect: Callable[..., Connection[Any]]
) -> None:
    op.execute("CREATE ROLE bank_rw NOLOGIN")
    op.execute("GRANT bank_rw TO dcw_service WITH INHERIT FALSE")

    op.create_table(
        "accounts",
        primary_key("account_id"),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("holder_name", sa.Text, nullable=False),
        sa.Column("opened_on", sa.Date, nullable=False),
        sa.CheckConstraint(f"kind IN ({one_of(ACCOUNT_KINDS)})", name="account_kind"),
        schema="bank",
    )
    op.create_table(
        "transactions",
        primary_key("transaction_id"),
        sa.Column(
            "account_id",
            UUID(as_uuid=True),
            sa.ForeignKey("bank.accounts.account_id"),
            nullable=False,
        ),
        sa.Column("posted_on", sa.Date, nullable=False),
        cents("amount"),
        sa.Column("descriptor", sa.Text, nullable=False),
        sa.Column("channel", sa.Text, nullable=False),
        sa.Column("merchant_country", sa.Text, nullable=False),
        sa.CheckConstraint("amount <> 0", name="transaction_amount"),
        sa.CheckConstraint(
            f"channel IN ({one_of(CHANNELS)})", name="transaction_channel"
        ),
        # The target of a dispute's key, which ties its transaction to its account.
        sa.UniqueConstraint("transaction_id", "account_id"),
        schema="bank",
    )
    op.create_table(
        "statements",
        primary_key("statement_id"),
        sa.Column(
            "account_id",
            UUID(as_uuid=True),
            sa.ForeignKey("bank.accounts.account_id"),
            nullable=False,
        ),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("period_end", sa.Date, nullable=False),
        sa.Column("sent_on", sa.Date, nullable=False),
        sa.CheckConstraint(
            "period_start <= period_end AND sent_on >= period_end",
            name="statement_dates",
        ),
        sa.UniqueConstraint("account_id", "period_end"),
        schema="bank",
    )
    op.create_table(
        "disputes",
        primary_key("dispute_id"),
        reference("account_id"),
        reference("transaction_id"),
        cents("amount"),
        sa.Column("notice_received_on", sa.Date, nullable=False),
        sa.CheckConstraint("amount > 0", name="dispute_amount"),
        sa.ForeignKeyConstraint(
            ["transaction_id", "account_id"],
            ["bank.transactions.transaction_id", "bank.transactions.account_id"],
        ),
        # The target of a ledger entry's key, which ties its dispute to its account.
        sa.UniqueConstraint("dispute_id", "account_id"),
        schema="bank",
    )

    # The key is the posted action's ID; the table has never held a row the
    # application wrote, since no role it can set had a grant on it.
    op.execute(
        "ALTER TABLE bank.ledger_entries"
        " ALTER COLUMN idempotency_key TYPE uuid USING idempotency_key::uuid"
    )
    op.add_column("ledger_entries", reference("account_id"), schema="bank")
    op.add_column("ledger_entries", reference("dispute_id"), schema="bank")
    op.add_column(
        "ledger_entries",
        sa.Column("event_type", sa.Text, nullable=False),
        schema="bank",
    )
    op.add_column("ledger_entries", cents("amount"), schema="bank")
    # The bank's posting date is its New York calendar date, not the session's.
    op.add_column(
        "ledger_entries",
        sa.Column(
            "effective_on",
            sa.Date,
            nullable=False,
            server_default=sa.text("((now() AT TIME ZONE 'America/New_York')::date)"),
        ),
        schema="bank",
    )
    op.add_column(
        "ledger_entries",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        schema="bank",
    )
    op.create_check_constraint(
        "ledger_event_type",
        "ledger_entries",
        "event_type = 'PROVISIONAL_CREDIT'",
        schema="bank",
    )
    op.create_check_constraint(
        "ledger_amount", "ledger_entries", "amount > 0", schema="bank"
    )
    op.create_foreign_key(
        "ledger_entries_dispute_fkey",
        "ledger_entries",
        "disputes",
        ["dispute_id", "account_id"],
        ["dispute_id", "account_id"],
        source_schema="bank",
        referent_schema="bank",
    )
    # Two approved actions on one dispute would otherwise both post.
    op.create_index(
        "one_provisional_credit_per_dispute",
        "ledger_entries",
        ["dispute_id"],
        unique=True,
        schema="bank",
        postgresql_where=sa.text("event_type = 'PROVISIONAL_CREDIT'"),
    )

    for table in ("accounts", "transactions", "statements", "disputes"):
        op.execute(f"ALTER TABLE bank.{table} OWNER TO bank_owner")
    op.execute("ALTER TABLE bank.ledger_entries ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE bank.ledger_entries FORCE ROW LEVEL SECURITY")

    # The bank reads only approved actions, and posts only an approved action
    # with exactly its payload; both hold for any connection bound to bank_rw.
    op.execute(
        "CREATE POLICY approvals_bank ON app.approvals FOR SELECT TO bank_rw"
        " USING (decision = 'approve')"
    )
    op.execute(
        "CREATE POLICY actions_bank ON app.actions FOR SELECT TO bank_rw"
        " USING (EXISTS (SELECT 1 FROM app.approvals p"
        " WHERE p.action_id = actions.action_id))"
    )
    op.execute(
        "CREATE POLICY ledger_select ON bank.ledger_entries FOR SELECT TO bank_rw"
        " USING (true)"
    )
    op.execute(
        "CREATE POLICY ledger_insert ON bank.ledger_entries FOR INSERT TO bank_rw"
        " WITH CHECK (EXISTS (SELECT 1 FROM app.actions a"
        " WHERE a.action_id = ledger_entries.idempotency_key"
        " AND a.payload @> jsonb_build_object("
        "'kind', 'provisional_credit',"
        " 'account_id', ledger_entries.account_id,"
        " 'dispute_id', ledger_entries.dispute_id,"
        " 'amount', ledger_entries.amount)))"
    )

    op.execute("GRANT USAGE ON SCHEMA bank TO bank_rw")
    op.execute(
        "GRANT SELECT ON " + ", ".join(f"bank.{t}" for t in BANK_TABLES) + " TO bank_rw"
    )
    op.execute(
        f"GRANT INSERT ({LEDGER_INSERT_COLUMNS}) ON bank.ledger_entries TO bank_rw"
    )
    op.execute("GRANT USAGE ON SCHEMA app TO bank_rw")
    op.execute("GRANT SELECT (action_id, payload) ON app.actions TO bank_rw")
    op.execute("GRANT SELECT (action_id, decision) ON app.approvals TO bank_rw")
