"""Add equations knowledge-base table for chat suggestions, formulas, and source citations.

Revision ID: 0003_add_equations_table
Revises: 0002_add_batch_columns
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_add_equations_table"
down_revision = "0002_add_batch_columns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "equations",
        sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("category", sa.String(length=100), nullable=False),
        sa.Column("formula_display", sa.Text(), nullable=False),
        sa.Column("formula_engine", sa.Text(), nullable=True),
        sa.Column("required_wapor_vars_json", sa.JSON(), nullable=False),
        sa.Column("parameters_json", sa.JSON(), nullable=False),
        sa.Column("unit", sa.String(length=64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("interpretation", sa.Text(), nullable=False),
        sa.Column("source_citation", sa.Text(), nullable=False),
        sa.Column("source_notes", sa.Text(), nullable=True),
        sa.Column("computable_mode", sa.String(length=32), nullable=False),
        sa.Column("mcp_tool", sa.String(length=128), nullable=False),
        sa.Column("is_derived", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("keywords_json", sa.JSON(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="75"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_equations_code", "equations", ["code"], unique=True)
    op.create_index("ix_equations_category", "equations", ["category"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_equations_category", table_name="equations")
    op.drop_index("ix_equations_code", table_name="equations")
    op.drop_table("equations")
