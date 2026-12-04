"""主管绑定按渠道拆分：新增 supervisor_bindings 并存量回填为 feishu

Revision ID: 0008_supervisor_bindings
Revises: 0007_conflict_lookup_index
Create Date: 2026-12-04

为什么改表：``IM_CHANNEL`` 允许在飞书与钉钉之间切换。旧表只有一组
``bound_open_id`` / ``chat_id``，钉钉绑定会覆盖飞书绑定，切回去就得重新认领。
新表按 ``(supervisor_id, channel)`` 存，两边各自保留。

兼容策略：``supervisors.bound_open_id`` / ``chat_id`` 继续保留，作为「当前渠道
的投影」由应用层同步，避免一次性改掉所有既有查询。

回填规则：存量主管的 ``bound_open_id`` 优先、``feishu_open_id`` 兜底，写入
channel='feishu' 的绑定；空值不写。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_supervisor_bindings"
down_revision = "0007_conflict_lookup_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "supervisor_bindings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "supervisor_id",
            sa.Integer(),
            sa.ForeignKey("supervisors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("external_user_id", sa.String(length=128), nullable=False),
        sa.Column("chat_id", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint(
            "supervisor_id", "channel", name="ux_supervisor_bindings_supervisor_channel"
        ),
    )
    op.create_index(
        "ix_supervisor_bindings_channel_user",
        "supervisor_bindings",
        ["channel", "external_user_id"],
    )

    # 存量回填：已有飞书绑定的人不能被切成「未绑定」
    op.execute(
        """
        INSERT INTO supervisor_bindings
            (supervisor_id, channel, external_user_id, chat_id)
        SELECT
            id,
            'feishu',
            COALESCE(NULLIF(bound_open_id, ''), NULLIF(feishu_open_id, '')),
            COALESCE(chat_id, '')
        FROM supervisors
        WHERE COALESCE(NULLIF(bound_open_id, ''), NULLIF(feishu_open_id, '')) IS NOT NULL
        ON CONFLICT (supervisor_id, channel) DO NOTHING
        """
    )
    op.execute("ANALYZE supervisor_bindings")


def downgrade() -> None:
    op.drop_index("ix_supervisor_bindings_channel_user", table_name="supervisor_bindings")
    op.drop_table("supervisor_bindings")
