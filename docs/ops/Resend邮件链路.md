# Resend 邮件链路配置

> 适用：希望用 Resend 承担出站发信和/或入站收件。现有 SMTP/IMAP 可继续使用，两者独立开关。

## 1. 模式矩阵

| 出站 | 入站 | 配置 |
|---|---|---|
| SMTP | IMAP | 传统模式，`MAIL_PROVIDER=smtp`、`MAIL_INBOUND_PROVIDER=imap` |
| Resend | IMAP | `MAIL_PROVIDER=resend`、`MAIL_INBOUND_PROVIDER=imap` |
| SMTP | Resend | `MAIL_PROVIDER=smtp`、`MAIL_INBOUND_PROVIDER=resend` |
| Resend | Resend | 两条都设为 `resend` |

## 2. Resend 控制台准备

1. 注册/登录 Resend；
2. 验证发件域名（DNS 的 SPF/DKIM）；
3. 创建 API Key，写入 `RESEND_API_KEY`；
4. 创建收件域名（可用 `*.resend.app` 或自有子域名）；
5. 创建 Webhook：
   - URL：`https://<你的域名>/api/v1/webhooks/resend`
   - 事件：`email.received`
   - 复制 Signing Secret 到 `RESEND_WEBHOOK_SECRET`。

## 3. 环境变量

```dotenv
MAIL_MODE=live
MAIL_PROVIDER=resend
MAIL_INBOUND_PROVIDER=resend
RESEND_API_KEY=<re_...>
RESEND_WEBHOOK_SECRET=<whsec_...>
RESEND_FROM=hr@your-verified-domain.com
RESEND_RETRY_SECONDS=30
HR_MAILBOX=hr@your-domain.com
```

`RESEND_FROM` 必须是已验证域名下的地址；留空则用 `HR_MAILBOX`。

## 4. 入站处理流程

```text
Resend 收件
  → POST /api/v1/webhooks/resend
  → 原始 body + svix-id/svix-timestamp/svix-signature 验签
  → 事件写入 inbound_email_events（provider_event_id 唯一）
  → 立即 202，后台/重试任务处理
  → GET /emails/receiving/{email_id} 取正文/头部
  → GET .../attachments 取附件 download_url 并下载
  → 转换成 InboundEmail → 复用现有 IMAP 分流管道
  → 主管指令 / HR 审批 / 候选人回信 / 简历入库
```

状态：`pending → fetched → validated → processed`；失败为 `retryable`，超过 5 次进 `dead`。

## 5. 验签

- 使用 `svix` 官方库，payload 必须是请求原始 bytes；
- 校验 `svix-id`、`svix-timestamp`、`svix-signature`；
- 时间戳过期、签名错误、secret 未配置一律 401；
- 重复 `svix-id` 返回 200/duplicate，不重复推进业务。

## 6. 线程与业务关联

- 出站邮件保存 `Message-ID`（Resend 返回的 id 另存 provider id）；
- 回复时传入 `In-Reply-To`、`References`；
- 入站优先按 `In-Reply-To`/`References` 匹配，其次 `reply+token`，最后按预配置发件人邮箱；
- 无法唯一关联的邮件进入人工/告警，不猜测执行。

## 7. 安全边界

- 附件大小上限 20MB；只接受现有简历解析支持的扩展名；
- HTML 只作为非可信文本，抽取纯文本用于指令解析；
- 发件人必须映射到预配置的 HR/主管/候选人；域名白名单只是附加信号；
- 面试通知仍保留 HR 审批闸门；
- 不记录密钥、邮件正文全文到日志。

## 8. 本地 mock 测试

`tests/test_resend.py` 覆盖：

- 正确签名通过、篡改 body 失败、缺 secret 失败；
- 同一 `svix-id` 重复入队只处理一次；
- 事件处理状态机（外部 Receiving API 用 fake 替换）；
- webhook 路由 401/202。

真实 Resend 测试需要测试域名、API Key、公开 HTTPS endpoint；未配置时报告为
`provider-mock PASS / live-external BLOCKED`。

## 9. 排障

| 现象 | 原因 |
|---|---|
| webhook 401 | secret 不对、body 被 JSON 重新序列化、时间戳过期 |
| 事件一直 retryable | Receiving API/附件下载失败；看 `error` 列 |
| 邮件关联不上 | 回复没带 `In-Reply-To`/`References`，或发件人不在预配置 |
| 发信 403 | `RESEND_FROM` 域名未验证或 Key 无权限 |
| 附件丢失 | download_url 过期/超过 20MB/扩展名不支持 |
