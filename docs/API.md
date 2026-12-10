# API 文档

> 完整 schema 以运行中的 `/docs`（Swagger UI）为准；本文给出路径、鉴权和用途。
> 所有示例使用假数据，不包含真实 Key、邮箱或候选人信息。

## 1. 鉴权

| 接口组 | 鉴权 |
|---|---|
| `/api/v1/recruitment/*` | `X-API-Token` 或 `Authorization: Bearer <API_TOKEN>` |
| `/api/v1/ops/*` | 同上 |
| `/api/v1/feishu/webhook` | 飞书签名/Token（`FEISHU_VERIFY_MODE`） |
| `/api/v1/email/*` | `X-API-Token` |
| `/api/v1/webhooks/resend` | Resend/Svix 签名（`svix-id`/`svix-timestamp`/`svix-signature`） |
| `/admin/api/*` | 配置台登录 cookie 或 `X-API-Token` |

`API_TOKEN` 留空时内部接口不拦截，仅允许本机开发；`ENVIRONMENT=prod` 且未设置时服务拒绝启动。

## 2. 业务接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/recruitment/run` | 手动触发一轮完整闭环 |
| POST | `/api/v1/recruitment/ingest` | 上传一份简历文件 |
| POST | `/api/v1/recruitment/ingest/text` | 导入简历纯文本 |
| GET | `/api/v1/recruitment/candidates` | 候选人列表 |
| GET | `/api/v1/recruitment/candidates/{id}` | 候选人详情 |
| GET | `/api/v1/recruitment/candidates/{id}/events` | 候选人事件流水 |
| GET | `/api/v1/recruitment/messages` | 收发留痕 |
| GET | `/api/v1/recruitment/events` | 最近事件 |
| GET | `/api/v1/recruitment/positions` | 在招职位与主管映射 |
| GET | `/api/v1/recruitment/stats` | 运营漏斗 |
| GET | `/api/v1/recruitment/anomalies` | 异常列表 |
| GET | `/api/v1/recruitment/screening/evaluation` | 筛选质量评估 |
| GET | `/api/v1/ops/metrics` | Prometheus 文本指标 |
| GET | `/api/v1/ops/funnel` | 漏斗 JSON |
| POST | `/api/v1/feishu/webhook` | 飞书事件回调 |
| POST | `/api/v1/email/inbound` | 手动投递一封入站邮件（测试/脚本） |
| POST | `/api/v1/webhooks/resend` | Resend 收件 webhook |

## 3. 配置台 JSON API

前缀 `/admin/api`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/providers` | 模型供应商链（Key 掩码） |
| PUT | `/providers` | 整表写入供应商并热重载 |
| POST | `/providers/test` | 测试单个供应商（不落盘） |
| GET | `/config/{section}` | 读取配置分区：`system` / `im` / `email` / `conn` |
| PUT | `/config/{section}` | 预演（`confirm=false`）或保存（`confirm=true`） |
| GET | `/org` | 部门/主管/平台 ID |
| PUT | `/org/{department}` | 新增/修改部门主管（`confirm` 两步） |
| GET | `/company` | 公司/HR/邮箱/调度 |
| PUT | `/company` | 修改公司资料（`confirm` 两步） |
| GET | `/positions` | 岗位与筛选规则 |
| PUT | `/positions/{code}` | 新增/修改岗位（`confirm` 两步） |
| GET | `/status` | 渠道、模式、revision、生效状态 |
| GET | `/audits` | 最近配置审计（不含密钥值） |
| POST | `/reload` | 重读配置并热重载 |
| GET | `/env` | 按键读取 `.env`（敏感值掩码） |

### 3.1 两步保存示例

```bash
# 1) 预演
curl -s -b cookie.txt -X PUT http://127.0.0.1:8000/admin/api/config/email \
  -H 'Content-Type: application/json' \
  -d '{"values":{"MAIL_ALLOWED_DOMAINS":"example.com"},"confirm":false}'

# 2) 确认（带上返回的 base_rev）
curl -s -b cookie.txt -X PUT http://127.0.0.1:8000/admin/api/config/email \
  -H 'Content-Type: application/json' \
  -d '{"values":{"MAIL_ALLOWED_DOMAINS":"example.com"},"confirm":true,"base_rev":"<上一步返回>"}'
```

命令行也可用 `X-API-Token` 代替 cookie。

### 3.2 模型供应商

```bash
curl -s -H "X-API-Token: $API_TOKEN" http://127.0.0.1:8000/admin/api/providers

curl -s -X PUT http://127.0.0.1:8000/admin/api/providers \
  -H "X-API-Token: $API_TOKEN" -H 'Content-Type: application/json' \
  -d '{
    "llm_mode": "auto",
    "reason": "换供应商",
    "items": [
      {"name":"主模型","model":"openai/deepseek-chat","api_base":"https://api.example.com/v1","api_key":"sk-***","enabled":true,"priority":1}
    ]
  }'
```

`api_key` 传掩码表示不修改；真实 Key 永远不会通过 GET 返回。

## 4. 错误结构

FastAPI 默认错误：

```json
{"detail": "错误说明"}
```

配置台 API 的 401/403/409/503 分别表示未登录、无权限、配置冲突、配置台未启用。

## 5. 幂等与重试

- 业务接口按 `external_id`/`Message-ID` 幂等；
- Resend webhook 按 `svix-id` 唯一，重复返回 duplicate；
- 发送失败不自动无限重试，走下一轮按幂等键补发或进入异常列表。

## 6. OpenAPI

- Swagger：`/docs`
- OpenAPI JSON：`/openapi.json`
- 配置台导航的「接口文档」已指向 `/docs`。
