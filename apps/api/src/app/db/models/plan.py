"""计划表：plan 模式产出的计划文件记录。

每调用一次 write_plan 工具就落一行，前端据此渲染计划卡片并承载
「执行 / 丢弃 / 修改意见」三种决策。计划正文同时存一份在 content 列：
前端从消息 parts 和历史接口还原卡片时不必再经 WS 去读沙箱文件，
也避免沙箱被回收后卡片内容丢失。
"""

from enum import StrEnum

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.db.ids import ID_LENGTH, new_id


class PlanStatus(StrEnum):
    """计划状态。"""

    pending = "pending"  # 待用户决策
    executed = "executed"  # 用户点了执行
    discarded = "discarded"  # 用户点了丢弃


class Plan(Base, TimestampMixin):
    """一份计划（对应工作区 .code-agent/plan-<id>.md）。"""

    __tablename__ = "plans"

    id: Mapped[str] = mapped_column(String(ID_LENGTH), primary_key=True, default=new_id)

    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )

    title: Mapped[str] = mapped_column(String(255))
    # 沙箱内相对路径（相对 /workspace），例如 .code-agent/plan-xxx.md
    path: Mapped[str] = mapped_column(String(512))
    content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default=PlanStatus.pending)

    # 修改意见重新生成时指向上一份计划，便于前端串联版本
    parent_id: Mapped[str | None] = mapped_column(String(ID_LENGTH), default=None)

    # 创建这份计划的 write_plan 工具调用 id：persist_round 用它把计划挂到消息 parts
    tool_call_id: Mapped[str | None] = mapped_column(String(128), default=None)

    __table_args__ = (
        Index("ix_plans_session_id_created_at", "session_id", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<Plan id={self.id} session_id={self.session_id} status={self.status}>"
