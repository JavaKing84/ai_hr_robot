# ai-hr｜飞书招聘协调机器人

> 不是 ATS，也不是「AI 筛简历工具」，而是把 HR 与主管之间的招聘协调工作交给飞书机器人。
>
> 简历从邮箱进来 → 机器人筛选 → 按部门派给主管 → 主管在飞书说一句话给出名单和时间 → 机器人发面试邮件、处理改期和放弃，全程留痕。

---

## 1. 项目定位

### 1.1 一句话

给 50–500 人、以飞书为主要办公工具、没有 ATS 的公司，做一个**招聘协调自动化层**。

### 1.2 产品形态

- 形态：服务器上定时运行的 AI Agent，没有独立图形界面。
- 界面：飞书对话（内部）+ 邮件（外部）。
- 驱动：定时任务 + 事件触发（主管回复、候选人回信、HR 确认）。
- 部署：一台服务器 + 一个 HR 邮箱 + 一个飞书自建应用。

### 1.3 核心价值

1. HR 少做重复劳动。
2. 主管不用学新系统，在飞书说人话即可。
3. 候选人只收邮件，不需要注册任何平台。
4. 每一步有记录，出问题能追溯。

### 1.4 明确不做

不做 Web / 小程序 / APP 界面，不做 ATS 状态看板，不做笔试、测评、一面/二面轮次管理，不做面试官评价与评分，不做人才库共享与管理员角色，不做候选人自助选时门户，不做被淘汰候选人的自动感谢信。

---

## 2. 关键能力

| 能力 | 说明 | 主要开关 |
|---|---|---|
| 多入口收简历 | HR 邮箱 IMAP 增量拉取；PDF / DOCX / TXT 解析；邮件正文兜底；飞书群文件直接入库 | `MAIL_MODE` |
| 去重与分流 | 按邮箱、电话、简历哈希去重；主管回复邮件、候选人回信自动分流 | 无 |
| AI 解析归位 | LLM 结构化抽取 + 规则兜底 + 职位同义词匹配；低置信度转待复核 | `LLM_MODE`、`config/aliases.yaml` |
| 规则筛选 | 硬性条件优先、加权打分、语义分融合；硬条件不过但语义分高转「待复核」 | `SEMANTIC_SHADOW=false` |
| 可解释淘汰 | 每份简历有条件命中明细、综合分、亮点/风险/追问点 | 无 |
| 按部门分发 | 按职位打包 zip；摘要 + 文件都发主管绑定的部门群；可选邮件副本 | `FEISHU_PUSH_TARGET=group` |
| 主管自由对话 | 安排、改期、确认、取消、淘汰、查询、绑定/解绑；姓名必须落名单 | 无 |
| 飞书新增部门 | 在部门群说「新增部门：市场部…」，HR 回复「确认部门」后自动写入 `config/departments.d/`，并绑定该群与主管 | 无 |
| 缺信息只追问 | 缺姓名、缺时间、名字不唯一时只问不猜 | 无 |
| 面试通知确认闸门 | 通知先挂起，HR 回复「确认」后才真正发邮件 | `INTERVIEW_NOTICE_REQUIRE_CONFIRM=true` |
| 面试通知邮件 | 岗位、时间、地点、联系人、回复方式；附 `.ics` 日历文件 | 无 |
| 候选人回信处理 | 确认 / 改期 / 放弃；改期必须主管点头；放弃必须通知主管 | 无 |
| 主动跟进 | 面试通知挂起超 2 小时提醒 HR；面试前 24h / 1h 邮件提醒 | `INTERVIEW_CONFIRM_TIMEOUT_HOURS`、`FOLLOWUP_POLL_MINUTES` |
| 失败告警与退信 | 发送失败飞书告警 HR；自动识别退信并关联候选人；补发有次数上限 | `OUTBOUND_MAX_RETRY` |
| 隐私脱敏 | 外部模型调用前脱敏手机号、座机、邮箱、身份证、住址；本地模型可跳过 | `LLM_MODE=local` |
| 权限与隔离 | 首次绑定需 HR 确认；主管只能操作本部门；跨部门指令拒绝；提示注入防护 | `SUPERVISOR_BINDING_REQUIRE_HR_CONFIRM` |
| 高危动作确认 | 批量淘汰达到阈值需二次确认 | `BATCH_REJECT_CONFIRM_THRESHOLD=3` |
| 筛选质量评估 | 用真实业务结果反推 precision / recall / 误杀率，按学历、部门分组审计 | `/recruitment/screening/evaluation` |
| 配置与审计 | 新增部门/职位不改代码；事件、消息、邮件线程全留痕 | `config/positions.yaml` |
| 启动迁移与多副本互斥 | 启动自动 `alembic upgrade head`；定时任务套 PG 咨询锁 | `AUTO_MIGRATE=true` |

