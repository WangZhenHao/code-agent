"""Thread / Agent 接口。

Agent Streaming Protocol 的两个核心接口：

- `POST /threads/{session_id}/commands` — 发一条命令（新消息或续跑），立即返回
  `run_id`，图在后台跑；
- `POST /threads/{session_id}/stream`  — 订阅事件流（SSE），可带 `since` 回放。

外加 `POST /threads/{session_id}/abort`（取消正在跑的 run），以及保留在
`/agents/abort/{session_id}` 的旧路径。
"""

from fastapi import APIRouter, Body, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.agent.schemas import (
    AbortResponse,
    AnswerRequest,
    CommandResponse,
    PlanResponse,
    PlanStatusRequest,
    QuestionResponse,
    SubscribeParams,
    ThreadStateResponse,
    ToolCallResponse,
)
from app.api.agent.service import (
    agent_abort,
    agent_answer,
    agent_command,
    agent_plan_status,
    agent_plans,
    agent_question,
    agent_stream_events,
    agent_thread_state,
    agent_tool_call,
)
from app.api.chat.schemas import ChatCreateRequest
from app.db.models.user import User
from app.db.session import get_session
from app.security import get_current_user

router = APIRouter(prefix="/agents", tags=["agent"])

# SSE 必须关掉中间层缓冲，否则事件会攒在 nginx/网关里一次性吐出，流式就白做了。
# X-Accel-Buffering 是给 nginx 的显式开关。
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


# ── Agent Streaming Protocol ──────────────────────────────────────────────


@router.post("/{session_id}/commands", response_model=CommandResponse)
async def thread_command(
    session_id: str,
    req: ChatCreateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """发起一轮对话或续跑上一轮，立即返回 run_id。

    入参与旧的 /agents/talking 相同（`ChatCreateRequest`）：
    `parts` 非空 ⇒ 落一条 user 消息再跑；`parts` 为空 ⇒ 续跑最后一条 user 消息。

    **普通 JSON 响应，不是 SSE。** 事件不从这里出去，由 /stream 单独订阅——
    这样客户端断线重连不会丢事件，也能多个订阅者同时看。

    路径参数名必须跟 `{session_id}` 逐字一致。写 `id: str` 的话 FastAPI 找不到
    同名路径参数，会把它当成**查询参数** `?id=`——接口不报错，但 session_id
    永远拿不到值，请求会 404（少参数则是 422）。
    """
    return await agent_command(
        session_id=session_id, user_id=user.id, req=req, session=session
    )


@router.post("/{session_id}/stream")
async def thread_stream(
    session_id: str,
    user: User = Depends(get_current_user),
    params: SubscribeParams = Body(default_factory=SubscribeParams),
):
    """订阅该线程的事件流（SSE，Agent Streaming Protocol 线格式）。

    body 可省；`{"since": <seq>}` 从上次的游标之后回放。

    **不注入 get_session**：带 yield 的依赖会在响应头发出前退出，而 generator
    要到那时才开跑，拿到的 session 已关闭。service 层自己开（同上一个接口的
    说明）。
    """
    return StreamingResponse(
        agent_stream_events(session_id=session_id, user_id=user.id, params=params),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/{session_id}/state", response_model=ThreadStateResponse)
async def thread_state(
    session_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """hydrate 用的线程状态：线程是否存在 + 本轮是否仍在跑。

    前端 SDK（`@langchain/react`）挂载时经 `transport.getState` 调它，据 `next`
    决定要不要立即开 SSE：idle 时推迟到首次 submit，避免对已结束的轮次白开流、
    白重放缓冲。**普通 JSON 响应，不是 SSE。**
    """
    return await agent_thread_state(
        session_id=session_id, user_id=user.id, session=session
    )


@router.get("/{session_id}/tools/{tool_call_id}", response_model=ToolCallResponse)
async def thread_tool_call(
    session_id: str,
    tool_call_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """按 id 取一次工具调用的参数与结果。

    SSE 的 `tool-finished` 只推 `tool_call_id` 和状态，工具输出（可能长达
    30k 字符）不再进流；前端展开工具卡片时按 id 调这里。状态为 running 时
    `output` 为空，前端据此轮询。
    """
    return await agent_tool_call(
        session_id=session_id,
        tool_call_id=tool_call_id,
        user_id=user.id,
        session=session,
    )


@router.post("/{session_id}/abort", response_model=AbortResponse)
async def thread_abort(
    session_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """中止该会话正在跑的轮次。

    **普通 JSON 响应，不是 SSE。** 前端拿到结果就该马上刷新按钮状态，不需要
    维持长连接。可以在注入的 session 上用：本函数不是 generator，依赖的生命
    周期正常。
    """
    return await agent_abort(session_id=session_id, user_id=user.id, session=session)


@router.get("/{session_id}/question", response_model=QuestionResponse)
async def thread_question(
    session_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """取当前挂起的提问（刷新页面后恢复提问卡片）。"""
    return await agent_question(session_id=session_id, user_id=user.id, session=session)


@router.post("/{session_id}/answer")
async def thread_answer(
    session_id: str,
    req: AnswerRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """回答 planAgent 通过 ask_user 提出的问题，恢复挂起的那一轮 run。"""
    return await agent_answer(
        session_id=session_id, user_id=user.id, req=req, session=session
    )


@router.get("/{session_id}/plans", response_model=list[PlanResponse])
async def thread_plans(
    session_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """列出该会话的所有计划（plan 卡片用它同步最新状态）。"""
    return await agent_plans(session_id=session_id, user_id=user.id, session=session)


@router.post("/{session_id}/plans/{plan_id}/status", response_model=PlanResponse)
async def thread_plan_status(
    session_id: str,
    plan_id: str,
    req: PlanStatusRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """用户对计划做决策：executed（执行）或 discarded（丢弃）。"""
    return await agent_plan_status(
        session_id=session_id,
        plan_id=plan_id,
        user_id=user.id,
        status=req.status,
        session=session,
    )


# ── 旧路径 ───────────────────────────────────────────────────────────────


@router.post("/abort/{session_id}", response_model=AbortResponse)
async def abort(
    session_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """中止该会话正在跑的轮次（旧路径，保留给已发布的调用方）。

    新代码用 `POST /threads/{session_id}/abort`，行为完全相同。
    """
    return await agent_abort(session_id=session_id, user_id=user.id, session=session)
