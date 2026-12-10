"""配置变更审计表 + 运行时配置生效凭证。

Revision ID: 0010_config_audit
Revises: 0009_runtime_state
Create Date: 2026-12-10

两张表各自解决一个真问题：

1. ``config_audits``：配置台改了谁、改了哪几项、为什么改。日志会轮转，
   这张表跟配置同寿命。只记键名不记值——``.env`` 里大半是密钥。
2. ``runtime_state`` 加三组列：
   - ``config_loaded_rev`` / ``config_loaded_at``：本进程启动时实际加载的配置摘要，
     用来区分「已生效 / 待重启 / 重启了但结果和磁盘不一致」；
   - ``llm_probe_*``：保存模型配置后自动探测一次的结果，供状态带显示「通 / 不通」。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010_config_audit"
down_revision = "0009_runtime_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "config_audits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("section", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("action", sa.String(length=16), nullable=False, server_default="save"),
        sa.Column("keys", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="[]"),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("actor", sa.String(length=64), nullable=False, server_default="admin"),
        sa.Column("ip", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("result", sa.String(length=16), nullable=False, server_default="ok"),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("before_rev", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("after_rev", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_config_audits_created", "config_audits", ["created_at"])

    op.add_column("runtime_state", sa.Column("config_loaded_rev", sa.String(length=64), nullable=False, server_default=""))
    op.add_column("runtime_state", sa.Column("config_loaded_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("runtime_state", sa.Column("llm_probe_ok", sa.Boolean(), nullable=True))
    op.add_column("runtime_state", sa.Column("llm_probe_detail", sa.String(length=255), nullable=False, server_default=""))
    op.add_column("runtime_state", sa.Column("llm_probe_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("runtime_state", "llm_probe_at")
    op.drop_column("runtime_state", "llm_probe_detail")
    op.drop_column("runtime_state", "llm_probe_ok")
    op.drop_column("runtime_state", "config_loaded_at")
    op.drop_column("runtime_state", "config_loaded_rev")
    op.drop_index("ix_config_audits_created", table_name="config_audits")
    op.drop_table("config_audits")