---

## 3. 飞书群拓扑

推荐部署成「一个 HR 协调群 + 每个部门一个群」：

```text
┌─────────────────────────────────────────────┐
│ HR 协调群：HR + 机器人                      │
│  - 面试通知待确认                           │
│  - 发送失败 / 退信 / 待确认超时告警          │
│  - 每日摘要                                 │
└─────────────────────────────────────────────┘
                    │
      ┌─────────────┴─────────────┐
      ▼                           ▼
┌───────────────────────┐   ┌───────────────────────┐
│ 技术部群：主管 + 机器人 │   │ 产品部群：主管 + 机器人 │
│  - 技术部简历包摘要+zip │   │  - 产品部简历包摘要+zip │
│  - 排期 / 改期 / 回执   │   │  - 排期 / 改期 / 回执   │
└───────────────────────┘   └───────────────────────┘
                    │
                    ▼
           ┌─────────────────┐
           │ 候选人：只走邮件 │
           └─────────────────┘
```

### 3.1 路由规则

| 消息 | 发往 |
|---|---|
| 部门简历包摘要 + zip | 该部门主管绑定的群 |
| 主管追问、面试回执、改期确认、淘汰回执、岗位草稿确认 | 该主管绑定的群 |
| 面试通知确认、异常告警、每日摘要 | `FEISHU_HR_CHAT_ID` |
| 主管已绑定账号但未绑定群 | 私聊该主管 |
| 主管完全未绑定 | 不发简历包，告警 HR，候选人停在待派发 |
| 候选人 | 只走邮件 |

### 3.2 配置步骤

1. 建 HR 协调群，拉机器人 + HR，把群 `chat_id` 填到 `FEISHU_HR_CHAT_ID`。
2. 建技术部群、产品部群，各拉机器人 + 对应主管。
3. 让每个主管在**自己部门群**里说一句「绑定技术部」。
4. HR 在 HR 群回复「同意绑定技术部」，绑定生效。

绑定后系统记住该群，后续该部门的文本和文件都发这里。绑错了需要先「解绑技术部」再重新绑定。

### 3.3 以后新增部门

不用手改 `positions.yaml`，直接在新建的部门群里发：

```text
新增部门：市场部
主管：王芳
岗位：市场运营专员，招 1 人
要求：本科以上，3 年市场运营经验，会活动策划、渠道投放、数据分析
```

机器人生成部门草稿并转给 HR；HR 回复「确认部门」后：

- 写入 `config/departments.d/市场部.yaml`；
- 创建 `supervisors` 记录，绑定该群与申请人；
- 下一轮收简历开始生效，简历包自动进这个群。

如果由 HR 发起，确认后还需要把机器人和主管拉进市场部群，由主管在群里说「绑定市场部」完成群绑定。

HR 回复「取消部门」则作废，现有配置不动。部门已存在时，机器人会提示改为「新增岗位」。

---

## 4. 业务闭环

