# AGENT.md｜边界、环境、配置与开发纪律

> 给接手的人和 AI 看的硬约束。改代码前先读这一页。

---

## 1. 产品边界

**做这些事**：定时收简历（邮箱 / Resend / 飞书钉钉群文件）→ AI 解析分类 → 规则 + 语义筛选 →
按部门打包发主管（飞书 / 钉钉 / 邮件）→ 收主管回执 → HR 确认后发面试通知 →
监控候选人回信处理改期/放弃，并留痕；提供 `/admin` 配置台给 IT 管理员预配置。

**仍然不做**：

| 看起来该做 | 为什么不做 |
|---|---|
| ATS 全量功能（笔试/测评/面试官评价/人才库） | 产品定位是招聘协调层，不是 ATS |
| 候选人自助选时门户 | 候选人只收发邮件 |
| 自动替主管决定面试时间 | 时间必须来自主管 |
| 给淘汰者自动发感谢信 | 只记状态与事件 |
| 未授权批量抓取企业通讯录 | 只调用获批目录 API，由 IT 管理员主动查询 |
| 关闭 HR 审批闸门/邮件验签来“跑通” | 安全边界，不允许 |

`/admin` 是配置台，不是业务前端；业务界面仍是飞书/钉钉对话与邮件。

## 2. 环境要求

| 项 | 要求 |
|---|---|
| Python | 3.11 – 3.13 |
| 数据库 | PostgreSQL 16（开发/测试/生产统一） |
| 飞书 | 自建应用；`im:message`、文件上传/下载、通讯录（按需） |
| 钉钉 | 企业内部应用机器人 + Stream 模式 |
| 邮箱 | SMTP + IMAP，或 Resend 出站/入站 |
| 系统库 | `libmagic1`、`poppler-utils` |

三种外部依赖都有三态/多态开关：

| 变量 | 取值 | 含义 |
|---|---|---|
| `IM_CHANNEL` | `feishu` / `dingtalk` / `email` | 当前主平台；`email` 是纯邮件模式 |
| `FEISHU_MODE` / `DINGTALK_MODE` | `mock` / `live` | 是否真调 IM API |
| `MAIL_MODE` | `mock` / `live` / `off` | 邮件三态 |
| `MAIL_PROVIDER` | `smtp` / `resend` | 出站 |
| `MAIL_INBOUND_PROVIDER` | `imap` / `resend` | 入站 |
| `LLM_MODE` | `auto` / `live` / `off` / `local` | 模型模式 |

## 3. 配置分层

| 层 | 文件 | 谁改 |
|---|---|---|
| 密钥/基础设施 | `.env` | IT 管理员，配置台逐键写入 |
| 公司/HR/邮箱/调度 | `config/company.d/company.yaml` | 配置台「公司与邮箱」 |
| 部门/主管 | `config/positions.yaml` + `config/departments.d/` | HR/IT；配置台写草稿 |
| 岗位/筛选 | `config/positions.yaml` + `config/positions.d/` | HR/IT；配置台写草稿 |
| 运行态 | PostgreSQL | 业务代码；页面只读展示 |

**不要**整份重写 `.env` 或 `positions.yaml`；配置台采用逐键替换、备份、原子写。
`config/company.d/`、`config/departments.d/`、`config/positions.d/_pending/` 是运行期状态，不进版本库。

## 4. 分层与开发纪律

| 层 | 允许 | 禁止 |
|---|---|---|
| `api/` | 参数解析、依赖注入、返回 schema | 业务判断、拼 SQL |
| `service/` | 编排用例、调 repository/client | 直接写 SQL、直接拼 HTTP |
| `repository/` | 单聚合根数据访问 | 调外部 API、跨聚合编排 |
| `client/` | 封装外部系统并归一化 | 碰数据库、写业务规则 |
| `model/` | 表结构与枚举 | 业务逻辑 |

四条硬纪律：

1. **异常隔离**：单步失败不阻断整轮；
2. **测试先行**：外部服务全部 mock，pytest 离线可跑（数据库除外）；
3. **幂等防重**：重复投递/重复回执只处理一次；
4. **时间统一 naive UTC**，展示转 `Asia/Shanghai`。

## 5. 机器人判定规则

1. 时间只来自主管；
2. 缺信息只追问，不猜；
3. 姓名必须在本轮名单里接地；
4. 改期必须主管点头；
5. 重复投递不覆盖，只追加事件。

## 6. 状态机

```text
received → parsed → screened_rejected（终点）
                  → screened_passed → dispatched → supervisor_feedback
                  → interview_pending_confirm → interview_notified
                  → rescheduled / declined / completed
```

约束：枚举冻结；淘汰者止步；未归位停在 `received`。

## 7. 配置台写路径

- 模型/系统参数/IM/邮箱：`config_validate` → `config_service.preview` → 确认 → `config_service.save`
  → 备份 → 原子写 → 审计 → `reload_container`；
- 公司：`config_admin.write_company_overlay` → 备份 → 原子写 → 审计 → `sync_config`；
- 部门/岗位：写 `departments.d/` / `positions.d/` 草稿 → `sync_config`；
- 所有密钥 GET 只返回掩码；留空/掩码表示不修改。

**生效规则**：模型/系统/连接保存后重建容器；公司/部门/岗位下一轮生效；
`IM_CHANNEL` 切换必须重启长连接。

## 8. 测试

```bash
TEST_REQUIRE_LOCAL=1 pytest tests -q --timeout=90
alembic upgrade head && alembic check
ruff check .
```

- 只允许本机/容器内独占的 `*_test` / `*_e2e` 数据库；
- 不要并发跑多个 pytest；
- 不要用共享远程库做 `TRUNCATE`；
- 测试名不得重复（同名函数会被静默覆盖）。

## 9. 已知限制

| 项 | 现状 |
|---|---|
| 单进程调度 | APScheduler 内存 job store；多副本需共享 job store |
| 钉钉 | 群消息必须 @；断线消息不可补拉 |
| 飞书 | 文件上传需 `im:resource:upload` |
| Resend | 真机需域名、API Key、Webhook Secret、公网 HTTPS |
| 企业目录查询 | 需平台管理员 scope，未配置时 BLOCKED |
| 测试库 | 必须本机/容器；远程共享库会互相 TRUNCATE |

## 10. 文档地图

| 文件 | 内容 |
|---|---|
| `README.md` | 项目概览与快速开始 |
| `docs/product/产品介绍.md` | 产品定位、角色、边界 |
| `docs/guide/快速开始_非技术版.md` | 非技术读者上手：登录、配置、试跑、FAQ、名词表 |
| `docs/ops/deployment.md` | 部署、TLS、备份、上线清单 |
| `docs/guide/IT管理员配置手册.md` | 配置台逐页说明 |
| `docs/ops/Resend邮件链路.md` | Resend 入站/出站 |
| `docs/API.md` | 接口清单与示例 |
| `docs/改动记录.md` | 开发日志 |
| `docs/ops/UNATTENDED_EXECUTION_LOG.md` | 本次交付执行记录 |
