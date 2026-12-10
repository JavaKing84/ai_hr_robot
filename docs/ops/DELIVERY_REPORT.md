# 交付报告（AI-HR 招聘协调系统）

> 生成时间：2026-12-11  
> 代码基线：`33fff92b0715edad7dfbb0ff8c410c8c8de5c26a`  
> 交付 HEAD（含报告/脱敏）：`8c405a44d3fc3149099549c0fd4ced29a811864b`  
> 项目路径：`/home/user/Dev/Projects/pyproject/hr_ai_robot`

## 1. 结论

本轮在现有招聘主闭环上完成了：

- 钉钉/飞书身份字段拆分，支持 IT 预置钉钉 userId、部门群；
- `IM_CHANNEL=email` 纯邮件正式模式（无 IM 噪声、HR 告警邮件兜底）；
- Resend 入站 webhook（Svix 验签、事件队列表、Receiving API、附件）与出站 Adapter；
- `/admin` 新增公司、岗位、安装向导页面，连接页改为两步保存；
- 配置台 JSON API 扩展（config/org/company/positions/status/audits/providers test）；
- 测试地基修复（advisory lock、lock_timeout、pytest-timeout、重复测试名、本机测试库护栏）；
- 产品介绍、部署手册、IT 管理员手册、Resend 文档、API 与 README/AGENT 更新。

**未虚报**：飞书/钉钉/Resend 真机验证均未执行（缺测试租户/凭据/域名），状态为 `BLOCKED`；
本地全部使用 mock/契约测试。

## 2. 动态验证证据

| 项目 | 命令 | 结果 |
|---|---|---|
| 全量测试 | `TEST_REQUIRE_LOCAL=1 pytest tests -q --junitxml=var/test-results/pytest.xml` | **662 passed, 0 failed, 0 skipped，62.62s** |
| 迁移 | `alembic upgrade head` | 0001 → 0012 全部执行 |
| 迁移漂移 | `alembic check` | `No new upgrade operations detected` |
| 静态致命错误 | `ruff check . --select E9,F63,F7,F82` | `All checks passed` |
| 启动冒烟（email-only） | uvicorn + curl | `/livez` 200；`/health` ok（im_channel=email, mail_mode=mock）；`/docs` 200；`/admin/login` 200 |
| 测试库护栏 | `TEST_REQUIRE_LOCAL=1` + 本机 PG | 通过；远程库会拒绝 |

测试数据库：本机 PostgreSQL 16（项目外数据目录，端口 5432，库 `hr_ai_robot_test`），
未使用任何共享远程库，未对生产库执行破坏性操作。

## 3. 验收矩阵状态

标记：PASS（有本地动态证据）；PARTIAL（部分实现/仅本地 mock）；BLOCKED（需外部凭据或管理员权限）。

### A. 钉钉与组织

| ID | 状态 | 证据/说明 |
|---|---|---|
| DD-01 钉钉字段完整 | PASS | Settings/表单/API 白名单/写入/热加载；`DINGTALK_*` 全字段；`tests/test_delivery_features.py` |
| DD-02 渠道感知 ID | PASS | `validate_supervisor(channel=...)`；钉钉纯数字 ID 测试；旧字段兼容 |
| DD-03 IT 预置主管 | PASS | `/admin/org`、`/admin/org/new`、`PUT /admin/api/org/{dept}`；`test_repository_sync_keeps_dingtalk_identity` |
| DD-04 部门级群映射 | PASS | `Supervisor.dingtalk_chat_id` + `_bound_chat_id` 预置兜底；`test_preset_department_group_is_used_when_no_binding` |
| DD-05 文案 | PASS | 导航/连接页/组织页改为办公软件/平台；错误文案按渠道 |
| DD-06 钉钉收发 | PARTIAL | mock/契约测试通过；真机 `BLOCKED`（缺测试租户与发布后的机器人） |

### B. Email-only 与 Resend

| ID | 状态 | 证据/说明 |
|---|---|---|
| EM-01 email-only | PASS | `IM_CHANNEL=email`；`NoopChatClient`；无 IM 失败噪声；`tests/test_email_only.py` |
| EM-02 收件/附件 | PARTIAL | IMAP 旧链路测试通过；Resend 附件下载与大小限制已实现，未做真机 |
| EM-03 主管邮件命令 | PASS | 既有 `test_supervisor_email_reply.py` 全通过 |
| EM-04 HR 审批闸门 | PASS | 既有审批闸门测试；邮件请示/确认 |
| EM-05 候选人回信 | PASS | 既有 inbound/candidate 回复测试 |
| EM-06 HR 告警 | PASS | `alert_hr` 无 IM 时发 HR 邮箱；`test_alert_hr_falls_back_to_email` |
| EM-07 域名/授权 | PASS | `MAIL_ALLOWED_DOMAINS` + 域名匹配测试 + 邮件绑定 HR 二次确认 |
| RS-01 验签 | PASS | `tests/test_resend.py`：正确/篡改/缺 secret |
| RS-02 入站读取 | PARTIAL | 事件入队 + Receiving API adapter + 附件映射；真机 `BLOCKED` |
| RS-03 幂等 | PASS | `provider_event_id` 唯一；重复 enqueue 返回 None |
| RS-04 线程 | PASS | `In-Reply-To/References` 映射测试；既有线程匹配测试 |
| RS-05 异常/重试 | PARTIAL | retryable/dead + 定时重试；未做真实 429/超时注入 |
| RS-06 SMTP/IMAP 兼容 | PASS | 旧邮件测试全通过 |