```text
HR 邮箱 / 招聘平台转发 / 飞书群文件
        │
        ▼
   收简历 → 解析归位 → 规则筛选
        │
        ▼
   按部门打包 zip + 摘要 → 飞书发主管（部门群）
        │
        ▼
   主管在飞书 / 邮件回复：名单 + 时间
        │
        ▼
   机器人解析 → HR 确认闸门 → 发面试邮件（附 .ics）
        │
        ▼
   候选人回信：确认 / 改期 / 放弃
        │
        ▼
   机器人同步主管 → 主管确认 → 补发邮件
        │
        ▼
   事件留痕 + 每日摘要 + 面试提醒
```

### 4.1 内部状态

`received`、`parsed`、`screened_passed`、`screened_rejected`、`needs_review`、`dispatched`、`supervisor_feedback`、`interview_notified`、`interview_pending_confirm`、`reschedule_pending`、`declined`、`completed`。

---

## 5. 架构分层

```text
HTTP / 定时任务 / 飞书 webhook
        │
        ▼
middlewares：请求编号 / 访问日志 / 统一报错
        │
        ▼
api/v1：只收参数、注入依赖
        │
        ▼
service：业务编排（筛选、分发、对话、通知、跟进、评估）
        │
        ├──────────────┐
        ▼              ▼
repository：查库写库   client：飞书 / 邮件 / LLM / 简历解析
        │              │
        ▼              ▼
model：表结构          config/ + prompt/
```

依赖单向：`api → service → repository → model`。所有出网动作只在 `client/`，`core/`、`schema/` 是全层共用的底座。

---

## 6. 目录结构

```text
.
├── README.md
├── AGENT.md                        # 边界、环境、配置、纪律
├── pyproject.toml / uv.lock        # 依赖与锁定版本
├── Dockerfile / docker-compose.yml # 镜像与本地 PG
├── .env.example / .env             # 环境变量模板与本地配置
├── migrations/                     # Alembic：0001 ~ 0007
│
├── api/v1/                         # 接口层
│   ├── recruitment.py              # 触发闭环、导入、查询、统计、评估、异常
│   ├── feishu.py                   # 飞书回调
│   ├── email.py                    # 手动收信 / 自检 / 模拟来信
│   ├── ops.py                      # 漏斗 / Prometheus 指标
│   └── router.py
│
├── factory/                        # 应用装配与定时任务
│   ├── app.py
│   ├── lifespan.py                 # 启动迁移、入站轮询、每日闭环、跟进任务
│   ├── middleware.py
│   └── routers.py
│
├── middlewares/                    # 请求编号、访问日志、统一异常
├── schema/                         # Pydantic 数据契约
├── service/                        # 业务编排
│   ├── orchestrator.py             # 每日闭环总指挥
│   ├── ingestion.py                # 收简历、去重、入库
│   ├── extraction.py               # LLM + 规则抽取
│   ├── normalize.py                # 同义词与字段归一
│   ├── screening.py                # 硬性条件 + 加权 + 语义分
│   ├── notification.py             # 分发、通知、回执、告警、路由
│   ├── feedback.py                 # 主管对话与候选人回信
│   ├── job_intake.py               # 岗位需求草稿与确认
│   ├── department_intake.py        # 飞书新增部门草稿与确认
│   ├── agent.py                    # 自然语言助手
│   ├── inbound_email.py            # 邮件分流
│   ├── email_threading.py          # 邮件线程匹配
│   ├── feishu_polling.py           # 多群入站轮询
│   ├── calendar.py                 # .ics 生成与面试提醒
│   ├── privacy.py                  # PII 脱敏
│   ├── evaluation.py               # 筛选质量评估
│   └── reporting.py                # 每日摘要
│
├── model/                          # 表结构：候选人 / 职位 / 主管 / 消息 / 事件 / 邮件线程
├── repository/                     # 只查库写库
├── client/                         # 飞书 / 邮箱 / LLM / 简历解析
├── core/                           # 配置、数据库、日志、锁、时间解析、进程隔离
├── config/
│   ├── settings.py
│   ├── positions.yaml              # 部门、职位、主管、筛选规则
│   ├── aliases.yaml                # 同义词
│   ├── departments.d/              # 飞书新增部门生成的草稿（确认后生效）
│   └── templates/                  # 飞书 / 邮件模板
├── prompt/                         # 抽取与筛选提示词
├── scripts/                        # 演示、导入、评估、运维脚本
├── tests/                          # pytest 用例与测试数据
└── var/                            # 运行时产物（gitignore）
```

