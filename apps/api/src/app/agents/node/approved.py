"""approved 节点：计划生成后的审批断点。

planAgent 产出计划、finish 落库之后，图走到这里用 `interrupt()` 挂起，等待用户
对计划做决策；`POST /agents/{id}/plans/{plan_id}/decision` 以 `Command(resume=decision)`
恢复后，本节点更新计划状态并决定下一步：

- execute → 切到 agent 模式、输入「执行计划 <path>」→ codeAgent
- revise  → 切到 plan 模式、输入修改意见 → planAgent（生成新计划后再回到 approved）
- discard → 清除 pending_plan → END

路由在 graphs.route_after_approved 里按 plan_decision.action 做。
"""

from __future__ import annotations

import logging

from langgraph.types import interrupt
from sqlalchemy import update

from app.agents.node.state import State
from app.db.models.plan import Plan, PlanStatus
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

_ACTIONS = {"execute", "revise", "discard"}


async def approved(state: State) -> dict:
    """等待用户对 pending_plan 的决策并返回对应状态更新。"""
    pending = state.get("pending_plan")
    if not pending:
        return {"pending_plan": None, "plan_decision": None}

    decision = interrupt({"kind": "plan_approval", "plan": pending})
    if not isinstance(decision, dict):
        decision = {"action": "discard"}
    action = decision.get("action")
    if action not in _ACTIONS:
        action = "discard"
    plan_id = pending.get("id")
    path = pending.get("path") or ""
    feedback = str(decision.get("feedback") or "").strip()

    status = {
        "execute": PlanStatus.executed,
        "discard": PlanStatus.discarded,
        "revise": None,
    }[action]
    if status is not None and plan_id:
        try:
            async with SessionLocal() as session:
                await session.execute(
                    update(Plan).where(Plan.id == plan_id).values(status=status)
                )
                await session.commit()
        except Exception:
            logger.exception("更新计划状态失败 plan_id=%s", plan_id)

    record = {"action": action, "feedback": feedback, "plan_id": plan_id}
    if action == "execute":
        return {
            "mode": "agent",
            "input": [{"type": "text", "text": f"执行计划 {path}"}],
            "plan_decision": record,
            "pending_plan": None,
        }
    if action == "revise":
        return {
            "mode": "plan",
            "input": [
                {
                    "type": "text",
                    "text": f"针对计划 {path} 的修改意见：{feedback}",
                }
            ],
            "plan_decision": record,
            "pending_plan": None,
        }
    return {"plan_decision": record, "pending_plan": None}
