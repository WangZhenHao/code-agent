"""Thread 命令 / 事件流 / 中止：Agent Streaming Protocol 的业务层。

三条路径对应三个 HTTP 接口（见 app/api/agent/router.py）：

- `agent_command`        POST /threads/{session_id}/commands
- `agent_stream_events`  POST /threads/{session_id}/stream
- `agent_abort`          POST /threads/{session_id}/abort（及旧的 /agents/abort/{id}）

和旧实现的区别：发起对话和接收事件拆成了两个请求。commands 只落库、起沙箱、
登记后台 run 就返回 JSON；事件由 run 写进 Redis，任何 stream 连接都能回放。
"""

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.node.state import State
from app.agents.threading.thread_session import get_session
from app.api.agent.schemas import (
    AnswerRequest,
    PendingInputResponse,
    PlanDecisionRequest,
    PlanResponse,
    QuestionResponse,
    SubscribeParams,
    ToolCallResponse,
)
from app.api.chat.schemas import ChatCreateRequest
from app.api.sandbox.service import start_sandbox

# ORM 模型起别名 SessionModel：app.agents.node.state 里有个**同名**的 Session
# （图状态的数据类，只有 id/user_id 两个注解，不是 ORM 模型）。两边一起 import
# 时后者会盖掉前者，select(Session.id) 就在一个普通类上取属性，报
# AttributeError。别名让两个名字互不干扰。
from app.db.models.plan import Plan
from app.db.models.session import Messages, MessageStatus, Role
from app.db.models.session import Session as SessionModel
from app.db.models.tool_call import ToolCall
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)


async def _require_owned_session(
    session: AsyncSession, session_id: str, user_id: int
) -> None:
    """归属校验。拿别人的 id 来探测时响应 404，不泄露「存在但不归你」。"""
    exists = await session.scalar(
        select(SessionModel.id)
        .where(SessionModel.id == session_id)
        .where(SessionModel.user_id == user_id)
    )
    if exists is None:
        raise HTTPException(status_code=404, detail="会话不存在")


async def _new_message_state(
    session: AsyncSession,
    session_id: str,
    user_id: int,
    req: ChatCreateRequest,
) -> State:
    """落一条 user 消息，并以请求体作为本轮输入。"""
    session.add(
        Messages(
            session_id=session_id,
            role=Role.user,
            status=MessageStatus.complete,
            model=req.model,
            parts=req.parts,
            mode=req.mode,
        )
    )
    await session.commit()

    # 先取成普通值：session 关闭后 ORM 属性就不再保证可读（expire_on_commit
    # 是 False，已加载的属性本来也在，这里只是把生命周期写明白）。
    return {
        "mode": req.mode,
        "session": {"id": session_id, "user_id": user_id},
        "input": req.parts,
        "model": req.model,
    }


async def start_agent_run(state: State) -> str:
    """起沙箱、拉起预览服务、后台跑图，返回 run_id。

    独立成函数是因为有两个入口都走到这里：

    - `agent_command`（`POST /agents/{id}/commands`）——已有会话里继续发消息；
    - `create_chat`（`POST /chat/create`）——新建会话时顺手把第一轮跑起来，
      这样前端不必再补一次 commands。

    state 的组装留给调用方：那边各自知道 mode/parts/model 从哪来，这里只需要
    「会话 id」这一个字段。
    """
    session_id = state["session"]["id"]

    # start_sandbox 幂等（已有则复用）——别再调 create_sandbox_for_id，那个
    # 不去重，每调一次建一个。沙箱起不来就不登记 run（异常直接冒泡）。
    # 预览不在这里拉起：由前端 WS 请求 web.sandbox_preview_start 触发。
    await start_sandbox(session_id)

    return await get_session(session_id).start_run(state)


async def agent_command(
    session_id: str,
    user_id: int,
    req: ChatCreateRequest,
    session: AsyncSession,
) -> dict[str, Any]:
    """在已有会话里发一轮对话：校验 → 落库 → 起沙箱 → 后台起 run → 返回 run_id。

    `parts` 必填。空 parts 没有可跑的内容——「续跑上一轮」不再是一个动作，
    而是等同重新发一条消息。
    """
    await _require_owned_session(session, session_id, user_id)

    if not req.parts:
        raise HTTPException(status_code=422, detail="parts 不能为空")

    # 上一轮停在 approved 等待计划决策时，用户直接发了新消息：把挂起的计划
    # 当作丢弃处理并恢复掉 interrupt，避免 checkpoint 里残留挂起状态干扰新 run。
    await _discard_pending_approval(session, session_id)

    state = await _new_message_state(session, session_id, user_id, req)
    run_id = await start_agent_run(state)
    return {"type": "success", "id": None, "result": {"run_id": run_id}}


