"""compute_deadlines against hand-counted dates and the pinned Part 1005 corpus."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dispute_casework.calendar_build import CALENDAR
from dispute_casework.corpus import DEFAULT_SNAPSHOT_DIR
from dispute_casework.deadlines import (
    CLOSED_DAYS,
    BankCalendar,
    Deadlines,
    compute_deadlines,
)

TESTS = Path(__file__).parent
ORACLE = TESTS / "deadline_oracle.json"
CHUNKS = TESTS.parent / DEFAULT_SNAPSHOT_DIR / "chunks.jsonl"
CASES = {
    case["id"]: case for case in json.loads(ORACLE.read_text(encoding="utf-8"))["cases"]
}
REFUSALS = {
    "range": "is outside the bank calendar",
    "order": "is before the notice of error",
}


def call(case_id: str) -> Deadlines:
    arguments: dict[str, Any] = {
        name: date.fromisoformat(value)
        if name.endswith("_on") and value is not None
        else value
        for name, value in CASES[case_id]["arguments"].items()
    }
    return compute_deadlines(**arguments)


@pytest.mark.parametrize("case_id", list(CASES))
def test_the_oracle(case_id: str) -> None:
    case = CASES[case_id]
    if "refused" in case:
        with pytest.raises(ValueError, match=REFUSALS[case["refused"]]):
            call(case_id)
        return
    result = call(case_id)
    assert {
        "notice_timely": result.notice_timely,
        "deadlines": [
            (row.duty, [row.due_on.isoformat(), row.paragraph_id])
            for row in result.deadlines
        ],
    } == {
        "notice_timely": case["expected"]["notice_timely"],
        "deadlines": list(case["expected"]["deadlines"].items()),
    }


def test_every_cited_paragraph_is_in_the_pinned_corpus() -> None:
    corpus = {
        json.loads(line)["paragraph_id"]
        for line in CHUNKS.read_text(encoding="utf-8").splitlines()
    }
    cited = {
        row.paragraph_id
        for case_id, case in CASES.items()
        if "expected" in case
        for row in call(case_id).deadlines
    }
    assert cited <= corpus, cited - corpus


@pytest.mark.parametrize(
    ("case_id", "refused_day"),
    [
        ("report-past-range", "2028-01-04"),
        ("later-date-past-range", "2028-01-03"),
        ("statement-sent-on-sentinel-date", "9999-12-31"),
        ("notice-on-sentinel-date", "9999-12-31"),
        ("credit-on-sentinel-date", "9999-12-31"),
        ("completion-on-sentinel-date", "9999-12-31"),
        ("finding-on-sentinel-date", "9999-12-31"),
        ("forty-five-days-from-sentinel-notice", "9999-12-01"),
        ("ninety-days-from-sentinel-notice", "9999-10-12"),
        ("statement-sent-on-last-day", "2028-02-29"),
        ("finding-on-last-day", "2028-01-03"),
    ],
)
def test_the_range_refusal_names_the_date_and_the_range(
    case_id: str, refused_day: str
) -> None:
    with pytest.raises(ValueError) as refusal:
        call(case_id)
    assert (
        str(refusal.value)
        == f"{refused_day} is outside the bank calendar, 2026-01-01 to 2027-12-31"
    )


def test_the_order_refusal_names_the_date_and_the_notice() -> None:
    with pytest.raises(ValueError) as refusal:
        call("error-found-before-notice")
    assert (
        str(refusal.value)
        == "2026-06-12 is before the notice of error, received 2026-06-15"
    )


def test_the_tool_closes_exactly_the_calendar_files_closed_weekdays() -> None:
    closed = json.loads(CALENDAR.read_text(encoding="utf-8"))["closed_weekdays"]
    assert set(CLOSED_DAYS) == {date.fromisoformat(day) for day in closed}


def test_the_calendar_model_refuses_a_number_for_a_date() -> None:
    calendar = json.loads(CALENDAR.read_text(encoding="utf-8"))
    calendar["first_day"] = 0
    with pytest.raises(ValidationError, match="first_day"):
        BankCalendar.model_validate_json(json.dumps(calendar))
