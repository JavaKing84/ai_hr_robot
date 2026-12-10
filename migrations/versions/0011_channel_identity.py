"""渠道感知的主管身份与部门群预置。

Revision ID: 0011_channel_identity
Revises: 0010_config_audit
Create Date: 2026-12-10

背景：原来 ``supervisors`` 只有 ``feishu_open_id``，钉钉 userId 只能临时塞进
飞书字段；配置台的 ``ou_`` 前缀校验又会误拒钉钉纯数字 ID。本迁移把身份拆开：

- ``supervisors.dingtalk_user_id``：IT 预置的钉钉 userId；
- ``supervisors.feishu_chat_id`` / ``dingtalk_chat_id``：IT 预置的部门群；
- ``positions.supervisor_dingtalk_id``：职位快照里的钉钉接收人（与 open_id 并列）。

运行期自助绑定仍写在 ``bound_open_id`` / ``chat_id``，不会被配置同步覆盖。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_channel_identity"
down_revision = "0010_config_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "supervisors",
        sa.Column("dingtalk_user_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "supervisors",
        sa.Column("feishu_chat_id", sa.String(length=128), nullable=False, server_default=""),
    )
    op.add_column(
        "supervisors",
        sa.Column("dingtalk_chat_id", sa.String(length=128), nullable=False, server_default=""),
    )
    op.create_index(
        "ix_supervisors_dingtalk_user_id", "supervisors", ["dingtalk_user_id"]
    )
    op.add_column(
        "positions",
        sa.Column("supervisor_dingtalk_id", sa.String(length=128), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("positions", "supervisor_dingtalk_id")
    op.drop_index("ix_supervisors_dingtalk_user_id", table_name="supervisors")
    op.drop_column("supervisors", "dingtalk_chat_id")
    op.drop_column("supervisors", "feishu_chat_id")
    op.drop_column("supervisors", "dingtalk_user_id")
