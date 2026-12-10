# PostgreSQL 部署手册（生产 / 单机）

> 面向：把 `hr-ai-robot` 从「本机跑通」搬到服务器长期运行。
> 阅读顺序：先看 §1 选拓扑 → §2 检查前置 → 按选中的拓扑走 §3 或 §4 → §7 验证 → 出问题查 §9。
>
> 相关文档：`docs/ops/database-setup.md`（连接串与环境分工的配置说明，本文是它的「怎么做」版）。

---

## 1. 先选拓扑：数据库放哪儿

数据库只有 PostgreSQL 一种，但**跑在哪儿**有两种选择，先定这个，后面步骤差别很大。

| 拓扑 | 数据库位置 | 适合谁 | 数据在哪 |
|---|---|---|---|
| **A. 全容器** | 同一台服务器上的 `postgres` 容器 | 单机部署、内网试用、不想另找数据库 | Docker 卷 `pgdata` |
| **B. 远程库** | 已有的 PG 服务器（如 `pg.example.internal:5432`） | 公司已有 DBA / 已有备份策略 / 多台应用共用 | 那台服务器 |

> ⚠️ **最容易踩的坑**：`docker-compose.yml` 里 `app` 服务的 `environment.DATABASE_URL` 是**硬编码**的
> `postgresql+asyncpg://hr:${POSTGRES_PASSWORD}@postgres:5432/hr_ai_robot`。
> Compose 的 `environment` **优先级高于** `env_file`，所以走拓扑 B 时，
> 光改 `.env` 里的 `DATABASE_URL` **不会生效**，必须按 §4.3 用 override 文件覆盖掉它。

---

## 2. 前置检查（两条拓扑都要）

在服务器上逐条执行，全部通过再往下：

```bash
# 2.1 Docker 与 Compose 插件
docker --version            # 需要 24+（compose v2）
docker compose version      # 需要 v2.20+（用到 env_file.required 语法）

# 2.2 代码与目录
cd /opt && git clone <仓库地址> hr-ai-robot && cd hr-ai-robot
ls docker-compose.yml Dockerfile pyproject.toml alembic.ini   # 四个都应在

# 2.3 时区（面试时间、「今天/明天」全靠它，错了会排错日期）
date                          # 应显示 CST/UTC+8
timedatectl | grep Time       # 不是 Asia/Shanghai 就改：timedatectl set-timezone Asia/Shanghai

# 2.4 端口没被占用
ss -lntp | grep -E ':8000|:5432'   # 拓扑 A 需要 5432 空闲；两种都需要 8000 空闲
```

**准备配置文件**（两种拓扑都从模板复制，不要手写）：

```bash
cp .env.example .env
chmod 600 .env            # 里面有邮箱密码、应用密钥
```

`.env` 里必须确认的几项：

| 变量 | 说明 |
|---|---|
| `DATABASE_URL` | 拓扑 A 可不改（compose 会覆盖）；拓扑 B 填远程库（见 §4.2） |
| `ENVIRONMENT` | 生产填 `prod`（compose 已强制覆盖为 prod） |
| `PUBLIC_BASE_URL` | 改成对外可访问的域名，否则「查看简历」链接在手机上打不开 |
| `MAIL_MODE` / `DINGTALK_MODE` / `FEISHU_MODE` | 真跑必须 `live`；`mock` 只落盘不真发 |
| `AUTO_MIGRATE` | 默认 `true`：启动时自动 `alembic upgrade head`。生产想「先手动迁移再启动」时设 `false` |
| `API_TOKEN`-类鉴权项 | 对外暴露 `/api/v1/*` 前必须设，留空 = 不鉴权 |
| `TZ` | 容器内已固定 `Asia/Shanghai`，无需改 |

---

## 3. 拓扑 A：数据库与应用同机（容器）

### 3.1 设置数据库口令

`docker-compose.yml` 的 `POSTGRES_PASSWORD` 只在**初始化空卷**时生效，所以**第一次启动前**就要定好：

```bash
# 生成一个强口令并写进 .env（compose 会自动读取）
python3 -c "import secrets; print('POSTGRES_PASSWORD=' + secrets.token_urlsafe(24))" >> .env
grep POSTGRES_PASSWORD .env      # 确认只有一行，没有手写的旧值
```

> 卷已经存在后再改这个值**不会生效**。要换口令得进容器：
> `docker compose exec postgres psql -U hr -d hr_ai_robot -c "ALTER USER hr PASSWORD '新口令';"`
> 同时把 `.env` 改掉并重启 app。