---

## 7. 快速开始

### 7.1 安装依赖

```bash
uv sync
```

没有 uv 时先装：

```powershell
winget install --id=astral-sh.uv -e
```

### 7.2 准备数据库

只支持 PostgreSQL。可以用本机 Docker：

```bash
docker compose up -d postgres
```

也可以直接用云数据库或已有 PostgreSQL。连接串示例：

```ini
DATABASE_URL=postgresql+asyncpg://用户名:${DB_PASSWORD}@数据库地址:5432/hr_ai_robot
```

密码不写进配置文件，运行时用环境变量提供：

```powershell
$env:DB_PASSWORD="你的密码"
```

云数据库需要：

- 开启公网访问或 VPN；
- 把本机公网 IP 加入白名单/安全组；
- 账号有建表、读写权限；测试自动建库还需要 `CREATEDB`。

### 7.3 配置 `.env`

```bash
cp .env.example .env
```

最小可运行配置：

```ini
DATABASE_URL=postgresql+asyncpg://用户名:${DB_PASSWORD}@数据库地址:5432/hr_ai_robot
FEISHU_MODE=mock
MAIL_MODE=mock
LLM_MODE=off
SCHEDULER_ENABLED=true
```

接入真实飞书时：

```ini
FEISHU_MODE=live
FEISHU_APP_ID=cli_xxx
FEISHU_APP_SECRET=xxx
FEISHU_PUSH_TARGET=group
FEISHU_CHAT_ID=oc_xxx          # 兜底群
FEISHU_HR_CHAT_ID=oc_xxx       # HR 协调群
HR_FEISHU_OPEN_ID=ou_xxx       # HR 的飞书 open_id
```

### 7.4 建表

```bash
uv run alembic upgrade head
uv run alembic current
```

应用启动时也会自动迁移，`AUTO_MIGRATE=true` 默认开启，多副本用咨询锁互斥。

### 7.5 灌入职位与主管

```bash
uv run python scripts/seed.py
```

`seed.py --reset` 会清空并重建业务表，目标库名必须以 `_test` 或 `_e2e` 结尾，否则直接拒绝执行。

### 7.6 跑通闭环（全 mock）

```bash
uv run python scripts/demo.py
```

正常输出类似：`收到 6 份｜通过 5｜淘汰 1`，并打印主管收到的飞书文本与压缩包名。

### 7.7 起服务

```bash
uv run python -m core.main
# 或热重载：
uv run uvicorn core.main:app --reload --port 8000
```

验证：

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/api/v1/recruitment/positions
```

接口文档：`http://127.0.0.1:8000/docs`。

`/health` 会真的连一次数据库：库不可用时返回 503，并带 `database_error`；库正常时返回延迟。配置加载失败但库正常时返回 `degraded`。

### 7.8 业务接口鉴权

除 `/health` 和 `/api/v1/feishu/webhook` 外，业务接口都需要令牌：

```bash
curl -H "X-API-Token: $API_TOKEN" http://127.0.0.1:8000/api/v1/recruitment/stats
# 或
curl -H "Authorization: Bearer $API_TOKEN" http://127.0.0.1:8000/api/v1/ops/funnel
```

`API_TOKEN` 留空时启动会打警告，且只在 `ENVIRONMENT=dev` 下放行。

---

## 8. 关键配置

