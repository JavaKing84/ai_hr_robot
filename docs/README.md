# 文档索引

本目录存放 hr-ai-robot 项目的**补充文档**（按需查阅）。根目录的 `README.md`、`AGENT.md` 是进门必读，本目录是深入细节时的参考。

## 目录结构

```
docs/
├── README.md                  # 本文件：总索引
├── 改动记录.md                # 【先看这个】按时间倒查每次改了什么、为什么、怎么验证
├── API.md                     # 所有 HTTP 接口文档（业务 + 配置台 + Resend）
├── DECISIONS.md               # 决策台账
│
├── product/
│   └── 产品介绍.md            # 当前产品定位、角色、闭环、边界
│
├── design/                    # 设计与架构
│   ├── architecture.md        # 架构与各阶段时序图
│   ├── 钉钉适配方案.md
│   └── 配置台v2_设计_20261210.md
│
├── ops/                       # 部署与运维
│   ├── deployment.md          # 当前部署手册（Linux/Docker/TLS/备份）
│   ├── pg-deployment.md       # PostgreSQL 两种拓扑与排障
│   ├── Resend邮件链路.md      # Resend 验签、Receiving API、附件、线程
│   ├── 钉钉机器人创建清单.md
│   ├── database-setup.md
│   ├── llm-setup.md
│   ├── unattended-protocol.md
│   ├── UNATTENDED_EXECUTION_LOG.md # 本次交付执行记录
│   └── DELIVERY_REPORT.md     # 最终交付报告（验收后生成）
│
├── guide/
│   ├── 快速开始_非技术版.md  # 给 HR/主管：从登录到试跑，含 FAQ 与名词表
│   ├── IT管理员配置手册.md    # 配置台逐页说明
│   └── 飞书自然语言助手.md
│
├── quality/                   # 质量与测试
│   ├── testing-report.md
│   ├── known-limitations.md
│   └── ...
│
└── archive/                   # 归档
```

## 按角色入口

| 你是谁 | 先看什么 |
|---|---|
| **HR / 部门主管 / 非技术同事** | `guide/快速开始_非技术版.md` → `product/产品介绍.md` |
| **公司 IT（装系统、配页面）** | `ops/deployment.md` → `guide/IT管理员配置手册.md` → `guide/快速开始_非技术版.md` |
| **接手/评审的人** | 根目录 `README.md` → `AGENT.md` → `docs/改动记录.md` → 本目录 `API.md`、`DECISIONS.md` |
| **要知道最近改了什么** | `改动记录.md`（append-only，按时间追加） |
| **要部署上线** | `ops/`（database-setup → llm-setup → unattended-protocol） |
| **要跑测试/验收** | `quality/testing-report.md` + `guide/最简测试指南.md` |
| **想了解怎么设计的** | `design/`（architecture → innovation-statement） |
| **排查问题** | `quality/known-limitations.md` |

## 维护约定

- **每次改动都要记**：改代码 / 改配置 / 做一次性任务后，在 `docs/改动记录.md` 末尾追加一条（改了什么、为什么、改了哪些文件、怎么验证、还剩什么问题）。这是硬性约定，不是可选。
- **新增文档**：判断它属于哪一类，放进对应子目录，并在此索引登记一行。
- **功能/架构变化**：同步更新 `design/architecture.md` 和根目录 `AGENT.md` 的「文档地图」。
- **方案落地后**：从 `quality/pdf-isolation-plan.md` 这类「计划」文档，移到正式文档，计划原文进 `archive/`。
- **临时记录**：类似 `OPTIMIZATION-NOTES.md` 的临时交付物，验收通过后移入 `archive/` 或删除。