### C. IT 预配置与配置台

| ID | 状态 | 证据/说明 |
|---|---|---|
| IT-01 公司资料 | PASS | `/admin/company` + `company.d` 覆盖层 + 测试 |
| IT-02 部门生命周期 | PARTIAL | 新增/编辑/主管/群已实现；停用/归档未做 |
| IT-03 岗位与筛选 | PASS | `/admin/positions` + JSON 规则 + 既有评分测试 |
| IT-04 企业目录查询 | BLOCKED | 需飞书/钉钉管理员通讯录 scope；未实现越权抓取，文档给出所需权限 |
| IT-05 邮箱管理 | PASS | SMTP/IMAP/Resend 字段、掩码、测试 |
| IT-06 安装向导 | PARTIAL | `/admin/setup` 缺项清单与跳转；未做强制启用闸门 |
| CFG-01 统一保存管线 | PARTIAL | models/system/im/email 两步保存；company/org/positions 为校验+备份+原子写+审计，非预演 |
| CFG-02 密钥保护 | PASS | GET 掩码/configured；留空与掩码不覆盖 |
| CFG-03 路径安全 | PASS | 配置写入不接受用户路径；草稿文件名清洗 |
| CFG-04 撤销/恢复 | PASS | 既有 `_apply_pending` + undo 测试 |
| CFG-05 生效状态 | PASS | 状态带 + `config_loaded_rev` 测试 |

### D. API、文档、运维、质量

| ID | 状态 | 证据/说明 |
|---|---|---|
| API-01 模型 API | PASS | `/providers` GET/PUT、`/providers/test`、优先级、掩码、审计 |
| API-02 系统配置 API | PASS | `/config/{section}` GET/PUT 预演/确认、`/status`、`/reload` |
| API-03 邮件/办公/组织 API | PASS | `/config/im`、`/config/email`、`/org`、`/company`、`/positions` |
| API-04 OpenAPI | PASS | `/docs` 200；导航链接改为 `/docs` |
| DOC-01 产品介绍 | PASS | `docs/product/产品介绍.md` |
| DOC-02 部署手册 | PASS | `docs/ops/deployment.md` |
| DOC-03 IT 管理员手册 | PASS | `docs/guide/IT管理员配置手册.md` |
| DOC-04 README/AGENT | PASS | 已移除“只支持飞书/不做 Web UI”旧描述 |
| OPS-01 无人值守 | PASS | systemd/Docker/日志/备份/回滚见部署手册 |
| QA-01 本地测试库护栏 | PASS | conftest 修复 + `TEST_REQUIRE_LOCAL=1` |
| QA-02 锁与 timeout | PASS | advisory lock AUTOCOMMIT + `lock_timeout=5s` + `--timeout=90` |
| QA-03 测试收集质量 | PASS | `tests/test_quality.py` AST 检查 |
| QA-04 全量测试 | PASS | 662 passed |
| QA-05 CI | PARTIAL | `.github/workflows/ci.yml` 已加；未在 GitHub 实际触发 |
| SEC-01 上线安全 | PASS | 白名单已清空；配置无真实口令/邮箱/IP；生产无 token 拒绝启动 |
| SEC-02 PII | PASS | 日志不记正文；既有 PII 脱敏测试通过 |

### E. 发布与同步

| ID | 状态 | 证据 |
|---|---|---|
| REL-01 提交干净 | PASS | 见 `git status` 与提交记录 |
| REL-02 Gitee ncepu | PASS | `8c405a4` 已快进推送；`ls-remote` 一致 |
| REL-03 Gitee ma | PASS | `8c405a4` 已快进推送；`ls-remote` 一致 |
| REL-04 GitHub 镜像 | BLOCKED | 两个 Gitee 仓库的公开页面/API 均未暴露镜像地址；需管理员在 Gitee「管理 → 仓库镜像管理」确认 |
| REL-05 交付报告 | PASS | 本文件 |

## 4. 两处 Gitee 推送核验