async def agent_stream_events(
    session_id: str,
    user_id: int,
    params: SubscribeParams,
) -> AsyncIterator[str]:
    """订阅该线程的 SSE 事件流。

    这个接口**不接收 session 参数**，自己开一个。原因：`session: AsyncSession
    = Depends(get_session)` 是带 yield 的依赖，FastAPI 在响应头发出前就会退出
    它的 `async with` 把连接还池；而 generator 要到响应体开始 iteration 才执行
    ——那时 session 早就关了。这不是写法问题，是依赖生命周期的顺序。

    归属校验失败只能走 SSE error 帧：响应头在第一次 yield 时已经发出去了，
    之后没有状态码可改。
    """
    try:
        async with SessionLocal() as session:
            try:
                await _require_owned_session(session, session_id, user_id)
            except HTTPException as exc:
                yield _error_frame(exc.status_code, str(exc.detail))
                return

        async for frame in get_session(session_id).stream(params.model_dump()):
            yield frame

    except Exception as exc:
        logger.exception("agent_stream_events 失败 session_id=%s", session_id)
        yield _error_frame(500, str(exc))


def _error_frame(code: int, detail: str) -> str:
    """把错误也包成 SSE 帧。

    形状对齐命令接口的 ErrorResponse（`{"type":"error","error","message"}`），
    另带一个 HTTP 语义的 `code` 方便前端分流。
    """
    payload = {
        "type": "error",
        "code": code,
        "error": "not_found" if code == 404 else "internal_error",
        "message": detail,
    }
    return f"event: message\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def agent_thread_state(
    session_id: str,
    user_id: int,
    session: AsyncSession,
) -> dict[str, Any]:
    """`GET /threads/{session_id}/state`：回答 SDK 的两个问题——线程存不存在、有没有 run 在跑。

    **不返回 `values.messages`**：checkpoint 里的消息是 agent 的工作上下文，可能
    已被摘要压缩过。用户可见的完整历史由 `GET /chat/message/{id}` 提供，两者混用
    会把压缩摘要漏进对话列表（详见 schemas.ThreadStateResponse 的说明）。

    `next` 是 SDK 判断活跃的依据，idle 时必须显式给空数组：字段缺失会落到
    「next 不是数组 ⇒ 视为活跃」的分支，前端就会对一个已结束的线程白开流、
    白重放整轮缓冲。
    """
    created_at = await session.scalar(
        select(SessionModel.created_at)
        .where(SessionModel.id == session_id)
        .where(SessionModel.user_id == user_id)
    )
    if created_at is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    return {
        "values": {},
        # 节点名只要求非空（SDK 只判 length），给图的入口节点即语义正确。
        "next": ["classify"] if get_session(session_id).is_running() else [],
        "tasks": [],
        "created_at": created_at.isoformat(),
    }


async def agent_tool_call(
    session_id: str,
    tool_call_id: str,
    user_id: int,
    session: AsyncSession,
) -> ToolCallResponse:
    """按 `tool_call_id` 取一次工具调用的参数与结果。

    SSE 的 `tool-finished` 只带 id 和状态，输出走这个接口按需拉取。

    查询按 `(tool_call_id, session_id)` 两个条件：id 虽是主键，但带会话条件才能
    同时完成归属校验——拿别人会话的 call id 来查，结果与不存在一致（404）。
    """
    await _require_owned_session(session, session_id, user_id)

    tool_call = await session.scalar(
        select(ToolCall)
        .where(ToolCall.tool_call_id == tool_call_id)
        .where(ToolCall.session_id == session_id)
    )
    if tool_call is None:
        raise HTTPException(status_code=404, detail="工具调用不存在")

    return ToolCallResponse(
        tool_call_id=tool_call.tool_call_id,
        tool_name=tool_call.tool_name,
        status=tool_call.status,
        input=tool_call.input,
        output=tool_call.output,
    )


async def agent_abort(
    session_id: str,
    user_id: int,
    session: AsyncSession,
) -> dict:
    """中止某个会话正在跑的 agent 轮次。

    返回 {"aborted": bool}：
      - true  = 有 run 在跑（本副本接住信号则模型和工具会停下来；别的副本
                收到 Redis 广播同样会停）。
      - false = 没有在跑的 run（已经跑完了）。

    没有 run 返回 false 而不是报错：前端重复点「停止」、或点在 run 刚结束
    之后，都不是错误，不该弹窗。
    """
    await _require_owned_session(session, session_id, user_id)
    return {"aborted": await get_session(session_id).cancel()}


