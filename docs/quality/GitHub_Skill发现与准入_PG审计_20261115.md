# GitHub Skill 发现与准入 + PostgreSQL 只读审计（双轨记录）

> 日期：2026-11-15　｜　对象：`hr_ai_robot`（PostgreSQL 16 容器 `pgsql`，库 `hr_ai_robot`）
> **一句话结论**：检索到的 Skill 候选池里，**准入 1 个**（microsoft/postgres-skills，采纳其审计规范并落地迁移 0007），**不准入 1 个**（zai-org/GLM-skills 的 glmv-resume-screen，理由见 §1.2）；PG 审计发现 3 个未索引外键但**决定不补**（代码无对应查询形态），只给排期冲突查询加了一条经 10 万行 A/B 验证的定向复合部分索引，**堆访问 66 → 10 blocks**。

---

## 一、Skill 候选池与准入评估

检索方式：GitHub Search API + 仓库 API（直连，未经代理），逐仓库核实 `SKILL.md` 真实存在、star、最近维护时间、许可证。凡 404 / 重定向 / 无 SKILL.md 的候选一律淘汰。

### 1.1 准入：microsoft/postgres-skills

| 项 | 值（2026-11-15 实测） |
|---|---|
| 仓库 | https://github.com/microsoft/postgres-skills |
| stars / forks | 49 / 10 |
| 最近提交 | 2026-11-13（活跃） |
| 许可证 | MIT |
| 结构 | `plugin/skills/postgresql-best-practices/SKILL.md` + `references/postgresql-query-performance.md`、`postgresql-advanced-indexing.md` 等引用文档，已通过 API 逐份读取原文核实 |

**采纳方式**：不安装代码，采纳其审计规范作为本项目 PG 优化的方法论，要点：

1. **别见缺索引就补**：先查 `pg_stat_user_tables` / 查询形态，Seq Scan 在小表上是对的；
2. **复合索引等值列在前**；**部分索引的谓词必须与查询谓词一致**（否则规划器不用）；
3. **EXPLAIN (ANALYZE, BUFFERS) 对照**说话，不看 cost 看 Heap Blocks / Buffers；
4. 本地/云环境一律按云处理：`CREATE INDEX CONCURRENTLY`，不进事务块；
5. 变更必须可回滚（`DROP INDEX CONCURRENTLY`）。

落地成果见第二节（迁移 0007）。**实测踩坑**：`psql -c` 传多条语句会被包进一个隐式事务，`CONCURRENTLY` 直接报 `cannot run inside a transaction block`——必须拆成单语句逐条执行；Alembic 迁移里对应写法是 `op.get_context().autocommit_block()`。

### 1.2 不准入：zai-org/GLM-skills · glmv-resume-screen

| 项 | 值 |
|---|---|
| 仓库 | https://github.com/zai-org/GLM-skills（477★，Apache-2.0，最近提交 2026-04-15） |
| Skill | `skills/glmv-resume-screen/`：`SKILL.md`（7,291 B）+ `scripts/resume_screen.py`（12,307 B），文件树已核实 |
| 能力 | 调智谱 GLM-V 多模态模型批量筛简历（本地 PDF 逐页转 base64 图片喂模型，URL 支持 pdf/docx/txt），输出 Markdown 通过/不通过表 |

**不准入理由**（三条，按权重排序）：

1. **与现有管线功能重复且更弱**：本项目已有「规则筛选 + LLM 语义分（影子模式可校准）+ 事件溯源留痕」的完整链路；该 Skill 只产出一张 Markdown 表，无状态机、无留痕、无去重，接进来反而是降级；
2. **引入新的外部依赖与凭据**：要求 `ZHIPU_API_KEY`、简历原文（含 PII）要发给第三方多模态端点——与本项目刚做完的隐私收口（软删 + 到期抹除，见 `service/privacy.py`）方向相反；
3. **维护活跃度一般**：仓库整体最近提交停在 2026-04，单 Skill 无独立 issue 跟踪。

**可借鉴的一点**（不装也拿走）：其 SKILL.md 里的输出纪律——「筛选结果必须完整展示，不许只说『筛选完成』」——与我们 `docs/ops/unattended-protocol.md` 的「结果必须可核验」一致，已体现在 reporting 端点的设计里。

### 1.3 淘汰的候选（记录在案，防止重复检索）

| 候选 | 淘汰原因 |
|---|---|
| anthropics/skills、travisvn/awesome-claude-skills | 目录型仓库，无与本项目直接相关的 PG/招聘 Skill |
| 各种 "awesome-*-skills" 聚合 | 无具体可验收的 SKILL.md，只是链接列表 |

---

## 二、PostgreSQL 只读审计（按准入 Skill 的规范执行）

### 2.1 基线（2026-11-15，`hr_ai_robot` 库）

表统计（`pg_stat_user_tables`）：

