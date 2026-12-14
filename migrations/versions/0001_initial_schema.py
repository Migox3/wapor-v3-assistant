"""Initial WaPOR Chat & Map Assistant schema (study_areas, analysis_jobs, chat_messages).

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "study_areas",
        sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("geometry_geojson", sa.JSON(), nullable=False),
        sa.Column("bbox_wgs84", sa.JSON(), nullable=False),
        sa.Column("centroid_lon", sa.Float(), nullable=False),
        sa.Column("centroid_lat", sa.Float(), nullable=False),
        sa.Column("area_km2", sa.Float(), nullable=False),
        sa.Column("area_ha", sa.Float(), nullable=False),
        sa.Column("source_crs", sa.String(length=64), nullable=False, server_default="EPSG:4326"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "analysis_jobs",
        sa.Column("job_id", sa.String(length=36), primary_key=True, nullable=False),
        sa.Column(
            "area_id",
            sa.String(length=36),
            sa.ForeignKey("study_areas.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("job_type", sa.String(length=64), nullable=False),
        sa.Column("user_prompt", sa.Text(), nullable=True),
        sa.Column("mcp_tool_name", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("params_json", sa.JSON(), nullable=False),
        sa.Column("steps_json", sa.JSON(), nullable=False),
        sa.Column("result_json", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("dataset", sa.String(length=128), nullable=True),
        sa.Column("period_start", sa.String(length=32), nullable=True),
        sa.Column("period_end", sa.String(length=32), nullable=True),
        sa.Column("source_variables_json", sa.JSON(), nullable=False),
        sa.Column("formula", sa.Text(), nullable=True),
        sa.Column("is_derived", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("unit", sa.String(length=64), nullable=True),
        sa.Column("raster_path", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at_ts", sa.Float(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at_ts", sa.Float(), nullable=True),
    )
    op.create_index("ix_analysis_jobs_area_id", "analysis_jobs", ["area_id"])
    op.create_index("ix_analysis_jobs_job_type", "analysis_jobs", ["job_type"])
    op.create_index("ix_analysis_jobs_status", "analysis_jobs", ["status"])
    op.create_index("ix_analysis_jobs_created_at_ts", "analysis_jobs", ["created_at_ts"])
    op.create_index("ix_analysis_jobs_completed_at_ts", "analysis_jobs", ["completed_at_ts"])

    op.create_table(
        "chat_messages",
        sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column(
            "area_id",
            sa.String(length=36),
            sa.ForeignKey("study_areas.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "job_id",
            sa.String(length=36),
            sa.ForeignKey("analysis_jobs.job_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_chat_messages_session_id", "chat_messages", ["session_id"])
    op.create_index("ix_chat_messages_created_at", "chat_messages", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_chat_messages_created_at", table_name="chat_messages")
    op.drop_index("ix_chat_messages_session_id", table_name="chat_messages")
    op.drop_table("chat_messages")

    op.drop_index("ix_analysis_jobs_completed_at_ts", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_created_at_ts", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_status", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_job_type", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_area_id", table_name="analysis_jobs")
    op.drop_table("analysis_jobs")

    op.drop_table("study_areas")
