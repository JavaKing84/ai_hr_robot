"""部门主管：飞书定向推送 + 邮箱副本（支持“在原邮件上回复”这条路径）。

**2026-11-14 改成「可自助绑定」**，原因是实测出来的两个硬事实：

1. ``feishu_open_id`` 是**应用内**用户标识。同一个人在你这个应用里是一个 ``ou_xxx``，
   在另一个应用里是另一个值。让 HR 从别处抄一个填进 YAML，抄对了也可能是错的应用视角。
2. 上线后 HR 根本拿不到这个值：飞书后台的用户列表里显示的是 user_id / 邮箱，
   open_id 要靠 API 才看得到。让客户「先跑个脚本再填配置」不叫产品。

所以现在的主管记录分成两半：
- **配置里能写死的**：``code``（部门稳定标识）、姓名、称呼、邮箱；
- **运行期自己长出来的**：``bound_open_id``（他在群里说一句「绑定技术部」时由事件带的
  ``sender.sender_id.open_id`` 写入）、``chat_id``（绑定时所在群）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from model.base import TimestampMixin

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注，避免 model 之间循环导入
    from model.position import Position


class Supervisor(TimestampMixin, Base):
    __tablename__ = "supervisors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(32), default="")
    department: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: 部门稳定标识（默认等于部门名）。upsert 用它做键，不能用 open_id——
    #: 那个字段允许为空，而 NULL 之间互不相等，用空值当键会把所有主管合并成一条。
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True, default="")
    #: 配置里预置的 open_id（可空）。空 = 还没绑定，等他自己在群里认领。
    feishu_open_id: Mapped[str | None] = mapped_column(
        String(128), unique=True, index=True, nullable=True
    )
    #: 配置里预置的钉钉 userId（可空）。钉钉 userId 通常为数字/工号，不能套用 ou_ 校验。
    dingtalk_user_id: Mapped[str | None] = mapped_column(
        String(128), index=True, nullable=True
    )
    #: 自助绑定拿到的平台 ID（渠道无关；具体是 open_id 还是 userId 由绑定渠道决定）。
    bound_open_id: Mapped[str | None] = mapped_column(
        String(128), unique=True, index=True, nullable=True
    )
    #: 绑定时所在群。切到「私聊推送」（FEISHU_PUSH_TARGET=user）后发文件仍需要 chat_id。
    chat_id: Mapped[str] = mapped_column(String(128), default="")
    #: IT 预置的部门群：飞书 oc_xxx / 钉钉 openConversationId。
    feishu_chat_id: Mapped[str] = mapped_column(String(128), default="")
    dingtalk_chat_id: Mapped[str] = mapped_column(String(128), default="")
    email: Mapped[str] = mapped_column(String(255), default="")

    @property
    def effective_open_id(self) -> str:
        """真正该发到哪个平台 ID：自助绑定优先，配置值兜底。

        兼容旧行为：飞书字段优先；只有飞书为空时才回落到钉钉 userId。
        钉钉专用路径应使用 :meth:`effective_user_id`，避免两个平台都预置时选错。
        """
        return (self.bound_open_id or self.feishu_open_id or self.dingtalk_user_id or "").strip()

    def effective_user_id(self, channel: str) -> str:
        """按当前渠道返回应发送的平台 ID：自助绑定优先，再取该渠道的预置值。"""
        bound = (self.bound_open_id or "").strip()
        if bound:
            return bound
        if (channel or "").lower() == "dingtalk":
            return (self.dingtalk_user_id or "").strip()
        return (self.feishu_open_id or "").strip()

    def preset_chat_id(self, channel: str) -> str:
        """IT 预置的部门群 ID（不包含运行期绑定值）。"""
        if (channel or "").lower() == "dingtalk":
            return (self.dingtalk_chat_id or "").strip()
        return (self.feishu_chat_id or "").strip()

    @property
    def is_bound(self) -> bool:
        return bool(self.effective_open_id)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Supervisor {self.name} {self.department} bound={self.is_bound}>"


def supervisor_from_position(position: "Position") -> "Supervisor | None":
    """用职位上冗余的主管信息拼一个「临时主管」对象（**不写库**）。

    为什么需要它：现实里多个部门主管常常共用同一个飞书号（演示环境里三位主管的
    ``feishu_open_id`` 都是 HR 本人），同步时会被挤成一行、只剩最后一个部门的主管。
    职位表反而完整保存了每个岗位的主管姓名/邮箱/飞书号，所以「邮件按发件地址认人」
    必须回落到职位配置，否则只会在 supervisors 表里查到一个人，其他主管的回信
    被判成陌生人丢掉。

    返回的对象只用于读取 ``name/title/email/feishu_open_id``，不加入会话；
    调用方不要对它执行 ``session.add`` / ``delete``。
    """
    if position is None:  # pragma: no cover - 防御
        return None
    if not position.supervisor_email and not position.supervisor_open_id and not position.supervisor_dingtalk_id:
        return None
    return Supervisor(
        name=position.supervisor_name or "主管",
        title=position.supervisor_title or "",
        department=position.department or "",
        code=position.department or "",
        feishu_open_id=position.supervisor_open_id or None,
        dingtalk_user_id=position.supervisor_dingtalk_id or None,
        email=position.supervisor_email or "",
    )


__all__ = ["Supervisor", "supervisor_from_position"]
