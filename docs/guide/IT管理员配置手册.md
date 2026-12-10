# IT 管理员配置与使用手册

> 目标：装完系统后，由 IT 管理员在 `/admin` 完成预配置，不依赖改 YAML。  
> 入口：`https://<域名>/admin`，口令为 `.env` 的 `ADMIN_PASSWORD`（未设置则配置台拒绝打开）。
>
> 不需要懂编程。会打开网页、填表、点保存就够；本文出现的字段名与页面一一对应。
> 只想知道「第一步点哪」可以看 [快速开始（非技术版）](快速开始_非技术版.md)，
> 不懂的词查它的「名词对照表」。

## 1. 装完先做什么

1. 打开 `/admin/setup`，按「安装向导」的缺项逐条修；
2. 先配「公司与邮箱」；
3. 再配「办公软件」：飞书 / 钉钉 / 纯邮件三选一；
4. 配「邮箱」：SMTP/IMAP 或 Resend；
5. 配「组织与主管」：新增部门、填主管姓名/邮箱/平台 ID/部门群；
6. 配「岗位与筛选」：关键词、硬条件、权重、阈值；
7. 配「大模型配置」：供应商、模型、Key、优先级；
8. 回「系统体检」复查，全绿后启用。

## 2. 公司与邮箱

路径：`/admin/company`

| 字段 | 说明 |
|---|---|
| 公司名称 | 邮件签名与对外话术 |
| HR 姓名/称呼/联系方式 | 面试通知与回执 |
| 招聘收件邮箱 | 候选人看到的发件/回复地址 |
| 发件人显示名 | 邮件 From 的显示名 |
| 默认面试地点 | 通知邮件正文 |
| 线上会议链接 | 可选 |
| 回复别名域名 | `reply+token@域名` 兜底路由 |
| 每日 cron / 时区 | 自动收简历时间 |

保存写入 `config/company.d/company.yaml` 覆盖层，不修改 `positions.yaml`。

## 3. 办公软件三选一

路径：`/admin/im`

| 模式 | 适用 | 必须填 |
|---|---|---|
| 飞书 | 公司用飞书 | `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、群 `FEISHU_CHAT_ID` 或 `FEISHU_WEBHOOK_URL` |
| 钉钉 | 公司用钉钉 | `DINGTALK_APP_KEY`、`DINGTALK_APP_SECRET`、`DINGTALK_CHAT_ID`（可留空等入站学习）、`HR_DINGTALK_USER_ID` |
| 纯邮件 | 没有飞书/钉钉 | `IM_CHANNEL=email`，不需要任何 IM 凭证 |

**钉钉要点**：

- 必须建「企业内部应用机器人」，消息接收模式选 Stream；
- 群里必须 @ 机器人，平台才推送消息；
- `DINGTALK_CLIENT_ID` 一般等于 AppKey；`DINGTALK_ROBOT_CODE` 留空自动取 Client ID；
- `DINGTALK_HR_CHAT_ID` 是 HR 协调群，留空退回默认群。

**纯邮件要点**：

- 系统不生成 IM 消息，也不会报「主管未绑定 IM」；
- `MAIL_MODE=live`、`MAIL_INBOUND_PROVIDER=imap`（或 resend）；
- HR 告警会发到 `HR_MAILBOX`。

## 4. 邮箱

路径：`/admin/email`

### 4.1 SMTP + IMAP

| 字段 | 说明 |
|---|---|
| `MAIL_MODE` | `live` 真发；`mock` 只写 `.eml`；`off` 完全关闭 |
| `MAIL_PROVIDER` | `smtp` 或 `resend` |
| `MAIL_INBOUND_PROVIDER` | `imap` 或 `resend` |
| `HR_MAILBOX` | 收简历 + HR 审批身份 |
| `HR_SENDER_NAME` | 发件显示名 |
| `MAIL_ALLOWED_DOMAINS` | 允许发指令的主管/HR 域名，逗号分隔；留空不限制 |
| `SMTP_*` / `IMAP_*` | 服务商后台获取 |

### 4.2 Resend

| 字段 | 从哪拿 |
|---|---|
| `RESEND_API_KEY` | Resend 控制台 → API Keys |
| `RESEND_WEBHOOK_SECRET` | Resend 控制台 → Webhooks → Signing Secret |
| `RESEND_FROM` | 已验证域名下的发件地址 |
| `RESEND_RETRY_SECONDS` | 未处理事件重试间隔 |

Webhook 地址填：`https://<域名>/api/v1/webhooks/resend`，事件选 `email.received`。
收到事件后系统先验签、落库，再由后台通过 Receiving API 拉正文/附件。