### 3.2 启动

```bash
docker compose up -d postgres          # 先只起库
docker compose ps                      # 等 STATUS 出现 (healthy)，通常 5~10 秒

docker compose up -d app               # 再起应用
docker compose logs -f app --tail=80   # 看到 Started server process / dingtalk.stream 即成功
```

`app` 依赖 `postgres: condition: service_healthy`，库没好它不会启动，不需要手写等待脚本。

### 3.3 建表（迁移）

正常情况下 `AUTO_MIGRATE=true` 时应用启动已自动执行 `alembic upgrade head`。手动确认或补跑：

```bash
docker compose exec app uv run --no-dev alembic current   # 应显示 0009_runtime_state (head)
docker compose exec app uv run --no-dev alembic upgrade head
docker compose exec app uv run --no-dev alembic check      # 输出 No new upgrade operations detected. 即一致
```

> `alembic check` 报 `New upgrade operations detected` 说明代码里的模型改了但没生成迁移文件，
> 此时**不要**用 `create_all` 绕过，按 §6.2 生成迁移。

### 3.4 数据落在哪

- 表数据：Docker 卷 `pgdata`（`docker volume ls` 里的 `hr-ai-robot_pgdata`）
- 简历原件、简历包 zip、IMAP 水位、mock 邮件：宿主机 `./var/`（compose 已挂载）

**这两处都要备份**，只备份数据库会丢简历原件。

---

## 4. 拓扑 B：用远程 PostgreSQL

### 4.1 在远程库上建库与账号

以管理员身份连上那台 PG（示例为 `pg.example.internal:5432`）：

```sql
-- 账号（按公司规范命名，别用 admin 跑业务）
CREATE ROLE hr_app LOGIN PASSWORD '换成强口令';
-- 库（编码与时区必须对，否则中文/时间会乱）
CREATE DATABASE hr_ai_robot
  OWNER hr_app
  ENCODING 'UTF8'
  LC_COLLATE 'C'
  LC_CTYPE 'C'
  TEMPLATE template0;
```

> 已存在的库不要重建，改成授权：
> `GRANT ALL PRIVILEGES ON DATABASE hr_ai_robot TO hr_app;`
> 并在库内执行 `GRANT ALL ON SCHEMA public TO hr_app;`

**必须确认的权限**：迁移会 `CREATE TABLE / CREATE INDEX / ALTER`，`hr_app` 需要是库的 owner（或至少 schema public 的 CREATE 权限），否则 `alembic upgrade` 会在第一个版本就失败。

### 4.2 配置连接串

```bash
# .env
DATABASE_URL=postgresql+asyncpg://hr_app:口令@pg.example.internal:5432/hr_ai_robot
```

要点：

- 协议必须是 `postgresql+asyncpg://`，写 `postgresql://` 或其他方言会在建引擎时直接报错。
- 口令里含 `@ : / # ?` 等字符必须做 URL 编码（`@` → `%40`），否则连接串会被截断。
- 远程库的 `pg_hba.conf` 必须允许应用服务器 IP 登录，否则报 `no pg_hba.conf entry`。

先在本机验证连通，再去起容器（省得在容器里绕圈）：

```bash
docker run --rm -e PGPASSWORD='口令' postgres:16-alpine \
  psql -h pg.example.internal -p 15432 -U hr_app -d hr_ai_robot -c "select version();"
```

### 4.3 覆盖 compose 里的 DATABASE_URL（关键）

新建 `docker-compose.override.yml`（Compose 会自动合并，不用改主文件），只覆盖连接串：

```yaml
services:
  app:
    environment:
      # 覆盖主文件里指向 postgres 容器的那行（口令按 §4.2 做好 URL 编码）
      DATABASE_URL: postgresql+asyncpg://hr_app:口令@pg.example.internal:5432/hr_ai_robot
```

启动时**跳过本地 postgres**，用 `--no-deps`：

```bash
docker compose up -d --no-deps app
```

> 为什么必须 `--no-deps`：主文件的 `app.depends_on.postgres` 会顺手把本地 PG 容器也拉起来。
> 拉起来本身无害（反正不会连它），但会白占 5432 端口和磁盘；`--no-deps` 只起 app。
> 注意以后每次更新 app 都要带这个参数（`docker compose up -d --no-deps app`），
> 或者干脆把主文件里的 `postgres` 服务和 `app.depends_on` 一起注释掉，不再保留本地库。

### 4.4 启动与迁移