| 变量 | 作用 | 默认 |
|---|---|---|
| `DATABASE_URL` | PostgreSQL 连接串，支持 `${DB_PASSWORD}` 占位 | 无 |
| `FEISHU_MODE` | `mock` / `live` / `off` | `mock` |
| `FEISHU_PUSH_TARGET` | `group` 群推送 / `user` 私聊 | `group` |
| `FEISHU_CHAT_ID` | 兜底群 chat_id | 空 |
| `FEISHU_HR_CHAT_ID` | HR 协调群 chat_id | 空 |
| `HR_FEISHU_OPEN_ID` | HR 的飞书 open_id | 空 |
| `INTERVIEW_NOTICE_REQUIRE_CONFIRM` | 面试通知是否等 HR 确认 | `true` |
| `SUPERVISOR_BINDING_REQUIRE_HR_CONFIRM` | 首次绑定是否需 HR 确认 | `true` |
| `BATCH_REJECT_CONFIRM_THRESHOLD` | 批量淘汰二次确认阈值 | `3` |
| `INTERVIEW_CONFIRM_TIMEOUT_HOURS` | 待确认超时提醒 | `2` |
| `OUTBOUND_MAX_RETRY` | 失败出站自动补发上限 | `2` |
| `FOLLOWUP_POLL_MINUTES` | 超时/提醒扫描间隔，0 关闭 | `15` |
| `MAIL_MODE` | `mock` / `live` / `off` | `mock` |
| `LLM_MODE` | `auto` / `live` / `off` / `local` | `auto` |
| `LLM_PROVIDERS` | 多供应商降级链（JSON 数组） | 空 |
| `SEMANTIC_SHADOW` | 语义分只留痕、不参与判定 | `false` |
| `API_TOKEN` | 业务接口令牌 | 空 |
| `AUTO_MIGRATE` | 启动自动迁移 | `true` |

---

