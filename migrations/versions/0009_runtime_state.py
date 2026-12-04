"""运行时渠道状态表

Revision ID: 0009_runtime_state
Revises: 0008_supervisor_bindings
Create Date: 2026-12-04

单行表，记录当前生效的 IM 渠道，防止多副本启动时各自按 env 重写绑定投影。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_runtime_state"
down_revision = "0008_supervisor_bindings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runtime_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("active_im_channel", sa.String(length=16), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("runtime_state")