```bash
docker compose up -d app
docker compose logs -f app --tail=80

docker compose exec app uv run --no-dev alembic current
docker compose exec app uv run --no-dev alembic upgrade head
```

应用启动时会先连库、再跑迁移、再起调度器；连不上库时日志会明确写 `database` 组件失败，不会「假装启动成功」。

---

## 5. 不用容器的本机 / 服务器直跑（可选）

适合临时排查，不适合长期生产（没有进程守护）：

```bash
uv sync                                  # 装依赖（含 dev）
uv run alembic upgrade head              # 先建表
uv run python -m core.main               # 起服务，前台
```

Windows 本机（本项目开发环境）：

```bat
.venv\Scripts\python.exe -m alembic upgrade head
.venv\Scripts\python.exe -m core.main
```

---

## 6. 数据库日常运维

### 6.1 备份（每天至少一次）

**拓扑 A（容器内 PG）**

```bash
mkdir -p /backup
docker compose exec -T postgres \
  pg_dump -U hr -d hr_ai_robot -Fc > /backup/hr_ai_robot_$(date +%F_%H%M).dump
ls -lh /backup                     # 正常应有几百 KB 以上；0 字节说明失败了
```

**拓扑 B（远程 PG）**

```bash
mkdir -p /backup
docker run --rm -e PGPASSWORD='口令' -v /backup:/backup postgres:16-alpine \
  pg_dump -h pg.example.internal -p 15432 -U hr_app -d hr_ai_robot \
  -Fc -f /backup/hr_ai_robot_$(date +%F_%H%M).dump
```

同时备份 `var/`（简历原件与压缩包）：

```bash
tar -czf /backup/var_$(date +%F).tar.gz -C /opt/hr-ai-robot var
```

### 6.2 表结构变更（改代码后）

改了 `model/` 下的任何字段，**必须**生成迁移，不允许手改库：

```bash
# 本机生成迁移文件
uv run alembic revision --autogenerate -m "add xxx field"
# 打开 migrations/versions/xxxx_add_xxx_field.py 检查：有没有误删表/误改类型
uv run alembic upgrade head
uv run alembic check              # 应无 drift
```

### 6.3 恢复

恢复到**新库**最安全（避免覆盖线上数据后才发现备份有问题）：

```bash
# 拓扑 A
docker compose exec -T postgres createdb -U hr hr_ai_robot_restore
docker compose exec -T postgres \
  pg_restore -U hr -d hr_ai_robot_restore --no-owner < /backup/xxx.dump
# 确认数据无误后，再决定是否切库（改 DATABASE_URL 或重命名库）
```

`pg_restore --clean --if-exists` 会先删对象再建，**只对确认可覆盖的库使用**。

### 6.4 清空数据重来（仅测试库）

`scripts/seed.py --reset` **有库名保护**：只允许库名以 `_test` / `_e2e` 结尾，其余直接拒绝。
所以这条命令在线上库跑不通，这是故意的：

```bash
# 只对测试库有效（例：hr_ai_robot_test）
docker compose exec app uv run --no-dev python scripts/seed.py --reset
```

线上要清数据，只能明确地手工做，且**先备份**：

```bash
docker compose exec postgres psql -U hr -d hr_ai_robot \
  -c "TRUNCATE candidates, messages, events, email_threads, supervisor_bindings, supervisors, positions, runtime_state RESTART IDENTITY CASCADE;"
```

该命令保留 `alembic_version`（不要一并 TRUNCATE），迁移版本号不会丢。

---

## 7. 验证部署成功（逐条打勾）

```bash
# 7.1 存活（不探库，库挂了也应 200）
curl -s http://127.0.0.1:8000/livez
# 期望：{"status":"alive"}

# 7.2 健康（探库，库不通返回 503）
curl -s http://127.0.0.1:8000/health
# 期望：status=ok，components.database=postgresql+asyncpg，database_ok=true
#       并核对 im_channel / mail_mode 与你 .env 一致
```

`/health` 里的关键字段：

| 字段 | 期望 | 不对说明什么 |
|---|---|---|
| `components.database` | `postgresql+asyncpg` | 连到了非 PG，或连接串被覆盖 |
| `components.database_ok` | `true` | 库连不上：看 `database_error` |
| `components.database_latency_ms` | 内网 < 20，跨网 < 200 | 持续很大说明网络或库负载有问题 |
| `components.mail_mode` / `im_channel` | 与 `.env` 一致 | 容器读到了旧的 env 文件 |