## 9. 主要接口

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/v1/recruitment/run` | 手动触发一轮完整闭环 |
| POST | `/api/v1/recruitment/ingest` | 导入简历文件 |
| POST | `/api/v1/recruitment/ingest/text` | 导入简历纯文本 |
| GET | `/api/v1/recruitment/candidates` | 查询候选人 |
| GET | `/api/v1/recruitment/candidates/{id}` | 候选人详情 |
| GET | `/api/v1/recruitment/candidates/{id}/events` | 候选人事件流水 |
| GET | `/api/v1/recruitment/stats` | 运营漏斗 |
| GET | `/api/v1/recruitment/screening/evaluation` | 筛选质量评估 |
| GET | `/api/v1/recruitment/anomalies` | 发送失败 / 退信 / 待确认超时 |
| GET | `/api/v1/recruitment/events` | 全局事件 |
| GET | `/api/v1/recruitment/messages` | 收发留痕 |
| GET | `/api/v1/recruitment/positions` | 在招职位与主管映射 |
| GET | `/api/v1/ops/funnel` | 漏斗原始 JSON |
| GET | `/api/v1/ops/metrics` | Prometheus 文本指标 |
| POST | `/api/v1/email/poll` | 手动收信 |
| POST | `/api/v1/email/test` | 发送通道自检邮件 |
| POST | `/api/v1/feishu/webhook` | 飞书事件回调 |
| GET | `/health` | 健康检查（含数据库连通性） |

---

## 10. 测试

当前全量 **465 个用例：464 通过、1 跳过、0 失败**（2026-11-20）。

```powershell
$env:DB_PASSWORD="你的密码"
$env:TEST_PG_AUTOSTART="0"
uv run pytest -q
```

测试库不用手工建：`conftest.py` 会根据 `DATABASE_URL` 推导出 `_test` 库并自动创建（账号需有 `CREATEDB`）。也可以显式指定：

```powershell
$env:TEST_DATABASE_URL="postgresql+asyncpg://用户名:${DB_PASSWORD}@数据库地址:5432/hr_ai_robot_test"
uv run pytest -q
```

注意事项：

- 测试会 **TRUNCATE 表**，`TEST_DATABASE_URL` 绝不能指向正式库。
- 测试库名必须以 `_test` 或 `_e2e` 结尾，这是硬护栏。
- 远程测试库会有明显网络延迟，全量跑会比本机慢。
- 跳过的一条需要本机 5432 有 PostgreSQL 才能验证「优先使用本机库」的分支。

测试覆盖的关键不变量：

- 重复投递不新建候选人；
- 主管回复不会进简历池；
- 姓名必须落在名单，模型编造的名字被丢弃；
- 缺姓名/缺时间只追问；
- 未确认通知不发送；
- 发送失败不推进状态；
- 技术部文本和文件只进技术部群；
- HR 告警只进 HR 群；
- 未绑定主管不会把简历包发到全局群。

---

## 11. 运维与排障

### 11.1 常用入口

```bash
curl http://127.0.0.1:8000/health
curl -H "X-API-Token: $API_TOKEN" http://127.0.0.1:8000/api/v1/ops/funnel
curl -H "X-API-Token: $API_TOKEN" http://127.0.0.1:8000/api/v1/ops/metrics
curl -H "X-API-Token: $API_TOKEN" http://127.0.0.1:8000/api/v1/recruitment/anomalies
```

### 11.2 常见问题

| 现象 | 原因 | 解决 |
|---|---|---|
| `ModuleNotFoundError: fastapi` | 直接用了系统 Python | 命令前加 `uv run` |
| `relation "positions" already exists` | 旧库由 `create_all` 建表，没有迁移版本 | `alembic stamp 0001_initial` 再 `upgrade head` |
| `permission denied for table xxx` | 表属于别的账号 | 重建 schema 并授权给当前账号 |
| `permission denied to create database` | 账号没有 `CREATEDB` | 手工建测试库，或换有权限的账号 |
| 测试拒绝在 `hr_ai_robot` 上清库 | 目标库不是一次性库 | 改用 `_test` / `_e2e` 结尾的库 |
| 云库连接超时 | 白名单 / 安全组 / SSL | 加 IP 白名单；需要时连接串加 `?ssl=require` |
| 群里收不到主管回话 | 机器人不在该群，或入站轮询没覆盖该群 | 拉机器人进群；确认主管已在该群绑定 |
| 简历包发到错误群 | 主管在错误的群完成绑定 | 先「解绑部门」再在正确群重绑 |

---

## 12. 文档索引

| 文档 | 内容 |
|---|---|
| [AGENT.md](./AGENT.md) | 开发边界、环境、配置纪律、状态机 |
| [docs/产品文档_v2_招聘协调自动化层_20261120.md](./docs/产品文档_v2_招聘协调自动化层_20261120.md) | 产品定位、功能规格、验收标准 |
| [docs/角色职责_HR_机器人_主管.md](./docs/角色职责_HR_机器人_主管.md) | HR、机器人、主管分别做什么 |
| [docs/API.md](./docs/API.md) | 接口详情 |
| [docs/DECISIONS.md](./docs/DECISIONS.md) | 设计决策台账 |
| [docs/design/architecture.md](./docs/design/architecture.md) | 架构与时序图 |
| [docs/ops/database-setup.md](./docs/ops/database-setup.md) | 数据库配置与迁移 |
| [docs/ops/unattended-protocol.md](./docs/ops/unattended-protocol.md) | 无人值守部署与故障处置 |
| [docs/quality/known-limitations.md](./docs/quality/known-limitations.md) | 已知限制与修复记录 |
| [docs/guide/飞书自然语言助手.md](./docs/guide/飞书自然语言助手.md) | 飞书对话使用说明 |

---

## 13. 一句话记忆

**HR 定规则、做确认；主管给名单和时间；机器人负责收、筛、派、听、发、跟、记。**
