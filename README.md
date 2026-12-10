# AI-HR 招聘协调系统

> 把「HR 收简历 → AI 筛选 → 按部门派给主管 → 主管给面试名单与时间 → 通知候选人 → 处理确认/改期」自动化。
> 不替代 ATS；候选人只收邮件；主管在飞书/钉钉群里说话，或直接回复邮件。

---

## 0. 我该先看哪份文档

| 你是谁 | 从这里开始 |
|---|---|
| **HR / 部门主管 / 第一次接触** | [快速开始（非技术版）](docs/guide/快速开始_非技术版.md)：不写代码、不改配置，按页面点完 |
| **公司 IT / 要装系统** | 本文第 3 节 → [部署手册](docs/ops/deployment.md) → [IT 管理员配置手册](docs/guide/IT管理员配置手册.md) |
| **开发 / 运维 / 评审** | 本文 → [AGENT.md](AGENT.md) → [API 文档](docs/API.md) → [改动记录](docs/改动记录.md) |
| **只想先看看产品边界** | [产品介绍](docs/product/产品介绍.md) |

---

## 1. 能力概览

| 能力 | 说明 |
|---|---|
| 多入口收简历 | 邮箱 IMAP、Resend 入站、飞书/钉钉群文件、本地脚本 |
| 解析与筛选 | PDF/DOCX/TXT；大模型 + 规则双路；硬性条件 + 加权 + 语义分 |
| 分发主管 | 按部门打包（文字摘要 + zip）；飞书/钉钉群 + 主管邮箱副本 |
| 主管反馈 | 自然语言：确认/淘汰/安排面试/改期/绑定部门 |
| HR 审批闸门 | 面试通知先生成待确认草稿，HR 确认后才发候选人 |
| 候选人回信 | 确认参加/改期/放弃，自动更新状态 |
| 三种模式 | `IM_CHANNEL=feishu` / `dingtalk` / `email`（纯邮件） |
| 配置台 | `/admin`：公司、部门、岗位、办公软件、邮箱、模型、体检、安装向导 |
| 邮件链路 | SMTP/IMAP 与 Resend 出站/入站可独立组合 |
| 留痕 | candidates / messages / events / config_audits |

## 2. 技术栈

- Python 3.11–3.13，FastAPI + asyncio
- SQLAlchemy 2.x async + PostgreSQL 16 + Alembic
- Jinja2 服务端渲染（无前端构建）
- litellm 多供应商降级
- 飞书 lark-oapi、钉钉 Stream、SMTP/IMAP、Resend HTTP API

## 3. 快速开始（本机）

```bash
git clone <仓库地址> hr_ai_robot
cd hr_ai_robot
python3 -m venv .venv && . .venv/bin/activate
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -e .
cp .env.example .env
# 至少设置 DATABASE_URL、ADMIN_PASSWORD、API_TOKEN
alembic upgrade head
uvicorn core.main:app --reload
```

打开：

- 配置台：<http://127.0.0.1:8000/admin>
- 安装向导：<http://127.0.0.1:8000/admin/setup>
- 健康检查：<http://127.0.0.1:8000/health>
- 接口文档：<http://127.0.0.1:8000/docs>

没有 PostgreSQL 时，测试不要指向共享远程库；用本机/容器 PG，并设置
`TEST_REQUIRE_LOCAL=1`。

## 4. 最小配置

```dotenv
ENVIRONMENT=dev
DATABASE_URL=postgresql+asyncpg://hr:hr@127.0.0.1:5432/hr_ai_robot
ADMIN_PASSWORD=<强随机>
API_TOKEN=<强随机>

# 三选一
IM_CHANNEL=feishu        # 或 dingtalk / email
MAIL_MODE=mock           # 联调先用 mock
LLM_MODE=auto
```

详细字段见 `.env.example` 与 `docs/guide/IT管理员配置手册.md`。

## 5. 目录

```text
api/v1/          业务接口 + 配置台 JSON API + Resend webhook
client/          飞书、钉钉、邮件、Resend、简历解析
core/            数据库、容器、锁、日志、路径
factory/         FastAPI 装配、生命周期、调度
model/           ORM 模型
repository/      数据访问
schema/          Pydantic 模型
service/         招聘业务、配置治理、邮件/Resend 入站
web/             配置台页面与模板
migrations/      Alembic
tests/           单元/集成/契约测试
docs/            产品、部署、运维、API、改动记录
```

## 6. 常用命令

```bash
# 启动
uvicorn core.main:app --host 0.0.0.0 --port 8000

# 测试（本机隔离 PG）
TEST_REQUIRE_LOCAL=1 pytest tests -q --timeout=90

# 迁移
alembic upgrade head
alembic check

# 命令行体检
python scripts/doctor.py
```

## 7. 文档索引

| 文档 | 内容 |
|---|---|
| [快速开始（非技术版）](docs/guide/快速开始_非技术版.md) | 给 HR/主管：从登录到试跑，含常见问题与名词表 |
| [产品介绍](docs/product/产品介绍.md) | 定位、角色、闭环、边界 |
| [部署手册](docs/ops/deployment.md) | Linux/Docker、PG、TLS、备份、上线清单 |
| [IT 管理员配置手册](docs/guide/IT管理员配置手册.md) | 配置台逐页说明 |
| [Resend 邮件链路](docs/ops/Resend邮件链路.md) | webhook、验签、附件、排障 |
| [API 文档](docs/API.md) | 接口路径、鉴权、示例 |
| [PostgreSQL 部署](docs/ops/pg-deployment.md) | 两种拓扑与排障 |
| [钉钉机器人创建清单](docs/ops/钉钉机器人创建清单.md) | 9 步开通 |
| [改动记录](docs/改动记录.md) | 按时间倒序的开发日志 |
| [无人值守日志](docs/ops/UNATTENDED_EXECUTION_LOG.md) | 本次交付执行记录 |

## 8. 上线前必须改

- `ENVIRONMENT=prod`
- 设置强随机 `API_TOKEN`、`ADMIN_PASSWORD`
- 清空 `config/positions.yaml` 的 `always_pass_names`
- 数据库换专用账号，口令只放 `.env`
- 飞书开通 `im:resource:upload`
- 部门主管邮箱/平台 ID/部门群配置齐全
- 跑一遍全量测试并留存报告

## 9. 边界

- 不替代 ATS：不做笔试、测评、面试官评价、人才库；
- 不替主管决定面试时间；
- 钉钉群只在 @ 机器人时推送，断线消息不可补拉；
- 飞书附件上传依赖应用权限；
- Resend 真机验证需要域名、API Key、Webhook Secret 与公网 HTTPS。
