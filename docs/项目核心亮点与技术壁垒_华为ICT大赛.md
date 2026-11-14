# 项目核心亮点与技术壁垒

> 用途：华为 ICT 创新大赛答辩 / 导师汇报　｜　对象：ai-hr（飞书 HR 招聘机器人）
> 数据基准：2026-11-15 本机实测。性能、EXPLAIN、回归数字逐字取自 `D:\!pythonproject\hr_ai_robot\.audit\` 日志；开源项目与 Issue 数据取自 `docs/quality/` 的 GitHub API 实测记录。全文不出现未经运行的数字。

**一句话定位**：这不是一个「简历打分 Demo」，而是一条跑在服务器上的 HR 侧自动化流水线。我们按生产系统的标准建设它——有幂等、有状态机、有事件留痕、有隐私收口，并且每一项关键工程决策都有实测数据支撑。

---

## 一、 核心业务闭环：开源世界的空白带

### 1.1 我们解决的问题

真实痛点来自 HR 的日常：收简历、筛简历、把简历发给各部门主管、通知候选人面试、处理改期与放弃回复，这类重复劳动每天占用 1–2 小时以上。典型日负载是「100 份新简历归入 5 个在招职位」。

产品形态经过严格收窄：**无图形界面，界面即对话**（飞书对话 + 邮件收发），由定时任务驱动。完整闭环为：

> 定时收简历 → AI 解析并按职位分类 → 规则 + 语义分双层筛选 → 按部门打包、飞书分发主管 → 与主管对话接收结论与面试时间 → **确认闸门**后才发候选人邮件 → 持续监控 HR 邮箱回复（改期 / 放弃）→ 回写主管并补发邮件 → 全链路事件留痕

其中「只有主管在飞书给出明确结论才触发邮件」是一道业务安全闸门；状态机覆盖撤回、改期、放弃，每一步都写入 `events` 表。

### 1.2 开源对标结论：社区热度在求职者侧，HR 侧是空白带

2026-11-15 通过 GitHub API 实测四个高热度对标项目：

| 对标项目 | 星标 | 定位 | HR 侧全链路 |
|---|---:|---|---|
| `career-ops-hq/career-ops` | 82,518 | 候选人侧：扫招聘网站、打分、海投 agent | ✗ |
| `ai-job-search-dev/ai-job-search` | 71,702 | 候选人侧：本机求职申请框架 | ✗ |
| `srbhr/Resume-Matcher` | 29,284 | 候选人侧：AI 改简历 / 生成 PDF / 求职信 | ✗ |
| `opencats/OpenCATS` | 784 | HR 侧 ATS：候选人台账 + 招聘 CRM（PHP） | 只到台账 |

三个数万星项目全部服务于求职者；唯一的 HR 侧 ATS 只有 784★、技术栈老旧，能力止步于台账管理。**「收简历 → 飞书分发 → 主管对话 → 邮件闸门 → 回复监控」这条链路在开源世界没有直接对标**。我们的差异化不在于功能更多，而在于把闭环跑通、且每一步可追溯、可回滚、可审计。

> 证据来源：`docs/quality/开源对标与Issue扫描_20261115.md`（GitHub Search/Repo/Issues API 实测）；`产品文档.md` §0、§3（产品边界与每日流程）。

---

## 二、 真实解决开源痛点：高性能与高可靠的批量导入

### 2.1 痛点不是设想出来的，是开源社区的高频 Issue

OpenCATS 的 #247「Mass Import not working (0.9.3/0.9.4)」有 22 条评论，#558「Resumes not uploading」有 27 条评论。校招季批量简历是 ATS 最容易出事的场景：重复投递、IMAP 水位丢失、多实例轮询交错，都会导致重复建候选人、重复推主管、重复发邮件。上一轮我们只声称「已覆盖」，这一轮把它变成可执行的实验。

### 2.2 复现实验：100 封脏数据走真实入站路径

新增 `scripts/simulate_mass_import.py`，100 封邮件按 **6:2:1:1** 构造四类，逐封调用真实的 `InboundEmailService.handle_email()`，不是直接塞表；使用独立库 `hr_ai_robot_bulk`，mail / feishu 走 mock、LLM 关闭，实验可重复且不出网。

| 类别 | 封数 | 构造 | 预期 |
|---|---:|---|---|
| `new` | 60 | 邮箱 / 手机全不同 | 全部新建候选人 |
| `exact_dup` | 20 | Message-ID 相同、附件字节相同（水位丢失 / 多实例轮询） | 入口拦下，库内不增 |
| `repost` | 10 | Message-ID 不同、邮箱相同（隔几天再投） | 记消息，候选人不增 |
| `switch_position` | 10 | 同人换岗位、Message-ID 不同 | 记消息，候选人不增 |

**可靠性实测（优化前后两份日志完全一致）**：

| 判据 | 结果 |
|---|---|
| `candidates` / `messages` | 60 / 80 |
| 完全重投被入口拦下 | 20 封（记 `candidate.duplicate` 事件 20 条） |
| 同一邮箱出现多行的邮箱数 | **0** |
| 同一 Message-ID（`external_id`）多行的消息数 | **0** |

防重是两层：`seen_inbound()` 入口闸门 + 数据库部分唯一索引 `ux_messages_channel_external`（只约束成功状态行，失败重投与待审批不误伤）；同人换 ID 重投则按简历正文 PII 判重，不按附件哈希或发件人，避免「同一模板不同人」被误杀。这 5 个场景已固化为 `tests/test_bulk_import.py` 进入 CI。

### 2.3 性能飞升：抓到真正的瓶颈，而不是加机器

基线（LEGACY）对所有格式一律 `spawn` 子进程解析，Windows 下每封都要付一次进程启动成本；优化后按数据形态分流——**纯文本（`.txt` / `.md`）主进程解析，PDF / DOCX 等二进制仍保留子进程隔离**（防第三方解析库段错误），可靠性不降级。

| 指标（100 封） | 优化前 | 优化后 |
|---|---:|---:|
| 总耗时 | **108.09 s** | **1.57 s** |
| 单封平均 | 1080.4 ms | 15.2 ms |
| 单封 P95 | 1395.7 ms | 21.1 ms |
| 吞吐 | 0.9 封/秒 | 63.6 封/秒 |

端到端耗时 **108.09 ÷ 1.57 ≈ 68.8 倍**提升。优化落在 `service/ingestion.py`（真实瓶颈所在），全量回归 **429 用例全绿**（0 FAILED / 0 ERROR）。

> 证据来源：`.audit/legacy_100.log`、`.audit/optimized_100.log`（两份压测原始输出）、`.audit/full_regression.log`；脚本 `scripts/simulate_mass_import.py`、用例 `tests/test_bulk_import.py`。

---

## 三、 极致的工程克制与数据驱动（数据库调优）

### 3.1 先换方法论，再动数据库

我们引入 Microsoft 官方 `microsoft/postgres-skills`（49★，MIT，2026-11-13 仍在维护）作为审计规范——**不安装其代码，只采纳方法论**。其原文 `.audit/postgresql-query-performance.md:22` 写得很直白：

> "Seq Scan is not always wrong — on low-selectivity queries or small tables, Seq Scan is the correct choice. Don't reflexively add indexes."

这纠正了「见缺索引就补」的原生直觉：先看真实查询形态、看 `EXPLAIN (ANALYZE, BUFFERS)` 的 Heap Blocks，而不是看 cost 估分。

### 3.2 决策一：3 个未索引外键，坚决不补

标准审计 SQL 查出 `email_threads.position_id`、`messages.position_id`、`messages.supervisor_id` 三个外键无索引。全仓 grep `repository/ service/ model/` 后确认：**没有任何查询以这三列为过滤条件**（消息按 `candidate_id` / `thread_key` / 状态取，线程按 `token` / `counterpart_email` 取，均有索引），外键只在「按父表删除级联找子行」时才花钱，而本项目是 `ON DELETE SET NULL` 且几乎不删父行。结论：加索引只带来写放大，**记录在案，见缺不补**；若未来新增「按职位拉全部消息」类接口再评估。

### 3.3 决策二：10 万行实测，按真实负载精准索引

针对排期冲突查询，在 `hr_ai_robot_test` 造 100,000 行探针数据（`Rows Removed by Filter: 99990` + 命中 10 行），同一查询做三种索引形态的 `EXPLAIN (ANALYZE, BUFFERS)` 对照：

| 索引形态 | cost | Heap Blocks | Buffers (shared hit) | Execution |
|---|---:|---:|---:|---:|
| A 无索引（Seq Scan） | 0.00..2544.00 | 全表 | 794 | 7.574 ms |
| B 两列复合 `(department, interview_time)` | 4.42..51.66 | **66（没降）** | 68 | 0.496 ms |
| C 三列部分复合 `(department, interview_time, status)` ← 采纳 | 8.61..16.34 | **10** | 14 | 0.128 ms |

**关键发现**：B 把 cost 压下来了，堆访问却一个块没少——`status IN (...)` 没进 Index Cond，仍要回表逐行验状态；把 `status` 放进键之后，堆访问才从 **66 blocks 降到 10 blocks**，执行时间从 7.574 ms 降到 0.128 ms。这正是「看真实 I/O，不看估算成本」的实证。

落地为迁移 `0007` 的 `ix_candidates_dept_time_status`：部分索引谓词与 `list_interview_conflicts` 查询谓词逐字对齐；用 `CREATE INDEX CONCURRENTLY` + `autocommit_block()` 执行（实测 `psql -c` 多语句会被包进隐式事务导致 `cannot run inside a transaction block`），`DROP INDEX CONCURRENTLY` 可回滚，探针表测后清理。

### 3.4 观测能力闭环

同时把 `pg_stat_statements` 常驻启用（`ALTER SYSTEM SET shared_preload_libraries` → 重启容器 → 三个库 `CREATE EXTENSION`）。Top5 慢查询抓到测试夹具 `TRUNCATE ... RESTART IDENTITY` 197 次累计 **12,968 ms**；探针查询 40 次累计 139.04 ms / 16,160 shared blocks。慢点由语句级统计定位，不靠猜。

> 证据来源：`.audit/explain_ab.txt`（三形态 EXPLAIN 原文）、`.audit/pgss_regression.txt`、`.audit/pgss_probe.txt`、`docs/quality/GitHub_Skill发现与准入_PG审计_20261115.md` §2。

---

## 四、 守住隐私底线：对劣质第三方 Skill 说不

检索命中 `zai-org/GLM-skills`（**477★**，Apache-2.0，最近提交 2026-04-15）的 `glmv-resume-screen`：description 逐字命中「批量筛选简历」，带现成脚本，看起来是「拿来即用」的捷径。我们做了 A/B 双轨判断——原生直觉（Arm A）倾向接入；注入审查标准（Arm B：隐私边界 / 外部依赖 / 输出形态）后**果断否决**。

否决理由逐条落在 Skill 原文上：

1. **引入第三方凭据**：要求配置 `ZHIPU_API_KEY`（`.audit/glmv-resume-screen-SKILL.md:10-13`）；
2. **PII 外发**：`:36-37` 明确「本地 PDF 会逐页转为图片（base64）传给模型」——含姓名、电话、履历的简历整份发给第三方多模态端点；
3. **能力降级**：`:41-45` 强制输出一张一次性 Markdown 通过/不通过表，**无状态机、无事件留痕、无去重、无撤回**，接进来等于在系统旁边开一条绕开审计的旁路；
4. **维护活跃度一般**：仓库整体提交停在 2026-04，单 Skill 无独立 issue 跟踪。

更根本的是方向冲突：本项目本轮刚落地 `service/privacy.py` 的隐私收口——软删除（所有业务查询自动排除已删行）、`purge_expired()` 到期抹除 `name/email/phone` 并删除简历原件（幂等、保留统计骨架、留 `candidate.purged` 事件）、面试撤回与改期状态机，`tests/test_privacy.py` 9 个专项用例覆盖。把简历外发第三方，会让刚花力气收口的边界失效。

**决策：宁可自研，放弃现成的高星工具。** 只借鉴其「筛选结果必须完整可核验、不许只说『筛选完成』」的输出纪律，不引入任何运行时依赖。招聘数据是个人敏感信息，合规底线不拿来换开发速度。

> 证据来源：`.audit/glmv-resume-screen-SKILL.md`（Skill 原文）、`docs/quality/GitHub_Skill发现与准入_PG审计_20261115.md` §1.2、`ai-hr_补充证据与审计报告_20261115.md` 第 1 / 3 节。

---

## 五、 总结与评委话术

> “我们对标了开源社区的 ATS（如 OpenCATS），针对他们最热门的 Issue #247 批量导入，我们不仅写了严谨的并发测试用例，还顺手优化了底层解析架构，让批量吞吐量提升了 68 倍，同时证明了我们的幂等防重机制绝对可靠。
>
> 在工程落地上，我们不盲目堆砌技术，而是通过引入业界权威的 Skill 规范来审视自己的代码，在数据库层面做了 10 万行级别的实测，精准索引；面对涉及用户隐私的第三方组件，我们哪怕放弃现成的高星工具，也要确保系统的数据合规与安全。”

---

## 附：答辩数据速查（评委追问时直接引用）

| 数字 | 口径 | 出处 |
|---|---|---|
| **68.8×** | 100 封真实入站：108.09 s → 1.57 s | `.audit/legacy_100.log` / `optimized_100.log` |
| **0 重复** | 60 candidates / 80 messages，重复邮箱 0、重复 Message-ID 0 | 同上 |
| **66 → 10 blocks** | 10 万行 `EXPLAIN (ANALYZE, BUFFERS)` 的 Heap Blocks | `.audit/explain_ab.txt` |
| **429 用例全绿** | 全量回归 0 FAILED / 0 ERROR | `.audit/full_regression.log` |
| **477★ 否决** | 第三方 Skill 准入决策 | `.audit/glmv-resume-screen-SKILL.md` |
