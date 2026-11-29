"""Loads the committed seed into the bank tables, as bank_owner, in one transaction.

Run `python -m dispute_casework.bank_seed` with DATABASE_URL naming a login
that holds bank_owner (the migration runner). A bank that already holds rows
is refused, so a second run changes nothing. The ledger is not checked: its
rows reference disputes, so any ledger row means the disputes are not empty.
"""

import json
from pathlib import Path
from typing import Any

from dispute_casework.database import DatabaseSettings, connect

SEED_FILE = Path(__file__).parent / "bank" / "seed.json"
COLUMNS = {
    "accounts": ("account_id", "kind", "holder_name", "opened_on"),
    "transactions": (
        "transaction_id",
        "account_id",
        "posted_on",
        "amount",
        "descriptor",
        "channel",
        "merchant_country",
    ),
    "statements": (
        "statement_id",
        "account_id",
        "period_start",
        "period_end",
        "sent_on",
    ),
    "disputes": (
        "dispute_id",
        "account_id",
        "transaction_id",
        "amount",
        "notice_received_on",
    ),
}


def load(database: DatabaseSettings, seed: dict[str, Any]) -> None:
    with connect(database, options="-c role=bank_owner") as connection:
        occupied = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM bank.accounts)"
            " OR EXISTS (SELECT 1 FROM bank.transactions)"
            " OR EXISTS (SELECT 1 FROM bank.statements)"
            " OR EXISTS (SELECT 1 FROM bank.disputes)"
        ).fetchone()
        if occupied != (False,):
            raise RuntimeError("the bank already holds rows")
        for table, columns in COLUMNS.items():
            connection.cursor().executemany(
                f"INSERT INTO bank.{table} ({', '.join(columns)})"
                f" VALUES ({', '.join(['%s'] * len(columns))})",
                [tuple(row[column] for column in columns) for row in seed[table]],
            )


if __name__ == "__main__":
    load(DatabaseSettings(), json.loads(SEED_FILE.read_text(encoding="utf-8")))
