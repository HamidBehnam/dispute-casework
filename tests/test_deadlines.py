"""compute_deadlines against hand-counted dates and the pinned Part 1005 corpus."""

import json
from datetime import date
from pathlib import Path

import pytest

from dispute_casework.deadlines import Deadlines, compute_deadlines

TESTS = Path(__file__).parent
ORACLE = TESTS / "deadline_oracle.json"
CHUNKS = TESTS.parent / "corpus/ecfr/2023-04-19-content-format-2/chunks.jsonl"
CASES = {
    case["id"]: case for case in json.loads(ORACLE.read_text(encoding="utf-8"))["cases"]
}
ACCEPTED = [case_id for case_id, case in CASES.items() if "expected" in case]


def call(case_id: str) -> Deadlines:
    arguments = dict(CASES[case_id]["arguments"])
    for name, value in arguments.items():
        if name.endswith("_on") and value is not None:
            arguments[name] = date.fromisoformat(value)
    return compute_deadlines(**arguments)


@pytest.mark.parametrize("case_id", list(CASES))
def test_the_oracle(case_id: str) -> None:
    case = CASES[case_id]
    if case.get("refused"):
        with pytest.raises(ValueError):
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
        row.paragraph_id for case_id in ACCEPTED for row in call(case_id).deadlines
    }
    assert cited <= corpus, cited - corpus


def test_the_range_refusal_names_the_date_and_the_range() -> None:
    with pytest.raises(ValueError) as refusal:
        call("report-past-range")
    assert (
        str(refusal.value)
        == "2028-01-04 is outside the bank calendar, 2026-01-01 to 2027-12-31"
    )
