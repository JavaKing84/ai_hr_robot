"""可编辑配置的**唯一真相**：字段清单、类型、范围、风险提示、错误文案。

为什么要有这一层：页面表单和 JSON 接口是两条提交路径，各写一套 ``if`` 早晚分叉——
出现过「页面说端口要填数字、接口默默存了 ``abc``」这种偏差。这里把校验收成一份，
两边都调 :func:`collect`，错误文案也只在这里定义一次。

本期只覆盖两个 section（``models`` / ``system``）；``email`` / ``im`` / ``departments``
在 P2 接进来，加字段只改这份表，不动路由。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

#: 模型模式。显示文案与校验都从这里取，避免页面和接口各写一份。
MODE_LABELS: dict[str, str] = {
    "auto": "auto（有 Key 就用模型，调不通退回规则）",
    "live": "live（必须用大模型，失败即失败）",
    "off": "off（只用规则，不调模型）",
    "local": "local（本地/私有化模型，跳过脱敏）",
}

#: 页面上「改动原因」的长度限制。审计里"为什么改"比"改了什么"更值钱，
#: 但也不能让人被一个 2000 字的必填框劝退。
#: 下限取 3：「换人」「调序」这类 2–3 字的记法是真会有人写的，卡在 4 字只会
#: 让人随手补个"改一下"凑数——那反倒把审计写成了噪音。
REASON_MIN = 3
REASON_MAX = 200

#: 复选框「我知道后果」的字段前缀。
ACK_PREFIX = "ack_"


class FieldError(ValueError):
    """单个字段校验失败。消息直接显示在字段下方。"""


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str = "text"  # text / bool / int / float / enum
    choices: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    help: str = ""
    #: 改了会怎样（人话）。空 = 这行不需要警告
    risk: str = ""
    #: 是否强制勾选「我知道后果」。和 risk 分开：有些项要提醒但不必拦
    require_ack: bool = False
    #: 是否要重启才生效
    restart: bool = False
    #: 密钥字段：预演与错误文案里只说「已更新」，不回显值
    secret: bool = False

    @property
    def attr(self) -> str:
        return self.key.lower()


TRUE_TEXT = ("1", "true", "yes", "on", "y")


# --------------------------------------------------------------------------- #
# 字段清单
# --------------------------------------------------------------------------- #
SYSTEM_FIELDS: tuple[Field, ...] = (
    Field(
        key="INTERVIEW_NOTICE_REQUIRE_CONFIRM",
        label="面试通知需主管确认后才发",
        kind="bool",
        help="开着：生成通知后先发给主管确认，确认后才发候选人。关掉等于群里一句话就能给真人发信。",
        risk="关掉后，任何触发面试安排的消息都会立刻给候选人发邮件，且不可撤回。",
        require_ack=True,
        restart=False,
    ),
    Field(
        key="SUPERVISOR_BINDING_REQUIRE_HR_CONFIRM",
        label="主管绑定部门需 HR 确认",
        kind="bool",
        help="开着：主管说「绑定技术部」后，要 HR 回「同意」才真正生效。",
        risk="关掉后，任何在群里的人说一句「绑定技术部」就能拿到该部门的简历包。",
        require_ack=True,
    ),
    Field(
        key="SEMANTIC_SHADOW",
        label="语义评分影子模式",
        kind="bool",
        help="开着：语义分只记录不影响筛选（调权重时用）。关掉：语义分真正参与打分。",
        risk="关掉会让语义权重真正影响淘汰结果；改之前先确认 screening 权重已经调好。",
        require_ack=True,
    ),
    Field(
        key="BATCH_REJECT_CONFIRM_THRESHOLD",
        label="一次淘汰多少人需要二次确认",
        kind="int",
        minimum=1,
        maximum=100,
        help="一轮里被淘汰的人数达到这个值时，先问 HR 一句再执行。",
    ),
    Field(
        key="INTERVIEW_CONFIRM_TIMEOUT_HOURS",
        label="面试确认超时（小时）",
        kind="float",
        minimum=0.5,
        maximum=72,
        help="发出确认请示后多久没回复就提醒 HR。太小会频繁打扰，太大会让候选人等太久。",
    ),
    Field(
        key="FOLLOWUP_POLL_MINUTES",
        label="跟进任务间隔（分钟）",
        kind="int",
        minimum=0,
        maximum=1440,
        help="0 = 关闭跟进任务（待确认超时提醒、面试前提醒都不会发）。",
    ),
    Field(
        key="OUTBOUND_MAX_RETRY",
        label="外发失败重试次数",
        kind="int",
        minimum=0,
        maximum=10,
        help="发消息/发邮件失败后最多重试几次。0 = 不重试。",
    ),
)

MODELS_MODE_FIELD = Field(
    key="LLM_MODE",
    label="模型模式",
    kind="enum",
    choices=("auto", "live", "off", "local"),
    help="不确定就选 auto：配了 Key 就用模型，调不通就退回关键词规则，不会把一轮任务搞崩。",
    risk="改成 live 后，模型调不通会让整轮任务失败（不再退回规则）；改成 off 则完全不用模型。",
    require_ack=True,
)

SECTIONS: dict[str, tuple[Field, ...]] = {
    "system": SYSTEM_FIELDS,
    # models 页的 provider 行是动态数组，不在字段表里；这里只放「模式」一个标量
    "models": (MODELS_MODE_FIELD,),
}

# --------------------------------------------------------------------------- #
# 连接配置：办公软件 / 邮箱（页面与 JSON API 共用同一份白名单）
# --------------------------------------------------------------------------- #
IM_FIELDS: tuple[Field, ...] = (
    Field("IM_CHANNEL", "主办公软件", "enum", ("feishu", "dingtalk", "email"), restart=True),
    Field("FEISHU_MODE", "飞书模式", "enum", ("live", "mock")),
    Field("FEISHU_APP_ID", "飞书 App ID"),
    Field("FEISHU_APP_SECRET", "飞书 App Secret", secret=True),
    Field("FEISHU_CHAT_ID", "飞书群 chat_id"),
    Field("FEISHU_HR_CHAT_ID", "飞书 HR 协调群 chat_id"),
    Field("FEISHU_PUSH_TARGET", "飞书推送目标", "enum", ("group", "user")),
    Field("FEISHU_MENTION_OPEN_IDS", "飞书群 @ 人员"),
    Field("FEISHU_WEBHOOK_URL", "飞书群 webhook", secret=True),
    Field("FEISHU_VERIFY_MODE", "飞书回调校验", "enum", ("auto", "strict", "off")),
    Field("FEISHU_VERIFICATION_TOKEN", "飞书 Verification Token", secret=True),
    Field("FEISHU_ENCRYPT_KEY", "飞书 Encrypt Key", secret=True),
    Field("HR_FEISHU_OPEN_ID", "HR 飞书 open_id"),
    Field("DINGTALK_MODE", "钉钉模式", "enum", ("live", "mock")),
    Field("DINGTALK_APP_KEY", "钉钉 Client ID / AppKey"),
    Field("DINGTALK_APP_SECRET", "钉钉 Client Secret", secret=True),
    Field("DINGTALK_CLIENT_ID", "钉钉 Stream Client ID"),
    Field("DINGTALK_ROBOT_CODE", "钉钉 RobotCode"),
    Field("DINGTALK_CHAT_ID", "钉钉默认群 ID"),
    Field("DINGTALK_HR_CHAT_ID", "钉钉 HR 协调群 ID"),
    Field("DINGTALK_PUSH_TARGET", "钉钉推送目标", "enum", ("group", "user")),
    Field("DINGTALK_MENTION_USER_IDS", "钉钉群 @ 人员"),
    Field("HR_DINGTALK_USER_ID", "HR 钉钉 userId"),
)

EMAIL_FIELDS: tuple[Field, ...] = (
    Field("MAIL_MODE", "邮件模式", "enum", ("live", "mock", "off")),
    Field("MAIL_PROVIDER", "出站通道", "enum", ("smtp", "resend")),
    Field("MAIL_INBOUND_PROVIDER", "入站通道", "enum", ("imap", "resend")),
    Field("HR_MAILBOX", "HR 邮箱"),
    Field("HR_SENDER_NAME", "发件人显示名"),
    Field("MAIL_ALLOWED_DOMAINS", "允许的主管/HR 邮箱域名"),
    Field("SMTP_HOST", "SMTP 主机"),
    Field("SMTP_PORT", "SMTP 端口", "int", minimum=1, maximum=65535),
    Field("SMTP_USER", "SMTP 账号"),
    Field("SMTP_PASSWORD", "SMTP 密码", secret=True),
    Field("IMAP_HOST", "IMAP 主机"),
    Field("IMAP_PORT", "IMAP 端口", "int", minimum=1, maximum=65535),
    Field("IMAP_USER", "IMAP 账号"),
    Field("IMAP_PASSWORD", "IMAP 密码", secret=True),
    Field("IMAP_INBOX", "收件文件夹"),
    Field("INBOUND_POLL_SECONDS", "邮件轮询秒数", "int", minimum=0, maximum=86400),
    Field("RESEND_API_KEY", "Resend API Key", secret=True),
    Field("RESEND_WEBHOOK_SECRET", "Resend Webhook 签名密钥", secret=True),
    Field("RESEND_FROM", "Resend 发件地址"),
    Field("RESEND_RETRY_SECONDS", "Resend 事件重试间隔秒数", "int", minimum=0, maximum=3600),
)

SECTIONS["im"] = IM_FIELDS
SECTIONS["email"] = EMAIL_FIELDS
SECTIONS["conn"] = IM_FIELDS + EMAIL_FIELDS


def section(section_name: str) -> tuple[Field, ...]:
    try:
        return SECTIONS[section_name]
    except KeyError as exc:  # pragma: no cover - 路由只传固定值
        raise FieldError(f"未知配置分区：{section_name}") from exc


def find(key: str) -> Field | None:
    for fields in SECTIONS.values():
        for item in fields:
            if item.key == key:
                return item
    return None


# --------------------------------------------------------------------------- #
# 值与校验
# --------------------------------------------------------------------------- #
def _as_bool(raw: object) -> bool:
    return str(raw or "").strip().lower() in TRUE_TEXT


def current_text(item: Field, settings: Any) -> str:
    """当前值统一成和表单提交值可比的形式。"""
    raw = getattr(settings, item.attr, "")
    if item.kind == "bool":
        return "true" if bool(raw) else "false"
    if item.kind in ("int", "float"):
        return str(raw)
    return str(raw or "").strip()


def coerce(item: Field, raw: object) -> str:
    """把提交值转成要写进 ``.env`` 的字符串；不合法抛 :class:`FieldError`。"""
    text = str(raw or "").strip()
    if item.kind == "bool":
        return "true" if _as_bool(text) else "false"
    if item.kind == "enum":
        if text not in item.choices:
            raise FieldError(f"{item.label} 只能是 {' / '.join(item.choices)}")
        return text
    if item.kind in ("int", "float"):
        if not text:
            raise FieldError(f"{item.label} 不能为空")
        try:
            value = int(text) if item.kind == "int" else float(text)
        except ValueError as exc:
            hint = "整数" if item.kind == "int" else "数字"
            raise FieldError(f"{item.label} 得填{hint}，现在是「{text}」") from exc
        if item.minimum is not None and value < item.minimum:
            raise FieldError(f"{item.label} 不能小于 {_num(item.minimum)}")
        if item.maximum is not None and value > item.maximum:
            raise FieldError(f"{item.label} 不能大于 {_num(item.maximum)}")
        return str(value)
    return text


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def validate_reason(raw: str) -> str:
    reason = (raw or "").strip()
    if len(reason) < REASON_MIN:
        raise FieldError(f"请填写改动原因（至少 {REASON_MIN} 个字），审计里要用")
    if len(reason) > REASON_MAX:
        raise FieldError(f"改动原因太长了（最多 {REASON_MAX} 字）")
    return reason


def collect(
    section_name: str, form: Mapping[str, Any], settings: Any
) -> tuple[dict[str, str], list[str], list[str]]:
    """按字段表收表单。

    返回 ``(要写入的键值, 错误文案, 需要确认但没勾的键)``。
    只认字段表里有的键——多提交的键会被直接丢掉，所以接口层面也绕不过白名单。
    """
    updates: dict[str, str] = {}
    errors: list[str] = []
    missing_ack: list[str] = []
    for item in section(section_name):
        if item.key not in form:
            continue
        if item.kind == "bool":
            # 模板先放 hidden=false，勾选后提交 true，取最后一个
            values = getattr(form, "getlist", lambda _k: [])(item.key)
            raw: object = values[-1] if values else "false"
        else:
            raw = form.get(item.key)
        # 密钥留空 = 不修改；传回掩码（***）= 也不修改。页面与接口共用这个约定。
        if item.secret and (not str(raw or "").strip() or "***" in str(raw)):
            continue
        try:
            value = coerce(item, raw)
        except FieldError as exc:
            errors.append(str(exc))
            continue

        current = current_text(item, settings)
        if value == current:
            # 没变的键不写。表单会把整页字段一起提交，如果照单全收，
            # 保存一个参数就会顺手把另外六个键固化进 .env（原本没写的行也出现了），
            # 审计里还会记成「改了七个键」——和实际做的事完全不是一回事。
            continue

        if item.require_ack:
            ack = getattr(form, "getlist", lambda _k: [])(f"{ACK_PREFIX}{item.key}")
            if not ack or not _as_bool(ack[-1]):
                missing_ack.append(item.label)
        updates[item.key] = value
    return updates, errors, missing_ack


def view(section_name: str, settings: Any) -> list[dict[str, Any]]:
    """渲染用：字段 + 当前值 + 是否已设置。"""
    out: list[dict[str, Any]] = []
    for item in section(section_name):
        raw = getattr(settings, item.attr, "")
        out.append(
            {
                "key": item.key,
                "label": item.label,
                "kind": item.kind,
                "value": current_text(item, settings),
                "choices": item.choices,
                "choice_labels": MODE_LABELS if item.kind == "enum" else {},
                "help": item.help,
                "risk": item.risk,
                "require_ack": item.require_ack,
                "restart": item.restart,
                "default": str(raw),
            }
        )
    return out


__all__ = [
    "ACK_PREFIX",
    "MODELS_MODE_FIELD",
    "MODE_LABELS",
    "REASON_MAX",
    "REASON_MIN",
    "SECTIONS",
    "SYSTEM_FIELDS",
    "Field",
    "FieldError",
    "coerce",
    "collect",
    "current_text",
    "find",
    "section",
    "validate_reason",
    "view",
]
