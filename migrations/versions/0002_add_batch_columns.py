"""Add multi-area batch_id and area_name columns to analysis_jobs.

Revision ID: 0002_add_batch_columns
Revises: 0001_initial_schema
Create Date: 2026-12-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_add_batch_columns"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analysis_jobs", sa.Column("batch_id", sa.String(length=36), nullable=True))
    op.add_column("analysis_jobs", sa.Column("area_name", sa.String(length=200), nullable=True))
    op.create_index("ix_analysis_jobs_batch_id", "analysis_jobs", ["batch_id"])


def downgrade() -> None:
    op.drop_index("ix_analysis_jobs_batch_id", table_name="analysis_jobs")
    with op.batch_alter_table("analysis_jobs") as batch_op:
        batch_op.drop_column("area_name")
        batch_op.drop_column("batch_id")