```text
local HEAD: 8c405a44d3fc3149099549c0fd4ced29a811864b
ncepu-bj/hr-ai-robot develop: 8c405a44d3fc3149099549c0fd4ced29a811864b
ma-lichen/ai_hr_robot develop: 8c405a44d3fc3149099549c0fd4ced29a811864b
tag v1.0.0-delivery: 36e726f…（两处一致）
```

代码提交 `33fff92` + 报告/脱敏提交 `cb78278`、`8c405a4` 均 fast-forward 推送；
未使用 force push，未覆盖远端历史。报告提交本身会再前进一个 docs commit，
最终 `develop` SHA 以最后一次 `git ls-remote` 为准。

## 5. 外部阻塞与后续操作

| 项 | 需要谁做什么 | 验证方式 |
|---|---|---|
| 飞书真机 | 企业管理员开通 `im:resource:upload`、发布应用、准备测试群 | 群里收到文字+压缩包；错误码不再是 99991672 |
| 钉钉真机 | 管理员创建企业内部机器人、发布、Stream 模式、测试群 | @机器人能收到回执；文件能进群 |
| Resend 真机 | 验证域名、创建 API Key、配置 `email.received` webhook、填 Signing Secret | 向收件域名发测试邮件，事件 `processed` |
| SMTP/IMAP 真机 | 提供测试邮箱与授权码 | `/admin/email` 的测试发信/收信成功 |
| 企业通讯录查询 | 飞书/钉钉管理员开通通讯录 scope 并设置可见范围 | 按名称/部门查询返回必要字段 |
| GitHub 镜像 | 仓库管理员在 Gitee 管理页确认/配置镜像 | `git ls-remote <真实镜像> refs/heads/develop` 与 `33fff92…` 一致 |

## 6. 已知限制

- `IT-02` 部门停用/归档、`IT-06` 强制启用闸门、`CFG-01` 公司/组织/岗位预演尚未实现；
- Resend 真实 429/超时/附件过期未做注入测试；
- 企业目录查询未实现，避免在无授权时越权抓取；
- 全量 lint 仍有 300+ 既有风格告警，CI 只阻断未定义名/语法错误；
- 测试库必须本机/容器；远程共享库会互相 TRUNCATE。

## 7. 复现命令

```bash
cd /home/user/Dev/Projects/pyproject/hr_ai_robot
python3 -m venv .venv && . .venv/bin/activate
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -e .  # 或按 CI 显式安装
alembic upgrade head && alembic check
TEST_REQUIRE_LOCAL=1 pytest tests -q --timeout=90
ruff check . --select E9,F63,F7,F82
```

---

## 8. 2026-12-11 复审补充

### 8.1 文档友好性评估与改进

| 维度 | 改进前 | 改进后 |
|---|---|---|
| 入口 | README 直接进入 `git clone` / `pip install` / `alembic` | 增加「我该先看哪份文档」角色表；非技术读者直达快速开始 |
| 上手路径 | 只有按页面罗列的字段说明，没有先后顺序 | 新增 9 步流程：准备 → 登录 → 填公司 → 选模式 → 配邮箱 → 加部门 → 设岗位 → 接模型 → 试跑 |
| 术语 | 直接使用 open_id、webhook、SMTP/IMAP、cron | 新增名词对照表，用一句话解释每个词 |
| 故障处理 | 只有运维视角的日志/端口排查 | 新增 HR 视角 FAQ：没收到简历、主管没收到、候选人没收到、保存待重启 |
| 安全提示 | 散落在技术文档 | 集中成「安全提醒」，并写清纯邮件模式的两道防线（域名白名单 + HR 确认） |
| 角色分工 | 有角色表，但没有「每天做什么」 | 新增 HR / 主管 / 候选人三段日常操作说明 |

新增文档：`docs/guide/快速开始_非技术版.md`。

### 8.2 本轮代码审查修复

- 补声明 `svix` 依赖并更新 `uv.lock`（否则新环境 Resend webhook 一律 401）；
- `.env` 原子写与备份收紧为 0600，避免保存后同机其他用户可读密钥；
- Resend 失败尝试不再重复计数；重试领取加 `SKIP LOCKED`；
- 附件改为流式读取并即时限流；webhook 直接对原始 bytes 验签；
- 配置体检修正 Resend 收信误报，新增纯邮件域名/绑定确认安全提示。

### 8.3 仍为边界

- 上述修复均已由本地测试覆盖，但 Resend / 飞书 / 钉钉 / SMTP 的真机链路仍为 BLOCKED；
- 部门停用/归档、安装向导强制闸门、公司/组织/岗位两步预演仍是后续项；
- 配置台按单进程设计，多 worker 需粘性会话或拆分部署，已写入部署手册。
