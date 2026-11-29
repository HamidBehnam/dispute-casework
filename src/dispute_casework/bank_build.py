"""The mock bank's committed seed: accounts, transactions, statements and disputes.

Each dispute is a fixed scenario whose dates the deadline tool and the golden
set compute from; Faker fills in names, merchants, IDs and the ordinary
transactions around it. Faker's output changes between patch releases and
Python's random module between minor versions, so the file is generated once,
committed, and regenerated only to compare. Run
`python -m dispute_casework.bank_build` to rewrite it.
"""

import json
import sys
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from importlib.metadata import version
from typing import Any

from faker import Faker

from dispute_casework.bank_seed import SEED_FILE

FAKER_SEED = 909
LOCALE = "en_US"
LAST_DAY = date(2026, 12, 31)
ORDINARY_TRANSACTIONS = 6


@dataclass(frozen=True)
class Scenario:
    name: str
    kind: str
    opened_on: date
    posted_on: date
    channel: str
    merchant_country: str
    notice_received_on: date | None


SCENARIOS = (
    Scenario(
        "pos_debit",
        "checking",
        date(2026, 1, 5),
        date(2026, 3, 10),
        "card",
        "USA",
        date(2026, 4, 20),
    ),
    Scenario(
        "atm",
        "checking",
        date(2026, 1, 5),
        date(2026, 5, 12),
        "atm",
        "USA",
        date(2026, 5, 20),
    ),
    Scenario(
        "ach",
        "checking",
        date(2026, 1, 5),
        date(2026, 6, 3),
        "ach",
        "USA",
        date(2026, 6, 15),
    ),
    Scenario(
        "foreign_initiated",
        "checking",
        date(2026, 1, 5),
        date(2026, 8, 5),
        "card",
        "MEX",
        date(2026, 8, 14),
    ),
    Scenario(
        "puerto_rico",
        "checking",
        date(2026, 1, 5),
        date(2026, 8, 18),
        "card",
        "PRI",
        date(2026, 8, 25),
    ),
    Scenario(
        "new_account",
        "checking",
        date(2026, 9, 1),
        date(2026, 9, 15),
        "card",
        "USA",
        date(2026, 9, 21),
    ),
    # The February statement is sent on 2026-03-01; day 60 after it is 2026-04-30.
    Scenario(
        "notice_on_day_60",
        "checking",
        date(2026, 1, 5),
        date(2026, 2, 10),
        "card",
        "USA",
        date(2026, 4, 30),
    ),
    Scenario(
        "notice_on_day_61",
        "checking",
        date(2026, 1, 5),
        date(2026, 2, 10),
        "card",
        "USA",
        date(2026, 5, 1),
    ),
    # Ten business days from this notice run past Saturday 2026-07-04.
    Scenario(
        "saturday_holiday",
        "checking",
        date(2026, 1, 5),
        date(2026, 6, 22),
        "card",
        "USA",
        date(2026, 6, 29),
    ),
    Scenario(
        "year_boundary",
        "checking",
        date(2026, 1, 5),
        date(2026, 12, 14),
        "card",
        "USA",
        date(2026, 12, 21),
    ),
    Scenario(
        "billing_error",
        "credit_card",
        date(2026, 1, 5),
        date(2026, 10, 7),
        "card",
        "USA",
        date(2026, 11, 2),
    ),
    Scenario(
        "no_dispute",
        "checking",
        date(2026, 1, 5),
        date(2026, 7, 7),
        "card",
        "USA",
        None,
    ),
    Scenario(
        "no_dispute",
        "credit_card",
        date(2026, 1, 5),
        date(2026, 7, 7),
        "card",
        "USA",
        None,
    ),
    Scenario(
        "no_dispute",
        "credit_card",
        date(2026, 1, 5),
        date(2026, 7, 7),
        "card",
        "USA",
        None,
    ),
)


def monthly_statements(
    fake: Faker, account_id: str, opened_on: date
) -> list[dict[str, Any]]:
    statements = []
    start = opened_on
    while start <= LAST_DAY:
        end = start.replace(day=monthrange(start.year, start.month)[1])
        statements.append(
            {
                "statement_id": fake.uuid4(),
                "account_id": account_id,
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
                "sent_on": (end + timedelta(days=1)).isoformat(),
            }
        )
        start = end + timedelta(days=1)
    return statements


def transaction(
    fake: Faker,
    account_id: str,
    posted_on: date,
    amount: int,
    descriptor: str,
    channel: str,
    merchant_country: str,
) -> dict[str, Any]:
    return {
        "transaction_id": fake.uuid4(),
        "account_id": account_id,
        "posted_on": posted_on.isoformat(),
        "amount": amount,
        "descriptor": descriptor,
        "channel": channel,
        "merchant_country": merchant_country,
    }


def render() -> str:
    fake = Faker(LOCALE)
    fake.seed_instance(FAKER_SEED)
    seed: dict[str, Any] = {
        "source": (
            f"faker {version('faker')}, locale {LOCALE}, seed {FAKER_SEED},"
            f" Python {sys.version_info.major}.{sys.version_info.minor}"
        ),
        "accounts": [],
        "transactions": [],
        "statements": [],
        "disputes": [],
    }
    for scenario in SCENARIOS:
        account_id = fake.uuid4()
        seed["accounts"].append(
            {
                "account_id": account_id,
                "kind": scenario.kind,
                "holder_name": fake.name(),
                "opened_on": scenario.opened_on.isoformat(),
            }
        )
        seed["statements"] += monthly_statements(fake, account_id, scenario.opened_on)

        if scenario.kind == "checking":
            seed["transactions"].append(
                transaction(
                    fake,
                    account_id,
                    scenario.opened_on,
                    fake.pyint(min_value=100_000, max_value=500_000),
                    "OPENING DEPOSIT",
                    "deposit",
                    "USA",
                )
            )
        for _ in range(ORDINARY_TRANSACTIONS):
            seed["transactions"].append(
                transaction(
                    fake,
                    account_id,
                    fake.date_between(start_date=scenario.opened_on, end_date=LAST_DAY),
                    -fake.pyint(min_value=500, max_value=20_000),
                    fake.company().upper(),
                    "card",
                    "USA",
                )
            )
        disputed = transaction(
            fake,
            account_id,
            scenario.posted_on,
            -fake.pyint(min_value=2_000, max_value=90_000),
            fake.company().upper(),
            scenario.channel,
            scenario.merchant_country,
        )
        seed["transactions"].append(disputed)
        if scenario.notice_received_on is not None:
            seed["disputes"].append(
                {
                    "dispute_id": fake.uuid4(),
                    "scenario": scenario.name,
                    "account_id": account_id,
                    "transaction_id": disputed["transaction_id"],
                    "amount": -disputed["amount"],
                    "notice_received_on": scenario.notice_received_on.isoformat(),
                }
            )
    return json.dumps(seed, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    SEED_FILE.write_text(render(), encoding="utf-8")
