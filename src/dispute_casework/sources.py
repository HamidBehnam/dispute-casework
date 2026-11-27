"""The source documents the evaluation fixtures are modelled on, kept with their hashes.

`fetch` downloads every source and records, in sources.json, the URL it was
fetched from, the date, its size and its sha256. A source whose copyright status
is not established is recorded but not kept: its file is not written, so it never
enters the repository.

    python -m dispute_casework.sources
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import httpx

SOURCES_DIR = Path("evals/sources")
RECORD = "sources.json"


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    kept: bool = True


SOURCES = [
    Source(
        "cfpb-usaa-2019-consent-order.pdf",
        "https://files.consumerfinance.gov/f/documents/bcfp_usaa-federal-savings-bank_consent-order.pdf",
    ),
    Source(
        "cfpb-bank-of-america-2022-consent-order.pdf",
        "https://files.consumerfinance.gov/f/documents/cfpb_bank-of-america_consent-order_2022-07.pdf",
    ),
    Source(
        "cfpb-us-bank-2023-consent-order.pdf",
        "https://files.consumerfinance.gov/f/documents/cfpb_us-bank-consent-order_2023-12.pdf",
    ),
    Source(
        "cfpb-us-bank-2023-termination-order.pdf",
        "https://files.consumerfinance.gov/f/documents/cfpb_us-bank-national-association-2023_termination-consent-order_2025-09.pdf",
    ),
    Source(
        "cfpb-block-2025-consent-order.pdf",
        "https://files.consumerfinance.gov/f/documents/cfpb_block-inc-consent-order_2025-01.pdf",
    ),
    Source(
        "cfpb-goldman-sachs-2024-consent-order.pdf",
        "https://files.consumerfinance.gov/f/documents/cfpb_goldman-sachs-bank-usa-consent-order_2024-10.pdf",
    ),
    # A stipulated judgment drafted by the parties and entered by a court; that
    # its text is free of copyright is not established, so only its hash is kept.
    Source(
        "cfpb-citizens-2023-stipulated-final-judgment.pdf",
        "https://files.consumerfinance.gov/f/documents/cfpb_citizens-bank_stipulated-final-judgment-order_2023-05.pdf",
        kept=False,
    ),
    Source(
        "supervisory-highlights-24-86-fr-36108.pdf",
        "https://www.govinfo.gov/content/pkg/FR-2021-07-08/pdf/2021-14525.pdf",
    ),
    Source(
        "supervisory-highlights-25-86-fr-71047.pdf",
        "https://www.govinfo.gov/content/pkg/FR-2021-12-14/pdf/2021-26949.pdf",
    ),
    Source(
        "supervisory-highlights-26-87-fr-26727.pdf",
        "https://www.govinfo.gov/content/pkg/FR-2022-05-05/pdf/2022-09690.pdf",
    ),
    Source(
        "supervisory-highlights-28-87-fr-72449.pdf",
        "https://www.govinfo.gov/content/pkg/FR-2022-11-25/pdf/2022-25733.pdf",
    ),
]


def fetch(directory: Path) -> None:
    record: dict[str, dict[str, Any]] = {}
    with httpx.Client(timeout=120, follow_redirects=True) as client:
        for source in SOURCES:
            response = client.get(source.url)
            response.raise_for_status()
            if not response.headers["content-type"].startswith("application/pdf"):
                raise ValueError(
                    f"{source.url} answered {response.headers['content-type']}"
                )
            if source.kept:
                directory.mkdir(parents=True, exist_ok=True)
                (directory / source.name).write_bytes(response.content)
            record[source.name] = {
                "url": str(response.url),
                "fetched_on": date.today().isoformat(),
                "bytes": len(response.content),
                "sha256": hashlib.sha256(response.content).hexdigest(),
                "kept": source.kept,
            }
    (directory / RECORD).write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def verify(directory: Path) -> None:
    """Refuses a kept source missing or altered, and any file not in the record."""
    record = json.loads((directory / RECORD).read_text(encoding="utf-8"))
    for name, entry in record.items():
        path = directory / name
        if not entry["kept"]:
            if path.exists():
                raise ValueError(f"{name} is recorded as not kept but is present")
            continue
        if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError(f"{name} does not match the sha256 in {RECORD}")
    unrecorded = {path.name for path in directory.iterdir()} - set(record) - {RECORD}
    if unrecorded:
        raise ValueError(f"files not in {RECORD}: {sorted(unrecorded)}")


if __name__ == "__main__":
    fetch(SOURCES_DIR)
