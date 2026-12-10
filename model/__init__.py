"""ORM 模型导出：``import model`` 即完成全部表的注册（建表 / 迁移依赖此行为）。"""

from model.candidate import Candidate, CandidateStatus
from model.config_audit import ConfigAudit
from model.email_thread import EmailThread, ThreadKind
from model.event import Actor, Event
from model.inbound_email_event import InboundEmailEvent
from model.message import Channel, Direction, Message
from model.position import Position
from model.runtime_state import RuntimeState
from model.supervisor import Supervisor
from model.supervisor_binding import SupervisorBinding

__all__ = [
    "Candidate",
    "CandidateStatus",
    "ConfigAudit",
    "EmailThread",
    "ThreadKind",
    "Actor",
    "Event",
    "InboundEmailEvent",
    "Channel",
    "Direction",
    "Message",
    "Position",
    "RuntimeState",
    "Supervisor",
    "SupervisorBinding",
]
