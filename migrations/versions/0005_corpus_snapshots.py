"""corpus snapshots, access labels and procedure versions

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-27 12:00:00.000000

"""

from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from alembic import op
from langchain_postgres import PGEngine
from psycopg import Connection

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

ACCESS_LABELS = ("public", "restricted")
TIER_LABELS = {"tier_public": ("public",), "tier_full": ("public", "restricted")}
ACTIVE_SNAPSHOT = (
    "corpus_snapshot = (SELECT snapshot_id FROM corpus.corpus_snapshots WHERE active)"
)


def upgrade(
    make_engine: Callable[[], PGEngine], connect: Callable[..., Connection[Any]]
) -> None:
    op.create_table(
        "access_labels",
        sa.Column("label", sa.Text, primary_key=True),
        schema="corpus",
    )
    op.bulk_insert(
        sa.table("access_labels", sa.column("label"), schema="corpus"),
        [{"label": label} for label in ACCESS_LABELS],
    )
    op.create_table(
        "corpus_snapshots",
        # The sha256 of the snapshot's manifest: a reload of changed files is a
        # new snapshot, never an update of the live one.
        sa.Column("snapshot_id", sa.Text, primary_key=True),
        sa.Column("ecfr_date", sa.Date, nullable=False),
        sa.Column(
            "loaded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.false()),
        schema="corpus",
    )
    op.create_index(
        "one_active_snapshot",
        "corpus_snapshots",
        ["active"],
        unique=True,
        schema="corpus",
        postgresql_where=sa.text("active"),
    )
    op.create_table(
        "procedure_versions",
        sa.Column("procedure_id", sa.Text, primary_key=True),
        sa.Column("version", sa.Text, primary_key=True),
        sa.Column(
            "access_label",
            sa.Text,
            sa.ForeignKey("corpus.access_labels.label"),
            nullable=False,
        ),
        sa.Column("reviewed_by", sa.Text, nullable=False),
        sa.Column("reviewed_on", sa.Date, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        # The target of the procedure chunks' key, which carries the label.
        sa.UniqueConstraint(
            "procedure_id",
            "version",
            "access_label",
            name="procedure_versions_label_key",
        ),
        schema="corpus",
    )
    for table in ("access_labels", "corpus_snapshots", "procedure_versions"):
        op.execute(f"ALTER TABLE corpus.{table} OWNER TO corpus_owner")

    # The rows are derived from committed files and are loaded again; emptying
    # the table first means no row ever lacks its snapshot. TRUNCATE, because
    # forced row security gives the migration runner no row to delete.
    op.execute("TRUNCATE corpus.chunks")
    op.add_column(
        "chunks",
        sa.Column(
            "corpus_snapshot",
            sa.Text,
            sa.ForeignKey("corpus.corpus_snapshots.snapshot_id"),
            nullable=False,
        ),
        schema="corpus",
    )
    op.add_column("chunks", sa.Column("procedure_id", sa.Text), schema="corpus")
    op.add_column("chunks", sa.Column("procedure_version", sa.Text), schema="corpus")
    # A procedure chunk names its reviewed version and carries that version's
    # label; other chunks name no procedure. The key alone would pass a
    # procedure chunk whose procedure columns are NULL (MATCH SIMPLE).
    op.create_foreign_key(
        "chunks_procedure_version_fkey",
        "chunks",
        "procedure_versions",
        ["procedure_id", "procedure_version", "access_label"],
        ["procedure_id", "version", "access_label"],
        source_schema="corpus",
        referent_schema="corpus",
    )
    op.create_check_constraint(
        "chunks_procedure_columns_check",
        "chunks",
        "(source = 'procedure') = (procedure_id IS NOT NULL)"
        " AND (procedure_id IS NULL) = (procedure_version IS NULL)",
        schema="corpus",
    )
    op.create_foreign_key(
        "chunks_access_label_fkey",
        "chunks",
        "access_labels",
        ["access_label"],
        ["label"],
        source_schema="corpus",
        referent_schema="corpus",
    )

    for tier, labels in TIER_LABELS.items():
        allowed = ", ".join(f"'{label}'" for label in labels)
        op.execute(f"DROP POLICY {tier} ON corpus.chunks")
        op.execute(
            f"CREATE POLICY {tier} ON corpus.chunks FOR SELECT TO {tier}"
            f" USING (access_label = ANY(ARRAY[{allowed}]) AND {ACTIVE_SNAPSHOT})"
        )

    # TRUNCATE ignores row security; the loader removes a replaced snapshot's
    # rows with DELETE, which passes through its own policy.
    op.execute("REVOKE TRUNCATE ON corpus.chunks FROM corpus_loader")
    op.execute("GRANT DELETE ON corpus.chunks TO corpus_loader")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE ON corpus.corpus_snapshots TO corpus_loader"
    )
    op.execute("GRANT SELECT, INSERT ON corpus.procedure_versions TO corpus_loader")
    op.execute(
        "GRANT SELECT (snapshot_id, active) ON corpus.corpus_snapshots"
        " TO tier_public, tier_full"
    )
