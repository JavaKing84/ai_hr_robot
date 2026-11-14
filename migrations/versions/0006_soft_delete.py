"""0006 候选人软删除与保留期（纯增量，无破坏性变更）

- candidates.deleted_at / deleted_reason：软删除标记。打上后所有业务查询排除，
  超过保留期由 purge 抹掉 PII 并删除简历原件。
- ix_candidates_deleted_at 部分索引：purge 只扫已删的少数行。

红线合规：不删字段/表、不改类型、不加唯一约束；新增列均 nullable 或带 server_default，
存量行无需回填。回滚见 downgrade（仅开发库使用）。

线上大表把索引改为 CONCURRENTLY 建法（迁移外执行）：
    CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_candidates_deleted_at
        ON candidates (deleted_at) WHERE deleted_at IS NOT NULL;
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_soft_delete"
down_revision = "0005_supervisor_binding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("candidates", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "candidates",
        sa.Column("deleted_reason", sa.String(length=255), server_default="", nullable=False),
    )
    op.create_index(
        "ix_candidates_deleted_at",
        "candidates",
        ["deleted_at"],
        postgresql_where=sa.text("deleted_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_candidates_deleted_at", table_name="candidates")
    op.drop_column("candidates", "deleted_reason")
    op.drop_column("candidates", "deleted_at")
