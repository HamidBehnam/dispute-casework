"""The bank's procedures: one TOML file per procedure in corpus/procedures/.

The corpus holds the current version of each procedure; a new version replaces
its file, and procedure_versions keeps the history. A file names its reviewer's
role and, once the review is done, the review date. A file without reviewed_on
has not been reviewed and is refused when the corpus is embedded; at load, a
manifest row without a review date is refused.
"""

import hashlib
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from dispute_casework.ecfr import Paragraph

PROCEDURES_DIR = Path("corpus/procedures")


class ProcedureFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    procedure_id: str = Field(pattern=r"^[a-z]+(-[a-z]+)*$")
    version: str = Field(pattern=r"^[1-9][0-9]*$")
    title: str = Field(min_length=1)
    access_label: Literal["public", "restricted"]
    reviewed_by: Literal["compliance reviewer"]
    reviewed_on: date | None = None
    cites: list[str] = Field(min_length=1)
    paragraphs: list[str] = Field(min_length=1)


@dataclass(frozen=True)
class Procedure:
    path: Path
    sha256: str
    record: ProcedureFile

    def paragraphs(self, part: str) -> list[Paragraph]:
        return [
            Paragraph(
                paragraph_id=f"{self.record.procedure_id}-{number}",
                part=part,
                section=self.record.procedure_id,
                source="procedure",
                heading_path=(self.record.title,),
                text=text,
            )
            for number, text in enumerate(self.record.paragraphs, start=1)
        ]

    def version_row(self) -> dict[str, str]:
        """The procedure_versions row of this file, as the manifest records it."""
        return {
            "procedure_id": self.record.procedure_id,
            "version": self.record.version,
            "access_label": self.record.access_label,
            "reviewed_by": self.record.reviewed_by,
            "reviewed_on": str(self.record.reviewed_on),
            "sha256": self.sha256,
            "file": self.path.name,
        }


def read_procedures(directory: Path, paragraph_ids: set[str]) -> list[Procedure]:
    """Every procedure file, each citing only paragraph IDs of the parsed part."""
    procedures = []
    for path in sorted(directory.glob("*.toml")):
        content = path.read_bytes()
        record = ProcedureFile.model_validate(tomllib.loads(content.decode("utf-8")))
        unknown = [cited for cited in record.cites if cited not in paragraph_ids]
        if unknown:
            raise ValueError(f"{path.name} cites IDs not in the part: {unknown}")
        procedures.append(Procedure(path, hashlib.sha256(content).hexdigest(), record))
    files: dict[str, list[str]] = {}
    for procedure in procedures:
        files.setdefault(procedure.record.procedure_id, []).append(procedure.path.name)
    repeated = {
        procedure_id: names for procedure_id, names in files.items() if len(names) > 1
    }
    if repeated:
        raise ValueError(f"procedures in more than one file: {repeated}")
    return procedures


def require_reviewed(procedures: list[Procedure]) -> None:
    unreviewed = [p.path.name for p in procedures if p.record.reviewed_on is None]
    if unreviewed:
        raise ValueError(f"procedures not yet reviewed: {unreviewed}")
