"""each paragraph's own text beside its chunk

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-16 13:00:00.000000

"""

from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from alembic import op
from langchain_postgres import PGEngine
from psycopg import Connection

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade(
    make_engine: Callable[[], PGEngine], connect: Callable[..., Connection[Any]]
) -> None:
    # The rows are derived from committed files and are loaded again with their
    # own texts. TRUNCATE, because forced row security gives the migration
    # runner no row to delete. The next load commits its rows one by one under
    # the same snapshot ID, so no snapshot stays active until it activates one.
    op.execute("TRUNCATE corpus.chunks")
    op.execute("UPDATE corpus.corpus_snapshots SET active = false")
    # A citation names its text by these two.
    op.create_unique_constraint(
        "chunks_snapshot_paragraph",
        "chunks",
        ["corpus_snapshot", "paragraph_id"],
        schema="corpus",
    )
    op.add_column(
        "chunks", sa.Column("own_text", sa.Text, nullable=False), schema="corpus"
    )