```bash
# 7.3 迁移版本
docker compose exec app uv run --no-dev alembic current     # 应为 head

# 7.4 端到端冒烟（mock 模式，不发真实邮件）
docker compose exec app uv run --no-dev python scripts/demo.py
```

---

## 8. 升级与回滚

### 8.1 升级

```bash
cd /opt/hr-ai-robot
docker compose exec -T postgres pg_dump -U hr -d hr_ai_robot -Fc > /backup/before_upgrade.dump   # 先备份
git pull
docker compose build app
docker compose up -d app            # 启动时自动 alembic upgrade head
docker compose logs -f app --tail=60
curl -s http://127.0.0.1:8000/health
```

### 8.2 回滚

```bash
# 1) 代码回退
git checkout <上一个 tag/commit>
docker compose build app && docker compose up -d app

# 2) 若新版本已经跑过迁移，按需回退一版（**会删列/删表，先备份**）
docker compose exec app uv run --no-dev alembic downgrade -1
docker compose exec app uv run --no-dev alembic current

# 3) 迁移不可逆时：用 §6.3 的备份恢复
```

> 迁移文件里 `downgrade()` 是空实现的版本，执行 downgrade 只会改版本号、**不会恢复数据**。
> 回滚前先看该文件的 `downgrade` 函数有没有实际逻辑。

---

## 9. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `password authentication failed` | 口令错 / 卷已初始化后改了 `POSTGRES_PASSWORD` | 进容器 `ALTER USER`，并同步 `.env` |
| `no pg_hba.conf entry for host` | 远程库没放行应用 IP | 让 DBA 加 `host all all <IP>/32 scram-sha-256` |
| `InvalidCatalogNameError: database ... does not exist` | 库没建（`create_all` 不会建库） | 按 §4.1 建库 |
| `alembic check` 报 drift | 改了模型没生成迁移 | §6.2 生成并检查迁移 |
| 启动日志 `database_error` 有值但进程还在 | 健康检查不阻塞启动 | 修连接串后 `docker compose restart app` |
| `/health` 503 但 `/livez` 200 | 库不通，进程本身正常 | 先查库，再查网络；不要急着重启容器 |
| 时间差 8 小时 | 服务器/库时区不是 Asia/Shanghai | `timedatectl set-timezone Asia/Shanghai`，PG 侧 `SHOW timezone` |
| 容器重建后简历没了 | 没挂 `./var` | 确认 compose 的 `volumes: ./var:/app/var` 还在 |
| 端口冲突 | 8000/5432 被占 | `ss -lntp` 找占用者，或改 compose 映射 |
| `connect() failed` 但 psql 能连 | 容器内 `localhost` 指容器自己 | 连接串主机名用 `postgres`（拓扑 A）或真实 IP（拓扑 B） |

看日志的三种方式：

```bash
docker compose logs -f app --tail=100        # 应用
docker compose logs -f postgres --tail=50    # 数据库
docker compose exec postgres psql -U hr -d hr_ai_robot -c "select count(*) from candidates;"
```

---

## 10. 安全清单（上线前逐条确认）

- [ ] `.env` 权限 `600`，且**没有**提交进 git（`.gitignore` 已含 `.env`）
- [ ] `POSTGRES_PASSWORD` 不是默认值 `please-change-me`
- [ ] 数据库端口**不**对公网开放（compose 默认只绑 `127.0.0.1:5432`）
- [ ] 应用端口只绑 `127.0.0.1:8000`，对外走 Nginx/Caddy + HTTPS
- [ ] `/api/v1/*` 的 Token 鉴权已开启（留空等于裸奔）
- [ ] 备份任务已加到 crontab，并**实际恢复过一次**（没验证过的备份等于没有）
- [ ] 远程库账号不是超级用户，只授予该库所需权限

---

## 11. 速查

| 项目 | 值 |
|---|---|
| 镜像 | `postgres:16-alpine` |
| 默认库名 | `hr_ai_robot`（**不是** `hr_robot`，旧文档里的写法已过时） |
| 默认账号 | 拓扑 A：`hr`；拓扑 B：按公司规范 |
| 容器内数据库主机名 | `postgres`（不是 `localhost`） |
| 迁移版本 | `migrations/versions/` 共 9 个，head 为 `0009_runtime_state` |
| 自动迁移开关 | `AUTO_MIGRATE=true`（默认） |
| 健康端点 | `/livez`（不探库）、`/health`（探库，503） |
| 数据卷 | `hr-ai-robot_pgdata` + 宿主机 `./var` |
| 关键日志 | `docker compose logs -f app` |
