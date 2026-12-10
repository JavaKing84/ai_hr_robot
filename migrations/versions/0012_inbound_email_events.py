"""Resend 入站事件队列表。

Revision ID: 0012_inbound_email_events
Revises: 0011_channel_identity
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012_inbound_email_events"
down_revision = "0011_channel_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inbound_email_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("provider", sa.String(length=16), nullable=False, server_default="resend"),
        sa.Column("provider_event_id", sa.String(length=128), nullable=False),
        sa.Column("email_id", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("message_id", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("event_type", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="{}"),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_inbound_email_events_provider_event_id",
        "inbound_email_events",
        ["provider_event_id"],
        unique=True,
    )
    op.create_index("ix_inbound_email_events_provider", "inbound_email_events", ["provider"])
    op.create_index("ix_inbound_email_events_email_id", "inbound_email_events", ["email_id"])
    op.create_index("ix_inbound_email_events_status", "inbound_email_events", ["status"])


def downgrade() -> None:
    op.drop_index("ix_inbound_email_events_status", table_name="inbound_email_events")
    op.drop_index("ix_inbound_email_events_email_id", table_name="inbound_email_events")
    op.drop_index("ix_inbound_email_events_provider", table_name="inbound_email_events")
    op.drop_index(
        "ix_inbound_email_events_provider_event_id", table_name="inbound_email_events"
    )
    op.drop_table("inbound_email_events")
