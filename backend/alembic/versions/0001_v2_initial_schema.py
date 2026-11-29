"""v2 initial schema (8 business tables + operational tables + pg_trgm + external bytea)

Revision ID: 0001_v2_initial
Revises:
Create Date: 2026-11-29
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_v2_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.create_table(
        "platform_credentials",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("platform", sa.String(), nullable=False),
        sa.Column("credential_type", sa.String(), nullable=True),
        sa.Column("credential_data", sa.Text(), nullable=False),
        sa.Column("display_name", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("extra_info", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_credential_platform", "platform_credentials", ["platform"], unique=False)

    op.create_table(
        "pipeline_templates",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("steps_config", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("is_builtin", sa.Boolean(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="pipeline_templates_name_key"),
    )

    op.create_table(
        "prompt_templates",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("template_type", sa.String(), nullable=True),
        sa.Column("system_prompt", sa.Text(), nullable=True),
        sa.Column("user_prompt", sa.Text(), nullable=False),
        sa.Column("output_format", sa.Text(), nullable=True),
        sa.Column("is_default", sa.Boolean(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "system_settings",
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("value", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("key"),
    )

    op.create_table(
        "source_configs",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("source_type", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("schedule_enabled", sa.Boolean(), nullable=True),
        sa.Column("schedule_mode", sa.String(), server_default="auto", nullable=False),
        sa.Column("schedule_interval_override", sa.Integer(), nullable=True),
        sa.Column("calculated_interval", sa.Integer(), nullable=True),
        sa.Column("next_collection_at", sa.DateTime(), nullable=True),
        sa.Column("periodicity_data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("periodicity_updated_at", sa.DateTime(), nullable=True),
        sa.Column("hotspot_level", sa.String(), nullable=True),
        sa.Column("hotspot_detected_at", sa.DateTime(), nullable=True),
        sa.Column("pipeline_template_id", sa.String(), nullable=True),
        sa.Column("config_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("credential_id", sa.String(), nullable=True),
        sa.Column("auto_cleanup_enabled", sa.Boolean(), nullable=True),
        sa.Column("retention_days", sa.Integer(), nullable=True),
        sa.Column("last_collected_at", sa.DateTime(), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["credential_id"], ["platform_credentials.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["pipeline_template_id"], ["pipeline_templates.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_source_credential_id", "source_configs", ["credential_id"], unique=False)
    op.create_index(
        "ix_source_next_collection",
        "source_configs",
        ["is_active", "schedule_enabled", "next_collection_at"],
        unique=False,
    )

    op.create_table(
        "captures",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=True),
        sa.Column("captured_at", sa.DateTime(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("mime", sa.String(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["source_id"], ["source_configs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_captures_sha256", "captures", ["sha256"], unique=False)
    op.create_index("ix_captures_source_captured", "captures", ["source_id", "captured_at"], unique=False)

    op.create_table(
        "content_items",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=True),
        sa.Column("capture_id", sa.String(), nullable=True),
        sa.Column("kind", sa.String(), server_default="post", nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("external_id", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=True),
        sa.Column("author", sa.String(), nullable=True),
        sa.Column("raw_data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("analysis_result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("pipeline_status", sa.String(), server_default="pending", nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("collected_at", sa.DateTime(), nullable=True),
        sa.Column("title_hash", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["capture_id"], ["captures.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["source_id"], ["source_configs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_id", "external_id", name="uq_source_external"),
    )
    op.create_index(
        "uq_content_film_external",
        "content_items",
        ["external_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'film'"),
    )
    op.create_index("ix_content_kind", "content_items", ["kind"], unique=False)
    op.create_index("ix_content_source_id", "content_items", ["source_id"], unique=False)
    op.create_index("ix_content_capture_id", "content_items", ["capture_id"], unique=False)
    op.create_index("ix_content_pipeline_status", "content_items", ["pipeline_status"], unique=False)
    op.create_index("ix_content_url", "content_items", ["url"], unique=False)
    op.create_index("ix_content_collected_at", "content_items", ["collected_at"], unique=False)
    op.create_index("ix_content_published_at", "content_items", ["published_at"], unique=False)
    op.create_index("ix_content_title_hash", "content_items", ["title_hash"], unique=False)
    op.create_index(
        "ix_content_source_status_collected",
        "content_items",
        ["source_id", "pipeline_status", "collected_at"],
        unique=False,
    )
    op.create_index(
        "ix_content_title_trgm",
        "content_items",
        ["title"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"title": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_content_body_trgm",
        "content_items",
        ["body"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"body": "gin_trgm_ops"},
    )

    op.create_table(
        "assets",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("content_id", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("source_url", sa.String(), nullable=True),
        sa.Column("filename", sa.String(), nullable=True),
        sa.Column("mime", sa.String(), nullable=True),
        sa.Column("size", sa.BigInteger(), nullable=True),
        sa.Column("state", sa.String(), server_default="referenced", nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("data", sa.LargeBinary(), nullable=True),
        sa.Column("path", sa.String(), nullable=True),
        sa.Column("meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["content_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.execute("ALTER TABLE assets ALTER COLUMN data SET STORAGE EXTERNAL")
    op.create_index("ix_assets_content_id", "assets", ["content_id"], unique=False)
    op.create_index("ix_assets_content_role", "assets", ["content_id", "role"], unique=False)
    op.create_index("ix_assets_sha256", "assets", ["sha256"], unique=False)
    op.create_index("ix_assets_state", "assets", ["state"], unique=False)

    op.create_table(
        "item_states",
        sa.Column("content_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("rating", sa.SmallInteger(), nullable=True),
        sa.Column("favorited_at", sa.DateTime(), nullable=True),
        sa.Column("lead_at", sa.DateTime(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("tags", postgresql.ARRAY(sa.String()), server_default="{}", nullable=False),
        sa.Column("marked_at", sa.DateTime(), nullable=True),
        sa.Column("progress", sa.Float(), nullable=True),
        sa.Column("extra", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["content_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("content_id"),
    )
    op.create_index("ix_item_states_status", "item_states", ["status"], unique=False)
    op.create_index("ix_item_states_favorited_at", "item_states", ["favorited_at"], unique=False)
    op.create_index("ix_item_states_lead_at", "item_states", ["lead_at"], unique=False)

    op.create_table(
        "item_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("content_id", sa.String(), nullable=False),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=True),
        sa.Column("precision", sa.String(), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("location", sa.String(), nullable=True),
        sa.Column("external_id", sa.String(), nullable=True),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column("capture_id", sa.String(), nullable=True),
        sa.Column("target_id", sa.String(), nullable=True),
        sa.Column("meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["capture_id"], ["captures.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["content_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["target_id"], ["item_events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_item_events_content_created", "item_events", ["content_id", "created_at"], unique=False)
    op.create_index("ix_item_events_content_type", "item_events", ["content_id", "type"], unique=False)
    op.create_index("ix_item_events_at", "item_events", ["at"], unique=False)
    op.create_index("ix_item_events_created_at", "item_events", ["created_at"], unique=False)
    op.create_index("ix_item_events_target_id", "item_events", ["target_id"], unique=False)
    op.create_index("ix_item_events_capture_id", "item_events", ["capture_id"], unique=False)
    op.create_index(
        "uq_item_events_sync_ext",
        "item_events",
        ["content_id", "origin", "external_id"],
        unique=True,
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )
    op.create_index(
        "ix_item_events_text_trgm",
        "item_events",
        ["text"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"text": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_item_events_note_trgm",
        "item_events",
        ["note"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"note": "gin_trgm_ops"},
    )

    op.create_table(
        "item_links",
        sa.Column("from_id", sa.String(), nullable=False),
        sa.Column("to_id", sa.String(), nullable=False),
        sa.Column("rel", sa.String(), nullable=False),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.ForeignKeyConstraint(["from_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["to_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("from_id", "to_id", "rel"),
    )
    op.create_index("ix_item_links_to_rel", "item_links", ["to_id", "rel"], unique=False)
    op.create_index("ix_item_links_from_rel", "item_links", ["from_id", "rel"], unique=False)

    op.create_table(
        "data_points",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("series", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=True),
        sa.Column("ts", sa.DateTime(), nullable=False),
        sa.Column("value", sa.Float(), nullable=True),
        sa.Column("meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["source_id"], ["source_configs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("series", "ts", name="uq_data_points_series_ts"),
    )
    op.create_index("ix_data_points_source_ts", "data_points", ["source_id", "ts"], unique=False)
    op.create_index("ix_data_points_ts", "data_points", ["ts"], unique=False)

    op.create_table(
        "collection_records",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("items_found", sa.Integer(), nullable=True),
        sa.Column("items_new", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["source_id"], ["source_configs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_colrec_source_id", "collection_records", ["source_id"], unique=False)
    op.create_index("ix_colrec_source_started", "collection_records", ["source_id", "started_at"], unique=False)
    op.create_index(
        "ix_colrec_source_status_started",
        "collection_records",
        ["source_id", "status", "started_at"],
        unique=False,
    )

    op.create_table(
        "sync_task_progress",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("phase", sa.String(), nullable=True),
        sa.Column("message", sa.String(), nullable=True),
        sa.Column("current", sa.Integer(), nullable=True),
        sa.Column("total", sa.Integer(), nullable=True),
        sa.Column("result_data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("options_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["source_id"], ["source_configs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sync_progress_source_status", "sync_task_progress", ["source_id", "status"], unique=False)
    op.create_index("ix_sync_progress_created", "sync_task_progress", ["created_at"], unique=False)

    op.create_table(
        "pipeline_executions",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("content_id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=True),
        sa.Column("template_id", sa.String(), nullable=True),
        sa.Column("template_name", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("current_step", sa.Integer(), nullable=True),
        sa.Column("total_steps", sa.Integer(), nullable=True),
        sa.Column("trigger_source", sa.String(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["content_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["source_configs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["template_id"], ["pipeline_templates.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_pexec_content_id", "pipeline_executions", ["content_id"], unique=False)
    op.create_index("ix_pexec_source_id", "pipeline_executions", ["source_id"], unique=False)
    op.create_index("ix_pexec_status", "pipeline_executions", ["status"], unique=False)
    op.create_index("ix_pexec_created_at", "pipeline_executions", ["created_at"], unique=False)

    op.create_table(
        "pipeline_steps",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("pipeline_id", sa.String(), nullable=False),
        sa.Column("step_index", sa.Integer(), nullable=False),
        sa.Column("step_type", sa.String(), nullable=False),
        sa.Column("step_config", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("is_critical", sa.Boolean(), nullable=True),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("input_data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("output_data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["pipeline_id"], ["pipeline_executions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_pstep_pipeline_id", "pipeline_steps", ["pipeline_id"], unique=False)
    op.create_index("ix_pstep_status", "pipeline_steps", ["status"], unique=False)


def downgrade() -> None:
    for tbl in (
        "pipeline_steps",
        "pipeline_executions",
        "sync_task_progress",
        "collection_records",
        "data_points",
        "item_links",
        "item_events",
        "item_states",
        "assets",
        "content_items",
        "captures",
        "source_configs",
        "system_settings",
        "prompt_templates",
        "pipeline_templates",
        "platform_credentials",
    ):
        op.drop_table(tbl)