async def _pending_interrupt(session_id: str) -> dict | None:
    """从 checkpoint 里读当前挂起的 interrupt payload（planAgent 的 ask_user）。"""
    # 延迟导入：graphs 会经 node 导入 helper 等，和 service 有潜在循环。
    from app.agents.graphs import get_graph

    graph = await get_graph()
    snapshot = await graph.aget_state({"configurable": {"thread_id": session_id}})
    for item in snapshot.interrupts:
        if isinstance(item.value, dict):
            return item.value
    return None


async def _discard_pending_approval(session: AsyncSession, session_id: str) -> None:
    """若 checkpoint 挂着计划审批，标为 discarded 并以 discard 决策恢复清掉。"""
    pending = await _pending_interrupt(session_id)
    if not pending or pending.get("kind") != "plan_approval":
        return
    plan_id = (pending.get("plan") or {}).get("id")
    if plan_id:
        plan = await session.scalar(
            select(Plan).where(Plan.id == plan_id).where(Plan.session_id == session_id)
        )
        if plan is not None and plan.status == "pending":
            plan.status = "discarded"
            await session.commit()
    await get_session(session_id).resume_run({"action": "discard", "feedback": ""})


async def agent_question(
    session_id: str,
    user_id: int,
    session: AsyncSession,
) -> QuestionResponse:
    """取当前挂起的用户输入（ask_user 问题或计划审批），刷新后恢复 UI 用。"""
    await _require_owned_session(session, session_id, user_id)
    pending = await _pending_interrupt(session_id)
    if pending is None:
        return QuestionResponse()
    return QuestionResponse(
        pending=PendingInputResponse(
            kind=str(pending.get("kind") or "ask_user"),
            question_id=pending.get("question_id"),
            questions=pending.get("questions") or [],
            plan=pending.get("plan"),
        )
    )


async def agent_answer(
    session_id: str,
    user_id: int,
    req: AnswerRequest,
    session: AsyncSession,
) -> dict:
    """提交 ask_user 的全部答案：以 Command(resume=answers) 恢复被中断的图。"""
    await _require_owned_session(session, session_id, user_id)

    pending = await _pending_interrupt(session_id)
    if pending is None or pending.get("kind") != "ask_user":
        raise HTTPException(status_code=404, detail="没有待回答的问题")
    if pending.get("question_id") != req.question_id:
        raise HTTPException(status_code=409, detail="问题已过期，请刷新后重试")

    run_id = await get_session(session_id).resume_run(
        {"question_id": req.question_id, "answers": req.answers}
    )
    return {"answered": True, "run_id": run_id}


async def agent_plan_decision(
    session_id: str,
    plan_id: str,
    user_id: int,
    req: PlanDecisionRequest,
    session: AsyncSession,
) -> dict:
    """对挂起在 approved 节点的计划做决策，以 Command(resume=decision) 恢复图。"""
    await _require_owned_session(session, session_id, user_id)
    if req.action not in ("execute", "discard", "revise"):
        raise HTTPException(
            status_code=422, detail="action 只能是 execute / discard / revise"
        )
    if req.action == "revise" and not req.feedback.strip():
        raise HTTPException(status_code=422, detail="修改意见不能为空")

    pending = await _pending_interrupt(session_id)
    if pending is None or pending.get("kind") != "plan_approval":
        raise HTTPException(status_code=404, detail="没有待决策的计划")
    plan = pending.get("plan") or {}
    if plan.get("id") != plan_id:
        raise HTTPException(status_code=409, detail="计划与当前待决策项不匹配")

    run_id = await get_session(session_id).resume_run(
        {"action": req.action, "feedback": req.feedback}
    )
    return {"decided": True, "run_id": run_id}


def _plan_response(plan: Plan) -> PlanResponse:
    return PlanResponse(
        id=plan.id,
        title=plan.title,
        path=plan.path,
        content=plan.content,
        status=plan.status,
        parent_id=plan.parent_id,
        created_at=plan.created_at.isoformat() if plan.created_at else None,
    )


async def agent_plans(
    session_id: str,
    user_id: int,
    session: AsyncSession,
) -> list[PlanResponse]:
    """列出该会话的全部计划，前端用来合并最新状态。"""
    await _require_owned_session(session, session_id, user_id)
    plans = (
        await session.scalars(
            select(Plan).where(Plan.session_id == session_id).order_by(Plan.created_at)
        )
    ).all()
    return [_plan_response(plan) for plan in plans]
