"""planAgent 节点：只读探索项目 → 必要时向用户提问 → 生成 plan 文件。

结构参照 code_agent：同一个 create_agent + 中间件 + run_agent_with_abort 套路，
区别只在工具集：
- create_tools(sandbox, plan)：read_file / glob / grep / read_skill / 只读 bash；
- ask_user：挂起本轮等待用户回答（见 tools/plan.py）；
- write_plan：plan 模式下唯一的写文件入口，只写 .code-agent/plan-*.md。
"""

import asyncio
import logging
import typing

from langchain.agents import create_agent
from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware
from langchain.messages import HumanMessage, RemoveMessage
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphInterrupt
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from sqlalchemy import select, update

from app.agents.helper.abort_agent import abort_update, run_agent_with_abort
from app.agents.helper.agent_prompt import generate_system_prompt
from app.agents.helper.middleware import LanguageReminder, TrackingSummarization
from app.agents.helper.tool_recorder import ToolRecorder
from app.agents.llm import get_model
from app.agents.node.state import State
from app.agents.tools import create_tools
from app.agents.tools._common import WORKSPACE
from app.agents.tools.plan import build_ask_user_tool, build_write_plan_tool
from app.api.sandbox.client.sandbox import get_sandbox_for_id
from app.db.models.plan import Plan
from app.db.models.session import MessageMode
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)


async def plan_agent(state: State, config: RunnableConfig):
    """plan 模式的主节点：只读工具探索，按需提问，产出计划文件。"""
    session_id = state["session"]["id"]
    sandbox = await asyncio.to_thread(get_sandbox_for_id, session_id)
    tools = [
        *create_tools(sandbox, MessageMode.plan),
        build_ask_user_tool(session_id),
        build_write_plan_tool(sandbox, session_id),
    ]
    model = get_model(state["model"])
    system_prompt = generate_system_prompt(
        cwd=WORKSPACE, mode=MessageMode.plan, project_context=""
    )

    context_editing = ContextEditingMiddleware(
        edits=[
            ClearToolUsesEdit(
                trigger=32_000,
                clear_at_least=8_000,
                keep=8,
            )
        ],
    )
    summarization = TrackingSummarization(
        model=model,
        trigger=("tokens", 50_000),
        keep=("tokens", 20_000),
    )

    agent = create_agent(
        model=model,
        tools=tools,
        system_prompt=system_prompt,
        middleware=[
            context_editing,
            summarization,
            LanguageReminder(),
            ToolRecorder(session_id),
        ],
    )

    input = state["input"]
    messages = state.get("messages", [])
    inputMessage = HumanMessage(content=typing.cast(str, input))
    input_messages = messages + [inputMessage]

    try:
        result, aborted = await run_agent_with_abort(
            agent, {"messages": input_messages}, config
        )
    except GraphInterrupt:
        # ask_user 工具调 interrupt() 时抛出的控制流异常：必须原样上抛，
        # 图才会挂起并把状态存进 checkpoint（被下面的 except Exception 吞掉的话，
        # 会变成一次「中止」，用户回答后也恢复不了）。
        raise
    except Exception:
        logger.exception("planAgent 执行失败 session_id=%s", session_id)
        return abort_update(state, summarization)

    if aborted:
        return abort_update(state, summarization)

    # 恢复（interrupt 后的 Command resume）会重新执行本节点，中间件是新建的实例，
    # 它没见过挂起前的那段消息（模型带 ask_user 调用的那条 AI 消息、工具结果等）。
    #
    # 顺序**以 result["messages"] 为准**再补中间件里被压缩吃掉的消息：
    # 恢复执行时中间件的 _input_ids 会把挂起前已存在的消息当成「输入侧」过滤掉，
    # 于是它的 current_round_messages 只剩恢复之后产生的 write_plan 那几条；
    # 若先放中间件的结果再补 result，恢复后的消息就会被排到整轮最前面。
    input_ids = {m.id for m in input_messages if getattr(m, "id", None)}
    result_ids = {m.id for m in result["messages"] if getattr(m, "id", None)}
    middleware_messages = summarization.current_round_messages(result["messages"])
    result_round = []
    for message in result["messages"]:
        if message.id in input_ids:
            continue
        if (message.additional_kwargs or {}).get("lc_source") == "summarization":
            continue
        result_round.append(message)
    # 中途被压缩吃掉、result 里已经不存在的较早步骤：补在最前面（压缩只裁旧消息）。
    lost = [
        m
        for m in middleware_messages
        if m.id not in result_ids and m.id not in input_ids
    ]
    merged: dict = {m.id: m for m in lost}
    for message in result_round:
        merged.setdefault(message.id, message)
    currentRoundMessages = list(merged.values())

    pending_plan = await _pending_plan(currentRoundMessages, state)
    if summarization.triggered:
        messages_update = [RemoveMessage(id=REMOVE_ALL_MESSAGES), *result["messages"]]
    else:
        messages_update = result["messages"]

    return {
        "messages": messages_update,
        "currentRoundMessages": currentRoundMessages,
        "pending_plan": pending_plan,
    }


async def _pending_plan(round_messages, state: State) -> dict | None:
    """从本轮消息里找 write_plan 调用，查出刚生成的计划供 approved 节点审批。

    修改意见（approved 恢复后的 revise）时把新计划的 parent_id 指向旧计划。
    没有调用 write_plan（纯提问）返回 None，覆盖上一轮的值。
    """
    tool_call_ids = [
        str(call["id"])
        for message in round_messages
        if isinstance(message, AIMessage)
        for call in (message.tool_calls or [])
        if call.get("name") == "write_plan" and call.get("id")
    ]
    if not tool_call_ids:
        return None

    try:
        async with SessionLocal() as session:
            plan = await session.scalar(
                select(Plan)
                .where(Plan.tool_call_id.in_(tool_call_ids))
                .order_by(Plan.created_at.desc())
            )
            if plan is None:
                return None
            decision = state.get("plan_decision") or {}
            if decision.get("action") == "revise" and decision.get("plan_id"):
                await session.execute(
                    update(Plan)
                    .where(Plan.id == plan.id)
                    .values(parent_id=decision["plan_id"])
                )
                await session.commit()
    except Exception:
        logger.exception("查询 pending_plan 失败 session_id=%s", state["session"]["id"])
        return None

    return {"id": plan.id, "title": plan.title, "path": plan.path}
