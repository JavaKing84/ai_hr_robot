"""supervisors 支持「主管自助绑定」：加 code / bound_open_id / chat_id，open_id 允许为空

Revision ID: 0005_supervisor_binding
Revises: 0004_message_lookup
Create Date: 2026-11-14

**为什么必须改表，而不是只改配置**

上线后 HR 拿不到 open_id（飞书后台显示的是 user_id / 邮箱，open_id 只能通过 API 取）。
原来的设计把 open_id 当成主管表的**主键**（``feishu_open_id`` NOT NULL + UNIQUE），
于是「未绑定」这件事在库里根本无法表达：

- 想留空 → NOT NULL 直接拒绝；
- 想填空串 → 第二个主管插入就撞唯一索引（实测 ``UniqueViolationError``）；
- 想插入 NULL（改 nullable）→ ``sync_from_config`` 还是按 open_id upsert，
  两个空值会被判成同一个主管，三个人被合并成一行，**而且不报错**。

所以这次一并改三件事：

1. 新增 ``code``（部门稳定标识，唯一）作为 upsert 键；
2. 新增 ``bound_open_id``（可空、唯一）存「他自己认领时」拿到的 open_id，
   优先级高于配置里的 ``feishu_open_id``；
3. 新增 ``chat_id``，绑定时一起记下来——切到私聊推送后发文件仍然需要它。

``feishu_open_id`` 降级为「配置预置值」，允许为空。

迁移对存量数据是安全的：``code`` 用现有 ``department`` 回填，老记录的
``feishu_open_id`` 原样保留，行为不变。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_supervisor_binding"
down_revision = "0004_message_lookup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("supervisors", sa.Column("code", sa.String(length=64), nullable=True))
    op.add_column(
        "supervisors", sa.Column("bound_open_id", sa.String(length=128), nullable=True)
    )
    op.add_column(
        "supervisors",
        sa.Column("chat_id", sa.String(length=128), nullable=False, server_default=""),
    )

    # 回填 code：存量主管的部门名就是最稳定的标识
    op.execute(
        """
        UPDATE supervisors
        SET code = COALESCE(NULLIF(department, ''), 'dept-' || id::text)
        WHERE code IS NULL OR code = ''
        """
    )
    op.alter_column("supervisors", "code", nullable=False)
    op.create_index("ix_supervisors_code", "supervisors", ["code"], unique=True)
    op.create_index(
        "ix_supervisors_bound_open_id", "supervisors", ["bound_open_id"], unique=True
    )

    # 未绑定的主管必须能存 NULL：NOT NULL 会让「还没认领」这件事无从表达
    op.alter_column("supervisors", "feishu_open_id", existing_type=sa.String(128), nullable=True)

    op.execute("ANALYZE supervisors")


def downgrade() -> None:
    # 回滚前先把空值补成占位串，否则 NOT NULL 加不回去
    op.execute("UPDATE supervisors SET feishu_open_id = 'unbound-' || id::text WHERE feishu_open_id IS NULL")
    op.alter_column("supervisors", "feishu_open_id", existing_type=sa.String(128), nullable=False)
    op.drop_index("ix_supervisors_bound_open_id", table_name="supervisors")
    op.drop_index("ix_supervisors_code", table_name="supervisors")
    op.drop_column("supervisors", "chat_id")
    op.drop_column("supervisors", "bound_open_id")
    op.drop_column("supervisors", "code")