> 密钥留空 = 不修改；页面只显示掩码。不要把密钥贴到聊天或工单里。

## 5. 组织与主管

路径：`/admin/org`

- 表格每个部门一行；点部门名/「编辑配置」打开抽屉；
- 可填：主管姓名、称呼、邮箱、飞书 open_id、钉钉 userId、飞书部门群 ID、钉钉部门群 ID；
- 「保存草稿」写入 `config/departments.d/`，立即重载；
- 「删除草稿」恢复 `positions.yaml` 原生值；
- 「解绑主管」清掉运行期绑定，预置值保留；
- 「+ 新增部门」创建新部门草稿；岗位可到 `/admin/positions` 添加。

**ID 从哪来**：

- 飞书 open_id：飞书开放平台/管理后台可查，`ou_` 开头；
- 钉钉 userId：钉钉管理后台通讯录可见，通常是数字/工号；
- 部门群 ID：飞书群 `oc_...`；钉钉 `openConversationId`。

留空也可以：主管在群里说「绑定技术部」，HR 确认后生效。预置 ID 的好处是不用等主管先说话。

## 6. 岗位与筛选

路径：`/admin/positions`

- 每个岗位可编辑：名称、部门、人数、关键词、及格线、岗位描述、筛选规则 JSON；
- 筛选规则 JSON 包含 `hard_conditions`、`weighted`、`semantic_weight`、`always_pass_names`；
- 保存写入 `config/positions.d/<code>-<hash>.yaml`，同 code 覆盖主配置；
- 上线前把 `always_pass_names` 清空，避免测试白名单绕过筛选。

## 7. 大模型

路径：`/admin/models`

- 支持多供应商、Base URL、模型名、Key、优先级、启停、思考模式；
- 保存后自动探测一次连通性；
- 可用 `PUT /admin/api/providers` 脚本写入；`POST /admin/api/providers/test` 单条测试；
- Key 不回传浏览器；掩码提交表示不修改。

## 8. 安装向导与体检

- `/admin/setup`：按缺项逐条修，给出「去配置」链接；
- `/admin`：8 组检查，失败优先排序；
- 常见失败：数据库、管理员口令、IM 凭证、HR 邮箱、模型 Key。

## 9. 生效规则

| 改动 | 生效方式 |
|---|---|
| 模型供应商、系统参数、IM/邮箱连接 | 保存后重建容器，立即生效 |
| 公司资料、部门主管、岗位规则 | 保存后 `sync_config`，下一轮任务生效 |
| `IM_CHANNEL` 切换平台 | 保存后**重启服务**，长连接才会连新平台 |
| 数据库地址、端口 | 重启服务 |

页面状态带显示「已生效 / 待重启 / 生效状态未知」，以它为准。

## 10. 权限与审计

- 配置台只有一个管理员口令，不建多账号；
- 连续错 5 次锁 10 分钟；
- 每次保存写 `config_audits`：分区、键名、原因、操作者、前后 revision，不记密钥值；
- 支持撤销上次保存（仅当 `.env` 未被别的改动覆盖）。

## 11. 企业通讯录查询

系统不会默认批量抓取全公司通讯录。查询平台成员 ID 需要：

- 飞书：应用开通通讯录读取 scope（如 `contact:user.base:readonly`），由 IT 管理员主动发起；
- 钉钉：应用开通通讯录权限，且管理员可见范围包含目标部门；
- 未授权时接口返回明确错误，不落库、不猜测。

> 当前版本的目录查询依赖企业平台管理员授权；未配置时按 `BLOCKED` 处理，具体 scope 以平台当前文档为准。
