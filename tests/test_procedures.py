from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from dispute_casework.corpus import SNAPSHOT_DIR
from dispute_casework.ecfr import parse_part
from dispute_casework.procedures import (
    PROCEDURES_DIR,
    read_procedures,
    require_reviewed,
)

PARAGRAPH_IDS = {
    paragraph.paragraph_id
    for paragraph in parse_part(
        (SNAPSHOT_DIR / "part-1005.xml").read_bytes(),
        (SNAPSHOT_DIR / "part-1005.html").read_bytes(),
    )
}
VALID = """
procedure_id = "error-notice-intake"
version = "1"
title = "Taking a notice of error"
access_label = "public"
reviewed_by = "compliance reviewer"
cites = ["1005.11(b)(1)"]
paragraphs = ["Record the date.", "Record the account."]
"""


def write(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(text, encoding="utf-8")
    return directory


def test_the_committed_procedures_cite_only_ids_of_the_part() -> None:
    procedures = read_procedures(PROCEDURES_DIR, PARAGRAPH_IDS)
    assert len(procedures) == 10
    assert [p.record.access_label for p in procedures].count("restricted") == 3
    assert {p.record.reviewed_by for p in procedures} == {"compliance reviewer"}


def test_a_procedure_becomes_one_record_per_paragraph_without_legal_force(
    tmp_path: Path,
) -> None:
    (procedure,) = read_procedures(write(tmp_path, "a.toml", VALID), PARAGRAPH_IDS)
    first, second = procedure.paragraphs("1005")
    assert (first.paragraph_id, second.paragraph_id) == (
        "error-notice-intake-1",
        "error-notice-intake-2",
    )
    assert (first.source, first.legal_status) == ("procedure", "no_legal_force")
    assert first.heading_path == ("Taking a notice of error",)


def test_a_procedure_citing_an_id_not_in_the_part_is_refused(tmp_path: Path) -> None:
    text = VALID.replace('"1005.11(b)(1)"', '"1005.11(z)"')
    with pytest.raises(
        ValueError, match=r"cites IDs not in the part: \['1005.11\(z\)'\]"
    ):
        read_procedures(write(tmp_path, "a.toml", text), PARAGRAPH_IDS)


@pytest.mark.parametrize(
    "change",
    [
        ('access_label = "public"', 'access_label = "secret"'),
        ('reviewed_by = "compliance reviewer"', 'reviewed_by = "A. Person"'),
        ('version = "1"', 'version = "v1"'),
        ("paragraphs = [", 'owner = "x"\nparagraphs = ['),
    ],
    ids=["label", "reviewer", "version", "unknown field"],
)
def test_a_procedure_with_a_wrong_field_is_refused(
    tmp_path: Path, change: tuple[str, str]
) -> None:
    with pytest.raises(ValidationError):
        read_procedures(
            write(tmp_path, "a.toml", VALID.replace(*change)), PARAGRAPH_IDS
        )


def test_two_files_of_one_procedure_are_refused(tmp_path: Path) -> None:
    write(tmp_path, "a.toml", VALID)
    write(tmp_path, "b.toml", VALID.replace('version = "1"', 'version = "2"'))
    with pytest.raises(
        ValueError, match=r"\{'error-notice-intake': \['a.toml', 'b.toml'\]\}"
    ):
        read_procedures(tmp_path, PARAGRAPH_IDS)


def test_a_procedure_without_a_review_date_is_refused_and_one_with_it_passes(
    tmp_path: Path,
) -> None:
    unreviewed = read_procedures(write(tmp_path / "u", "a.toml", VALID), PARAGRAPH_IDS)
    with pytest.raises(ValueError, match=r"not yet reviewed: \['a.toml'\]"):
        require_reviewed(unreviewed)
    reviewed = read_procedures(
        write(tmp_path / "r", "a.toml", VALID + "reviewed_on = 2026-11-30\n"),
        PARAGRAPH_IDS,
    )
    require_reviewed(reviewed)
    assert reviewed[0].record.reviewed_on == date(2026, 11, 30)
