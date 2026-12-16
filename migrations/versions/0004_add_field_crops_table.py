"""Add field_crop_confirmations table for user-confirmed per-field crop labels.

Revision ID: 0004_add_field_crops_table
Revises: 0003_add_equations_table
Create Date: 2026-12-16
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_add_field_crops_table"
down_revision = "0003_add_equations_table"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "field_crop_confirmations",
        sa.Column("field_key", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column(
            "area_id",
            sa.String(length=36),
            sa.ForeignKey("study_areas.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("field_name", sa.String(length=200), nullable=True),
        sa.Column("crop_id", sa.String(length=64), nullable=True),
        sa.Column("crop_name", sa.String(length=160), nullable=False),
        sa.Column("confirmation_status", sa.String(length=32), nullable=False, server_default="confirmed"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_field_crop_area_id", "field_crop_confirmations", ["area_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_field_crop_area_id", table_name="field_crop_confirmations")
    op.drop_table("field_crop_confirmations")
