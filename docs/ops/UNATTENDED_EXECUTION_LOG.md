# 无人值守执行日志

> 本文件按《无人值守长任务协议》记录本次交付。日志不包含 `.env` 值、密钥、数据库口令、真实邮箱、候选人资料或私钥内容。

## 2026-12-10 23:50 — PHASE_0 仓库与环境审计

- HEAD / branch: `9e815a7` / `develop`
- Working tree: clean（`git status --short --branch` 只有 `## develop...origin/develop`）
- Remote: `origin = git@gitee.com:ncepu-bj/hr-ai-robot.git`；尚未配置第二个 Gitee remote
- Tags: 无
- 交接文档差异：文档记录 HEAD `e6dabe3`，当前实际为 `9e815a7`（交接待办提交已落地）
- 项目路径: `/home/user/Dev/Projects/pyproject/hr_ai_robot`
- `.env`: 不存在；未读取任何密钥
- 跟踪文件中的密钥/PII 扫描: `git ls-files` 未命中 `.env`、`var/`、`*.pem`、私钥
- 本机工具: Python 3.12.3；无 `uv`；pip 24.0；Docker 29.10.1 可用；PostgreSQL 客户端可用，127.0.0.1:5432 初始未监听
- SSH: Gitee 主机认证成功（账号 `ma-lichen`）；SSH Agent 内有 GitHub/Gitee 两把 ED25519 key
- 测试进程: 未发现残留 pytest 业务进程
- 动作:
  - 创建 `.venv` 并安装运行/测试依赖（后台）
  - 启动本机 Docker PostgreSQL 测试库（`hr_ai_test-pg`，端口 5432，库名 `hr_ai_robot_test`，后台）
- Result: PASS（环境准备中）
- Next: 安装完成后运行基线测试；修复 advisory lock / timeout / 重复测试名

## 已知待办（来自 acceptance_matrix）

按 A 钉钉与组织、B Email-only/Resend、C IT 预配置/配置台、D API/文档/质量、E 发布同步五组推进。外部凭据（Resend Key/Webhook Secret/域名、飞书/钉钉管理员 scope、真实 SMTP/IMAP）如缺失，逐项标记 BLOCKED，不虚报 live 验证。

## 2026-12-11 00:00 — PHASE_1 测试地基与基线

- 本机启动 PostgreSQL 16（`/usr/lib/postgresql/16/bin`，数据目录项目外 `.pgdata_hr`，端口 5432）
- 创建 `hr_ai_robot` / `hr_ai_robot_test`
- 修复：`core/locks.py` advisory lock 切 AUTOCOMMIT；`core/db.py` TRUNCATE 加 `lock_timeout=5s`
- 修复：`tests/conftest.py` 本机 URL 被误判远程的 `TEST_REQUIRE_LOCAL` 分支
- 增加：`pytest-timeout` dev 依赖，`pytest.ini` 默认 `--timeout=90`
- 清理 4 个测试文件的重复函数名（共 23 个被静默覆盖的定义）
- 修复：Windows 绝对路径在 Linux 的文件名回落
- 结果：基线全量 pytest 通过（详见交付报告）
- Next: 领域模型 / 渠道身份 / email-only / Resend

## 2026-12-11 01:00 — PHASE_2 渠道身份与 email-only

- `schema/config.py`、`model/supervisor.py`、`model/position.py`、`repository/position.py`：
  拆分飞书 open_id / 钉钉 userId / 飞书群 / 钉钉群；运行期绑定仍用 `bound_open_id`/`chat_id`
- 迁移 `0011_channel_identity`
- 配置台组织页：两套 ID、两套部门群；新增部门入口 `/admin/org/new`
- 通知层：按 `chat_channel` 选择接收人与部门群；运行期绑定优先、预置兜底
- `IM_CHANNEL` 增加 `email`；`NoopChatClient`；email-only 不产生 IM 失败噪声
- `alert_hr` 无 IM 时改发 HR 邮箱；新增 `MAIL_ALLOWED_DOMAINS`
- 配置医生识别纯邮件模式
- 结果：新增/修改用例通过

## 2026-12-11 02:00 — PHASE_3 Resend 与 IT 预配置

- 新增 `client/resend.py`：Svix 验签、Receiving API、附件下载、出站
- 新增 `model/inbound_email_event.py` + 迁移 `0012_inbound_email_events`
- 新增 `service/resend_inbound.py`、`api/v1/resend.py`、重试任务
- 新增 `/admin/company`、`/admin/positions`、`/admin/setup`
- 连接页保存改为预演/确认，走 `config_service.save`
- 扩展 `/admin/api`：`/config/{section}`、`/org`、`/company`、`/positions`、`/status`、`/audits`、`/providers/test`
- 结果：`tests/test_resend.py`、`test_email_only.py`、`test_delivery_features.py` 通过；
  `alembic check` = No new upgrade operations detected

## 2026-12-11 03:00 — PHASE_4 文档与发布

- 新增产品介绍、部署手册、IT 管理员手册、Resend 文档；重写 README/AGENT/API
- 修复导航接口文档链接 `/api/v1/docs` → `/docs`
- 增加 GitHub Actions CI（fatal lint + migration + pytest）
- 待办：提交、双 Gitee 推送、GitHub 镜像核验、交付报告

## 2026-12-11 04:00 — FINAL_VERIFICATION

- 全量测试：`TEST_REQUIRE_LOCAL=1 pytest tests -q --junitxml=var/test-results/pytest.xml`
  = 662 passed / 0 failed / 0 skipped，62.62s
- `alembic check` = No new upgrade operations detected
- `ruff check . --select E9,F63,F7,F82` = All checks passed
- email-only 启动冒烟：`/livez` 200、`/health` ok、`/docs` 200、`/admin/login` 200
- Gitee 双推：`33fff92` 已推送到 ncepu-bj 与 ma-lichen 的 develop，`ls-remote` SHA 一致
- GitHub 镜像：Gitee 公开页面/API 未暴露镜像地址 → BLOCKED，需管理员在 Gitee 管理页确认
- 真实 Resend/飞书/钉钉/SMTP/通讯录：未配置测试凭据 → BLOCKED，未虚报 live 成功