| 表 | 活行 | seq_scan | idx_scan | 判读 |
|---|---:|---:|---:|---|
| events | 279 | 38 | 113 | 索引为主 |
| messages | 141 | 129 | 159 | 小表，seq 占比高属正常 |
| candidates | 64 | 192 | 297 | 小表，seq 属正常 |
| email_threads / positions / supervisors | 20 / 5 / 3 | — | — | 微型表，全表扫是最优解 |

扩展：仅 `plpgsql 1.0`。**pg_stat_statements 未启用**（官方 alpine 镜像默认不带，需改 `shared_preload_libraries` 并重启；记入 backlog，本轮不动——当前数据量用 EXPLAIN 抽查足够）。

未索引外键（标准审计 SQL 查出 3 个）：

```
email_threads.position_id
messages.position_id
messages.supervisor_id
```

### 2.2 关键决策：这 3 个外键**不补索引**

按 Skill 规范第 1 条，先查代码里是否真的按这些列过滤：`grep` 全仓 `repository/ service/ model/`，**没有任何查询以 `messages.position_id` / `messages.supervisor_id` / `email_threads.position_id` 为过滤条件**（消息按 `candidate_id` / `thread_key` / 状态取，线程按 `token` / `counterpart_email` 取，均有索引）。缺索引的外键只在「按父表删除时级联找子行」才花钱，本项目全是 `ON DELETE SET NULL` 且几乎不删父行。**结论：见缺不补，记录在案。**

### 2.3 热查询 EXPLAIN 现状（均命中既有索引）

| 查询 | 命中索引 |
|---|---|
| 待派发名单（status + position，按 score 排序） | `ix_candidates_status_position_id` / `ix_candidates_position_status_score` |
| 排期冲突（department + interview_time + status IN） | `ix_candidates_interview_time`（部分索引） |
| 候选人留痕（candidate_id 取 messages） | `ix_messages_candidate_id` |

当前 64 行规模下三条都是毫秒级——但排期冲突查询在「候选人量级上来之后」会退化成扫全部有时间戳的行再按部门/状态过滤，这是唯一值得预防性加固的点。

### 2.4 10 万行 A/B 对照（hr_ai_robot_test，perf_probe 表，已清理）

造 100,000 行（技术部占 1/5，有时间戳的占 1/3，目标状态占 1/7），同一查询三种索引形态对照（EXPLAIN ANALYZE BUFFERS）：

| 索引形态 | cost | Heap Blocks | Buffers |
|---|---:|---:|---:|
| 基线（仅 `interview_time` 单列部分索引） | 4.79..207.43 | **66** | 68 |
| 两列复合 `(department, interview_time)` | 4.42..51.66 | **66（没降）** | 68 |
| 三列复合 `(department, interview_time, status)` ← 采纳 | 8.61..16.34 | **10** | 14 |

**关键发现**：两列形态 cost 降了 75% 但堆块一个没少——`status IN (...)` 没进 Index Cond，仍要回表逐行验状态；把 `status` 也放进键之后才真减堆访问（66→10）。这正是 Skill 规范第 3 条「看 Heap Blocks 不看 cost」的实证。

### 2.5 落地：迁移 `0007_conflict_lookup_index`

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_candidates_dept_time_status
ON candidates (department, interview_time, status)
WHERE interview_time IS NOT NULL AND deleted_at IS NULL
```

- 部分索引谓词与 `repository/candidate.py::list_interview_conflicts` 的查询谓词**逐字对齐**（规范第 2 条）；
- `autocommit_block()` 执行 CONCURRENTLY；`IF NOT EXISTS` 幂等；downgrade 用 `DROP INDEX CONCURRENTLY`；
- 模型 `model/candidate.py` 的 `__table_args__` 同步登记（测试库按模型建表，两侧必须一致）；
- 活跃行不进索引（`interview_time IS NULL` 的行占大多数），索引体积最小化。

**验证**：`alembic upgrade head` 成功；`pg_indexes` 已见该索引；**全量回归 424 用例全绿**；perf_probe 探针表已删除。

### 2.6 Backlog（明确不做 / 下次再说）

| 项 | 原因 |
|---|---|
| pg_stat_statements | 需改 `shared_preload_libraries` + 重启容器；当前量级 EXPLAIN 抽查足够 |
| 3 个未索引外键补索引 | 无对应查询形态（§2.2）；若未来加「按职位拉全部消息」类接口再补 |
| 表分区 / vacuum 调参 | 最大表 279 行，无意义 |

---

## 附：复现命令

```bash
# 未索引外键
docker exec pgsql psql -U postgres -d hr_ai_robot -c "
SELECT c.conrelid::regclass, a.attname FROM pg_constraint c
JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey)
WHERE c.contype='f' AND NOT EXISTS (
  SELECT 1 FROM pg_index i WHERE i.indrelid=c.conrelid AND a.attnum=ANY(i.indkey));"

# 迁移与验证
.venv/Scripts/python.exe -m alembic upgrade head
docker exec pgsql psql -U postgres -d hr_ai_robot -c \
  "select indexname from pg_indexes where indexname='ix_candidates_dept_time_status';"
```
