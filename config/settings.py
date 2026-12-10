"""应用配置：全部来自环境变量 / `.env`，不含任何硬编码凭证。

`config/positions.yaml` 承载业务配置（部门 → 职位 → 主管、筛选规则），
本文件只负责路径、外部系统模式（mock/live）与运行参数。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.logging import get_logger
from schema.config import CompanyConfig, DepartmentConfig, PositionConfig

logger = get_logger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = BASE_DIR / "config"

#: 用哪一份环境配置文件。默认 ``.env``，保持原行为不变。
#: 想按平台拆开时，在**启动进程前**设置，例如：
#:   PowerShell: $env:AIHR_ENV_FILE=".env.dingtalk"; python -m ...
#:   Compose:    $env:AIHR_ENV_FILE=".env.dingtalk"; docker compose up -d
#: 加载顺序：``.env.common`` 先，平台文件后；后者覆盖前者。
#: 注意：环境变量优先于文件；已经 export 的同名变量会覆盖这里读到的值。
_ENV_PLATFORM = Path(
    os.environ.get("AIHR_ENV_FILE", ".env")
).expanduser()
if not _ENV_PLATFORM.is_absolute():
    _ENV_PLATFORM = BASE_DIR / _ENV_PLATFORM
_ENV_FILES = tuple(
    str(path)
    for path in (BASE_DIR / ".env.common", _ENV_PLATFORM)
    if path.exists()
) or (str(BASE_DIR / ".env"),)

#: 这些写法都算「关」。缺字段（老配置）默认**开**——升级不该让模型悄悄消失。
_FALSE_TEXT = {"0", "false", "no", "off", "n"}


def _provider_enabled(item: dict[str, object]) -> bool:
    return str(item.get("enabled", "")).strip().lower() not in _FALSE_TEXT


def _provider_priority(item: dict[str, object], index: int) -> float:
    """优先级：数字小的先试；没填或写坏就按数组下标。

    写坏（``priority: "高"``）不报错而是回落到下标：模型链断掉比"顺序不理想"
    严重得多，配置台保存时已经把非法值挡住了。
    """
    raw = item.get("priority")
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return float(index + 1)
    return value if value > 0 else float(index + 1)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # 运行
    app_name: str = "ai-hr-robot"
    environment: str = "dev"
    # 简历预览链接的对外地址：飞书里点「看简历」时用它拼 URL。
    # 本机跑就保持默认；部署后改成能被 HR 访问到的域名/IP。
    public_base_url: str = "http://127.0.0.1:8000"
    debug: bool = False
    host: str = "0.0.0.0"
    port: int = 8000
    timezone: str = "Asia/Shanghai"

    # 数据库：全链路只支持 PostgreSQL（开发/测试/生产同一套方言）
    database_url: str = "postgresql+asyncpg://hr:hr@localhost:5432/hr_ai_robot"
    db_echo: bool = False
    #: 启动时自动执行 alembic upgrade head（默认开）。关掉它就必须自己先迁移。
    auto_migrate: bool = True

    # ---------- 内部接口鉴权 ----------
    #: 运维接口令牌。配置后 /api/v1/* 必须带 X-API-Token 或 Authorization: Bearer。
    #: 留空 = 不拦截（仅本机开发可以这样），启动日志与 /health 会显示 auth=disabled。
    api_token: str = ""

    # ---------- 配置台（Web）登录 ----------
    #: 配置台登录口令。**留空则配置台直接拒绝打开**——这里刻意不继承 api_token 的
    #: 「留空就放行」习惯：一个能改邮件密码和模型 Key 的页面，宁可打不开，也不能裸奔。
    #: 登录成功后发一个 24 小时有效的签名 cookie；改口令 = 所有已登录浏览器立刻失效。
    admin_password: str = ""
    #: 配置台首次进入用的网址口令；留空则等同于 admin_password。
    #: 单独设它的意义：登录口令可以只让人在网页里输，链接里的口令可以另外发，
    #: 方便「先发个链接给对方」，事后换掉网址口令而不影响已登录的人。
    admin_entry_token: str = ""

    # 路径
    config_path: Path = CONFIG_DIR / "positions.yaml"
    #: 同义词表。只影响「比较」这一步，不改简历上抽出来的字段；文件不存在 = 不扩展。
    alias_path: Path = CONFIG_DIR / "aliases.yaml"
    templates_dir: Path = CONFIG_DIR / "templates"
    var_dir: Path = BASE_DIR / "var"

    # ---------- IM 通道 ----------
    #: 用哪个 IM 平台对接业务：feishu = 飞书；dingtalk = 钉钉；
    #: email = 纯邮件模式（不连接任何 IM，所有通知与审批走邮箱）。
    #: 本期仍是**单平台**（同一时间只有一个在线），业务层不感知差异。
    im_channel: Literal["feishu", "dingtalk", "email"] = "feishu"
    #: 允许启动时把数据库里的渠道状态切到当前 ``IM_CHANNEL``。
    #: 默认 false：多副本部署时，配错 env 的副本会直接拒绝启动，而不是悄悄改全库绑定。
    #: 正式切换平台时临时设为 true，启动一次完成投影后移除。
    allow_im_channel_switch: bool = False
    # 钉钉（必须建「企业内部应用机器人」，群自定义机器人发不了文件也收不到消息）
    dingtalk_mode: Literal["mock", "live"] = "mock"
    #: 后台「凭证与基础信息」里的 Client ID（等同旧称 AppKey）
    dingtalk_app_key: str = ""
    #: Client Secret（等同旧称 AppSecret）。只显示一次，丢了只能重置。
    dingtalk_app_secret: str = ""
    #: 机器人 RobotCode。**发布机器人之后才可见**；发消息、上传媒体都要它。
    dingtalk_robot_code: str = ""
    #: Stream 长连接用的 Client ID，一般与 app_key 相同。留空则自动取 app_key。
    dingtalk_client_id: str = ""
    #: 默认推送群的会话 ID（openConversationId）。**建议填**：留空时靠第一条入站
    #: 消息在内存里学到，进程一重启就丢，首轮推送会失败到有人再 @ 一次机器人为止。
    #: 取法：在群里 @机器人 说一句话，日志 ``dingtalk.inbound_without_staff_id``
    #: 的相邻记录或 ``messages`` 表里的 thread_id 就是它。
    dingtalk_chat_id: str = ""
    #: HR 协调群（HR + 机器人）的会话 ID。第一版单群部署时留空即可，
    #: 留空则 HR 相关消息回退到 ``dingtalk_chat_id`` 那个群。
    dingtalk_hr_chat_id: str = ""
    #: 默认推送目标：group = 全部出站消息进群；user = 走单聊。
    #: 与飞书 ``FEISHU_PUSH_TARGET`` 同义，保持两平台行为一致。
    dingtalk_push_target: Literal["group", "user"] = "group"
    #: 群消息里 @ 谁（钉钉 userId 列表，逗号分隔）。留空 = 不额外 @ 人。
    #: 注：钉钉群机器人本来就只在被 @ 时收到消息，没有「是否必须 @」这个开关。
    dingtalk_mention_user_ids: str = ""

    # 飞书
    feishu_mode: Literal["mock", "live"] = "mock"
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    #: 回调来源校验策略：auto = 有 encrypt_key 就验签名、有 token 就验 token、都没有则
    #: 非 dev 环境直接拒收；strict = 两者必须至少配一个；off = 不校验（仅本地联调）。
    feishu_verify_mode: Literal["auto", "strict", "off"] = "auto"
    # 群机器人（自定义机器人）webhook：2026-11-13 起主管/HR 的推送统一走群，
    # 不再逐个 open_id 单聊私信。留空则自动回落到 open_id 私信（旧行为）。
    feishu_webhook_url: str = ""
    # 群机器人的 chat_id（oc_xxx）：自定义机器人 webhook 不能上传文件，
    # 简历压缩包要用应用身份发到同一个群，必须知道 chat_id。留空则只发文本+本地路径。
    feishu_chat_id: str = ""
    #: HR 协调群（HR + 机器人）：面试通知确认、异常告警、每日摘要固定发这里。
    #: 留空时退回 feishu_chat_id，保持单群部署兼容。
    feishu_hr_chat_id: str = ""
    # group = 全部出站消息进群；user = 保持旧的 open_id 私信
    feishu_push_target: Literal["group", "user"] = "group"
    # 群消息 @ 谁（open_id 列表，逗号分隔）；留空则 @所有人
    feishu_mention_open_ids: str = ""

    # 面试通知确认闸门：True=挂起等 HR 确认后发；False=主管给名单即发。
    #
    # 2026-11-14 晚改回 True。当天早些时候为了「别让主管把同一件事说两遍」把它关掉了，
    # 代价是：主管在群里说错一个名字，就有一封不可撤回的面试邮件发到真人邮箱。
    # 开发阶段的库和邮箱都是真的，这个风险不对称——多问一句只是麻烦，发错一封是对外事故。
    # 需要批量自动约面时再显式打开，并自己承担误发。
    interview_notice_require_confirm: bool = True

    # 确认请求发给谁；留空则发给该岗位主管，填了统一发给这个 HR。
    hr_feishu_open_id: str = ""
    #: 钉钉侧 HR 的 userId。``IM_CHANNEL=dingtalk`` 时用它做 HR 身份判定与确认路由。
    hr_dingtalk_user_id: str = ""

    # 软删除候选人的保留期（天）：超过后 purge 会抹掉 PII 字段并删除简历原件，
    # 只留一行「存在过」的骨架供事件流水与漏斗统计引用。
    candidate_retention_days: int = Field(default=180, ge=30)

    # 语义分影子模式：照常打分并留痕，但通过与否仍按规则分判定。
    #
    # 2026-11-14 默认关闭（=语义分参与判定）。原来默认开着的理由是「怕名单整体平移」，
    # 但实测下来它变成了一种更隐蔽的伤害：模型给了 89/94 分、评语写「技能与 JD 高度重合」，
    # 系统却按关键词规则把这个人淘汰了，两边从来没有对过账。规则负责「拦底线」，
    # 语义负责「分好坏」，两个都要真的生效才谈得上准确。
    semantic_shadow: bool = False

    # LLM
    #: local = 私有化/本地模型：数据不出机器，跳过 PII 脱敏；live/auto 走外部模型，调用前必须脱敏。
    llm_mode: Literal["auto", "live", "off", "local"] = "auto"
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_fallback_models: str = ""
    llm_timeout_seconds: float = Field(default=45.0, gt=0)
    #: 多供应商链（JSON 数组），顺序即降级顺序；留空退回单供应商。
    #: 每项：{"name": "...", "model": "openai/...", "api_base": "http://host:port/v1", "api_key": "..."}
    llm_providers: str = ""
    #: 是否让大模型做深度解析（分维度打分 + 亮点/风险/追问点）
    llm_deep_analysis: bool = True
    #: 读招聘需求截图用的多模态模型（如 qwen2.5-vl / gpt-4o）；留空则图片只保存不识别
    llm_vision_model: str = ""

    # ---------- 权限 / 可靠性 ----------
    #: 主管首次自助绑定是否需要 HR 确认（G-07）。没配 HR 飞书号时自动退回「绑定即生效」。
    supervisor_binding_require_hr_confirm: bool = True
    #: 批量淘汰达到多少人需要二次确认（G-07 高危动作）。1 = 每次都要确认。
    batch_reject_confirm_threshold: int = 3
    #: 面试通知挂起超过多少小时未确认 → 提醒 HR 一次（G-03）。
    interview_confirm_timeout_hours: float = 2.0
    #: 同一个失败出站消息最多自动补发几次（G-08），超过后转人工并告警。
    outbound_max_retry: int = 2
    #: 「待确认超时 + 面试提醒」定时扫描间隔（分钟）。0 = 关闭。
    followup_poll_minutes: int = 15

    # 邮件
    mail_mode: Literal["mock", "live", "off"] = "mock"
    #: 出站通道：smtp = 现有 SMTP；resend = Resend HTTP API。入站仍由 IMAP 或 Resend webhook 决定。
    mail_provider: Literal["smtp", "resend"] = "smtp"
    #: 入站通道：imap = 现有轮询；resend = Resend Receiving webhook。
    mail_inbound_provider: Literal["imap", "resend"] = "imap"
    resend_api_key: str = ""
    resend_webhook_secret: str = ""
    resend_api_base: str = "https://api.resend.com"
    #: Resend 出站发件地址；留空用 HR_MAILBOX。必须是 Resend 已验证域名下的地址。
    resend_from: str = ""
    #: 未处理 webhook 的重试扫描间隔（秒）；0 = 关闭。
    resend_retry_seconds: int = 30
    hr_mailbox: str = "hr@example.com"
    hr_sender_name: str = "星野科技 HR"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_use_ssl: bool = True
    smtp_start_tls: bool = False
    smtp_user: str = ""
    smtp_password: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_use_ssl: bool = True
    imap_user: str = ""
    imap_password: str = ""
    imap_inbox: str = "INBOX"
    imap_poll_limit: int = 30
    #: 允许发件人使用的公司邮箱域名（逗号分隔）。留空 = 不按域名限制。
    #: 只用于「主管/HR 指令」的身份前置过滤，不能替代 HR 二次确认。
    mail_allowed_domains: str = ""

    # 调度
    scheduler_enabled: bool = True
    schedule_cron: str = ""
    #: 主动拉群消息的间隔（秒）。0 = 关闭。
    #: 为什么需要：webhook 要飞书服务器能回连到本机，内网/开发机收不到，
    #: 主管在群里回话系统就成了聋子。主动拉取不依赖入站网络。
    feishu_poll_seconds: int = 10
    #: 拉群消息时是否只处理 @ 了机器人的消息。单群专用场景可关。
    feishu_require_mention: bool = False
    inbound_poll_seconds: int = 300

    # ---------- 派生路径 ----------
    @property
    def resumes_dir(self) -> Path:
        return self.var_dir / "resumes"

    @property
    def packages_dir(self) -> Path:
        return self.var_dir / "packages"

    @property
    def mail_outbox_dir(self) -> Path:
        return self.var_dir / "outbox" / "mail"

    @property
    def mock_inbox_dir(self) -> Path:
        return self.var_dir / "mock_inbox"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def llm_enabled(self) -> bool:
        if self.llm_mode == "off":
            return False
        if self.llm_mode in ("live", "local"):
            return True
        # auto：只要配了「多供应商链」或单供应商 key 就启用
        return bool(self.llm_provider_chain or self.openai_api_key)

    @property
    def llm_local(self) -> bool:
        """私有化模型：数据不出机器，不需要（也不应该）为了合规牺牲抽取质量。"""
        return self.llm_mode == "local"

    @property
    def pii_redaction_enabled(self) -> bool:
        """外部模型调用前是否脱敏。本地模型时关闭。"""
        return not self.llm_local

    @property
    def llm_provider_chain(self) -> list[dict[str, str]]:
        """解析 ``LLM_PROVIDERS``（JSON 数组）为降级顺序列表。

        每项统一成 ``{"name", "model", "api_base", "api_key"}``：
        - ``model`` 没写供应商前缀时补 ``openai/``（三个学院/DeepSeek 端点都是
          OpenAI 兼容的 ``/v1`` 接口，litellm 用 ``openai/`` 前缀 + api_base 即可路由）；
        - 解析失败不抛异常、只返回空列表——配置写坏时静默退回规则抽取，绝不让
          整轮任务因为一个 JSON 写错而崩掉。

        2026-12-10：支持 ``enabled`` / ``priority`` 两个字段（配置台的「停用」和
        「优先级」）。**这两个字段必须在这里过滤/排序，否则页面上那个开关就是装饰品**：
        旧实现只按数组顺序遍历，停用的供应商照样会被调用。
        旧数据没有这两个字段时按原下标排序、视为启用，升级不需要改 ``.env``。
        """
        import json

        raw = (self.llm_providers or "").strip()
        if not raw:
            return []
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(items, list):
            return []

        rows: list[tuple[float, int, dict[str, str]]] = []
        seen: set[tuple[str, str]] = set()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            if not _provider_enabled(item):
                continue
            model = str(item.get("model") or "").strip()
            if not model:
                continue
            if "/" not in model:
                model = f"openai/{model}"
            api_base = str(item.get("api_base") or item.get("api_url") or "").strip()
            # 允许直接贴 /chat/completions 结尾的完整地址，这里统一裁成 base
            for suffix in ("/chat/completions", "/completions"):
                if api_base.endswith(suffix):
                    api_base = api_base[: -len(suffix)]
            api_key = str(item.get("api_key") or "").strip()
            key = (model, api_base)
            if key in seen:
                continue
            seen.add(key)
            entry: dict[str, str] = {
                "name": str(item.get("name") or model),
                "model": model,
                "api_base": api_base,
                "api_key": api_key,
            }
            # 思考型模型会把推理写进 reasoning，max_tokens 偏小时 content 为 null、JSON 抽取失败。
            # 配 "disable_thinking": true 可让 HTTP 直连路径关掉思考。
            if str(item.get("disable_thinking") or "").strip().lower() in {"1", "true", "yes", "on"}:
                entry["disable_thinking"] = "true"
            rows.append((_provider_priority(item, index), index, entry))

        # 稳定排序：优先级相同就按用户排的先后，不因为一次保存把顺序搅乱
        rows.sort(key=lambda row: (row[0], row[1]))
        return [row[2] for row in rows]

    @property
    def llm_fallback_model_list(self) -> list[str]:
        """``LLM_FALLBACK_MODELS`` 逗号分隔的降级候选模型列表（已去空、去重）。"""
        return [m.strip() for m in self.llm_fallback_models.split(",") if m.strip()]

    @property
    def feishu_group_push(self) -> bool:
        """出站是否发到群里。

        2026-11-13 修正：旧实现只认 ``FEISHU_WEBHOOK_URL``，导致「只配了
        ``FEISHU_CHAT_ID`` + 应用凭证」的部署被判成私聊，群机器人与 Agent 问答
        全部静默走 open_id 分支（而 open_id 往往是群 chat_id，发不出去）。
        现在两条通道任有一条即可进群：有 chat_id 用应用身份发，
        只有 webhook 就用自定义机器人发。
        """
        if self.feishu_push_target != "group":
            return False
        return bool((self.feishu_webhook_url or "").strip() or (self.feishu_chat_id or "").strip())

    @property
    def feishu_mention_list(self) -> list[str]:
        return [x.strip() for x in (self.feishu_mention_open_ids or "").split(",") if x.strip()]

    @property
    def mail_live(self) -> bool:
        return self.mail_mode == "live"

    @property
    def resend_from_address(self) -> str:
        return (self.resend_from or self.hr_mailbox or "").strip()

    @property
    def resend_configured(self) -> bool:
        return bool((self.resend_api_key or "").strip())

    @property
    def feishu_live(self) -> bool:
        return self.feishu_mode == "live"

    # ---------------------------------------------------------------- IM 通道
    @property
    def dingtalk_live(self) -> bool:
        return self.dingtalk_mode == "live"

    @property
    def im_is_dingtalk(self) -> bool:
        """当前 IM 通道是不是钉钉。容器装配与定时任务注册都看这一个值。"""
        return self.im_channel == "dingtalk"

    @property
    def im_is_feishu(self) -> bool:
        """当前 IM 通道是不是飞书。"""
        return self.im_channel == "feishu"

    @property
    def im_enabled(self) -> bool:
        """当前是否启用 IM。``email`` 是纯邮件模式，不应再调 IM 客户端。"""
        return self.im_channel in ("feishu", "dingtalk")

    @property
    def mail_allowed_domain_list(self) -> list[str]:
        """``MAIL_ALLOWED_DOMAINS`` 解析成小写域名列表（去空、去 @）。"""
        out: list[str] = []
        for raw in (self.mail_allowed_domains or "").split(","):
            value = raw.strip().lower().lstrip("@")
            if value and value not in out:
                out.append(value)
        return out

    def email_domain_allowed(self, address: str) -> bool:
        """发件邮箱是否在公司允许的域名内；未配置白名单时一律放行。"""
        domains = self.mail_allowed_domain_list
        if not domains:
            return True
        value = (address or "").strip().lower()
        if "@" not in value:
            return False
        domain = value.rsplit("@", 1)[1]
        return any(domain == item or domain.endswith("." + item) for item in domains)

    @property
    def dingtalk_client_id_value(self) -> str:
        """Stream 长连接用的 Client ID：没单独配就沿用 app_key。"""
        return (self.dingtalk_client_id or self.dingtalk_app_key or "").strip()

    @property
    def dingtalk_robot_code_value(self) -> str:
        """机器人编码：留空就用 Client ID。

        官方文档三处都写明「robotCode 即机器人应用的 AppKey」（见
        「企业内部机器人实现在单聊会话互动」「机器人发送群聊消息」）。
        既然如此就不该逼使用者再抄一遍——少一个必填项，少一个填错的地方。
        """
        return (self.dingtalk_robot_code or self.dingtalk_client_id_value or "").strip()

    @property
    def dingtalk_mention_users(self) -> list[str]:
        return [x.strip() for x in (self.dingtalk_mention_user_ids or "").split(",") if x.strip()]

    @property
    def dingtalk_group_push(self) -> bool:
        """是否把出站消息发到群（而不是单聊）。与飞书 push_target 对齐。"""
        return self.dingtalk_push_target == "group"

    # -------------------------------------------------- 渠道无关的群 ID
    # 为什么要有这两个属性：``service/notification.py`` 里有三处兜底直接读
    # ``feishu_chat_id`` / ``feishu_hr_chat_id``。切到钉钉后这两个值仍是飞书的
    # 群 ID（或空），于是「HR 告警」「面试确认」会静默发不出去——不报错、只少一条
    # 消息，最难查。把「当前渠道该用哪个群」收敛到一处，调用方不再关心平台。
    @property
    def default_chat_id(self) -> str:
        """当前渠道的默认群会话 ID（文件没有专属群时发这里）。"""
        if self.im_channel == "email":
            return ""
        if self.im_is_dingtalk:
            return (self.dingtalk_chat_id or "").strip()
        return (self.feishu_chat_id or "").strip()

    @property
    def hr_chat_id(self) -> str:
        """HR 协调群：面试通知确认、异常告警固定发这里。

        钉钉第一版单群部署：``DINGTALK_HR_CHAT_ID`` 留空时回退到 ``DINGTALK_CHAT_ID``，
        两者都空则返回空串，由调用方回退到「全局群 / 单聊」，行为与飞书少配 HR 群时一致。
        """
        if self.im_channel == "email":
            return ""
        if self.im_is_dingtalk:
            return (self.dingtalk_hr_chat_id or self.dingtalk_chat_id or "").strip()
        return (self.feishu_hr_chat_id or "").strip()

    @property
    def chat_channel(self) -> str:
        """当前 IM 渠道名，写进 ``messages.channel`` / ``seen_inbound`` 用。

        和 ``im_channel`` 的区别：这里只用于留痕与幂等键，取值与
        ``schema.message.ChannelName`` 保持一致。
        """
        return "dingtalk" if self.im_is_dingtalk else self.im_channel

    @property
    def hr_im_user_id(self) -> str:
        """当前 IM 渠道下 HR 的外部账号；纯邮件模式返回空串。"""
        if not self.im_enabled:
            return ""
        value = self.hr_dingtalk_user_id if self.im_is_dingtalk else self.hr_feishu_open_id
        return (value or "").strip()


    @property
    def is_production(self) -> bool:
        """是否按生产环境对待：prod 下无鉴权直接拒绝启动（见 lifespan）。

        显式白名单 dev/test，其余拼写一律按生产处理——拼错环境名时
       宁可拦住也不裸奔。
        """
        return self.environment.strip().lower() not in ("", "dev", "development", "test", "local")

    @property
    def outbound_guard(self) -> dict[str, object]:
        """对外动作的**生效**边界：启动日志与 ``/health`` 共用这一份。

        为什么要有它：``.env`` 里显式写的值优先级高于代码默认值，
        于是"改了代码里的默认值、以为行为变了"这类事故不会报任何错。
        2026-11-14 就发生过一次：``SEMANTIC_SHADOW`` 代码里改成 False、
        ``.env`` 里还留着 true，五个岗位配的语义权重实际生效为 0。

        把三个会对外产生后果的开关打在一处，比事后翻代码猜要快得多。
        """
        return {
            "mail_mode": self.mail_mode,
            "feishu_mode": self.feishu_mode,
            "feishu_push_target": self.feishu_push_target,
            "interview_notice_confirm": self.interview_notice_require_confirm,
            "semantic_shadow": self.semantic_shadow,
            # 真实发信 + 无人工确认 = 一条群消息就能给真人发不可撤回的邮件
            "unguarded_outbound": self.mail_live and not self.interview_notice_require_confirm,
        }

    def ensure_dirs(self) -> None:
        for path in (
            self.var_dir,
            self.resumes_dir,
            self.packages_dir,
            self.mail_outbox_dir,
            self.mock_inbox_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def load_company_config(self) -> CompanyConfig:
        """读取业务配置；文件缺失或格式错误直接抛出，避免“静默跑空轮”。

        ``config/positions.d/*.yaml`` 是主管发 JD 后由机器人自动生成的岗位，
        这里合并进主配置——加岗位不用改 ``positions.yaml``。
        """
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        config = CompanyConfig.model_validate(raw)
        # 先并部门草稿，再并岗位草稿：新部门里的岗位要先有归属，后面的岗位覆盖
        # 才能找到目标部门。
        # 先合并公司覆盖层，再并部门草稿、岗位草稿。
        _merge_company_overlay(config, self.config_path.parent / "company.d")
        _merge_draft_departments(config, self.config_path.parent / "departments.d")
        _merge_draft_positions(config, self.config_path.parent / "positions.d")
        return config


def _merge_draft_departments(config: CompanyConfig, draft_dir: Path) -> None:
    """把 ``departments.d`` 下的部门草稿并入配置。

    两类情况分开处理，因为风险完全不同：

    - **部门已存在**：只替换它的 ``supervisor``（姓名、称呼、邮箱、预置 open_id）。
      岗位列表、部门名、历史候选人的归属**一个字都不动**。删/改一个部门会影响
      历史数据，所以仍然不允许通过草稿做——那是手改 ``positions.yaml`` 的事。
    - **部门不存在**：整份追加。这是「新增部门」的通道。

    为什么需要「覆盖主管」这一条：2026-12 加配置台时，IT 主管在网页上把技术部
    主管从张三换成李四，页面提示保存成功、服务重启后还是张三。原因是这里原来
    ``if department.name in existing: continue`` —— 顺应老逻辑的后果是「保存成功
    但不生效」，这是最难查的一类失败。
    """
    if not draft_dir.is_dir():
        return
    by_name = {department.name: department for department in config.departments}
    for path in sorted(draft_dir.glob("*.yaml")):
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            department = DepartmentConfig.model_validate(payload)
        except Exception:  # noqa: BLE001 - 单个文件坏掉不影响主配置加载
            logger.warning("config.draft_department_invalid", extra={"path": str(path)})
            continue
        existing = by_name.get(department.name)
        if existing is not None:
            if "supervisor" in payload:
                existing.supervisor = department.supervisor
                logger.info(
                    "config.draft_supervisor_applied",
                    extra={"path": str(path), "department": department.name},
                )
            continue
        config.departments.append(department)
        by_name[department.name] = department


def _merge_draft_positions(config: CompanyConfig, draft_dir: Path) -> None:
    """把 positions.d 下的岗位文件并入配置；**同 code 的草稿覆盖主配置**。

    为什么草稿优先：``positions.d`` 里的文件是 HR 后来在飞书里说的要求，
    比手写的 ``positions.yaml`` 新，理应盖掉旧的那份。

    2026-11-14 之前这里写的是「同 code 以主配置为准，直接 continue」，后果是：
    HR 说「后端岗改成五年经验」→ 模型抽出 ``backend_senior``（撞上主配置的 code）
    → 草稿被丢掉 → 但 ``JobIntakeService.apply`` 已经写盘、``position.intaken``
    事件也记了、回复还说「已录入」。**配置一个字没变，人却被告诉改好了**，
    这是最难查的一种失败。现在改成覆盖。

    覆盖时要先从**所有**部门摘掉同 code 的旧条目再挂到新部门：
    否则 HR 把一个岗位从技术部调到产品部，会出现两个部门各有一份同 code 的岗位。
    """
    if not draft_dir.is_dir():
        return
    by_name = {d.name: d for d in config.departments}
    default_department = config.departments[0] if config.departments else None
    for path in sorted(draft_dir.glob("*.yaml")):
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            position = PositionConfig.model_validate(payload)
        except Exception:  # noqa: BLE001 - 单个文件坏掉不影响主配置加载
            logger.warning("config.draft_position_invalid", extra={"path": str(path)})
            continue

        department = by_name.get(position.department or "") or default_department
        if department is None:
            continue
        position.department = department.name

        for other in config.departments:
            kept = [p for p in other.positions if p.code != position.code]
            if len(kept) != len(other.positions):
                # 重新赋值而不是原地 remove：pydantic 模型列表改了才稳妥，
                # 也避免遍历时为「当前部门」和「旧部门」是同一个对象而漏摘。
                other.positions = kept
        department.positions.append(position)


def _merge_company_overlay(config: CompanyConfig, draft_dir: Path) -> None:
    """把 ``company.d/company.yaml`` 覆盖到公司/邮箱/调度信息上。

    配置台修改公司资料时不动 ``positions.yaml``（那是 HR 手工维护的主文件），
    只写一个运行期覆盖层；没有这个文件时完全沿用主配置。
    """
    path = draft_dir / "company.yaml"
    if not path.exists():
        return
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - 覆盖层坏掉不影响主配置
        logger.warning("config.company_overlay_invalid", extra={"path": str(path)})
        return
    from schema.config import CompanyInfo, MailboxConfig, ScheduleConfig

    for key, model in (
        ("company", CompanyInfo),
        ("mailbox", MailboxConfig),
        ("schedule", ScheduleConfig),
    ):
        if isinstance(payload.get(key), dict):
            try:
                setattr(config, key, model.model_validate(payload[key]))
            except Exception:  # noqa: BLE001
                logger.warning(
                    "config.company_overlay_field_invalid",
                    extra={"path": str(path), "field": key},
                )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """测试用：改动环境变量后强制重新读取。"""
    get_settings.cache_clear()
