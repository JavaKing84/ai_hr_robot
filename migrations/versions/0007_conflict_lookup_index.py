"""0007 排期冲突查询的定向部分复合索引（受控增补，非唯一约束）

只读审计发现 3 个未索引外键（messages.position_id / messages.supervisor_id /
email_threads.position_id），但代码里没有以它们为过滤条件的查询；当前三条热查询
（待派发、排期冲突、按候选人取留痕）EXPLAIN 均已命中既有索引。按
microsoft/postgres-skills 的规范：「Seq Scan 不总是错的，别见缺索引就补」、
「复合索引等值列在前、部分索引谓词要与查询谓词一致」，因此**不给外键补索引**，
只给真正有扫描成本的排期冲突查询加一条定向索引。

10 万行 perf_probe 对照（hr_ai_robot_test，EXPLAIN ANALYZE BUFFERS）：
  基线（仅 ix_probe_time 部分索引）            : cost 4.79..207.43, Heap Blocks 66, Buffers 68
  两列 (department, interview_time)           : cost 4.42.. 51.66, Heap Blocks 66, Buffers 68（堆访问没降）
  三列 (department, interview_time, status)   : cost 8.61.. 16.34, Heap Blocks 10, Buffers 14 ← 采纳
结论：把 status 也放进键，status IN (...) 才进 Index Cond，堆块 66→10。

安全性：
- 普通 B-tree 索引，非唯一、不改字段/表、不删数据；
- 本地/云环境一律按云处理：CONCURRENTLY + autocommit_block（不能在事务块里跑），
  IF NOT EXISTS 保证重复执行幂等；
- 回滚见 downgrade（DROP INDEX CONCURRENTLY）。
"""

from __future__ import annotations

from alembic import op

revision = "0007_conflict_lookup_index"
down_revision = "0006_soft_delete"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_candidates_dept_time_status"

CREATE_SQL = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_candidates_dept_time_status "
    "ON candidates (department, interview_time, status) "
    "WHERE interview_time IS NOT NULL AND deleted_at IS NULL"
)
DROP_SQL = "DROP INDEX CONCURRENTLY IF EXISTS ix_candidates_dept_time_status"


def upgrade() -> None:
    # CONCURRENTLY 不允许在事务内执行；迁移默认在事务里，用 autocommit_block 退出。
    with op.get_context().autocommit_block():
        op.execute(CREATE_SQL)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(DROP_SQL)
