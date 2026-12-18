"""消息持久化模块：负责将对话消息落库。

从 api/agent/service.py 搬过来的：那里本来是这个函数唯一的家，但 finish 节点要用它，
而 finish 是被 node/__init__ 导入的、node 又被 helper/agent_stream 导入、后者又被
api/agent/service 导入——于是 service → helper → node → finish → service 成环，
import 直接失败（和 state.py、message_buffer.py 同一个成因）。

搬到 agents/ 下做成叶子模块：它只依赖 db 层，不依赖任何 agents/api 内部的模块，
谁都能 import 它。**别把它再搬回 service.py**，否则那个环立刻复现。

命名为 message_persistence.py 表明其职责：专注于消息的数据持久化操作。
"""

import logging
import time
from typing import Any, cast

from langchain_core.messages import AIMessage, message_to_dict
from sqlalchemy import select

from app.db.models.plan import Plan
from app.db.models.session import Messages, MessageStatus, Role
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)


# 工具参数里体积大、且 `tool_calls` 表已完整保存的字段：write_file 的正文、
# edit_file 的新旧文本。落库副本只留「哪个工具、动了哪个文件」，正文去表里查。
_BULKY_ARG_KEYS = ("content", "old_string", "new_string")


def _strip_call_args(args: dict) -> dict:
    """去掉工具参数里的大字段，保留 `file_path` / `command` 这类展示用键。"""
    return {k: v for k, v in args.items() if k not in _BULKY_ARG_KEYS}


def _part_for_storage(msg) -> dict:
    """`message_to_dict()` 之后，把工具调用的正文从落库副本里去掉。

    工具的**输出**已落 `tool_calls` 表（ToolRecorder），前端按 `tool_call_id` 查询；
    `write_file` / `edit_file` 的**输入**（文件正文）同样在表的 `input` 里。`messages.parts`
    里再存一份，历史接口就会把几十 KB 的源码重新吐一遍。

    - tool 消息保留 `type / id / tool_call_id` 就够 `mapStoredMessageToChatMessage`
      （前端）重建一条空的 ToolMessage、拿到配对用的 id。
    - ai 消息的 tool_call 参数有两个副本（`content[]` 的 tool_call 块 + `tool_calls[]`），
      必须一起剥，否则前端仍能从另一处拿到全文。
    """
    part = message_to_dict(msg)
    if not isinstance(part.get("data"), dict):
        return part

    if part.get("type") == "tool":
        return {
            **part,
            "data": {
                "type": "tool",
                "id": part["data"].get("id"),
                "tool_call_id": part["data"].get("tool_call_id"),
            },
        }

    if part.get("type") != "ai":
        return part

    data = part["data"]
    tool_calls = data.get("tool_calls")
    if isinstance(tool_calls, list):
        data["tool_calls"] = [
            {**call, "args": _strip_call_args(call["args"])}
            if isinstance(call, dict) and isinstance(call.get("args"), dict)
            else call
            for call in tool_calls
        ]

    content = data.get("content")
    if isinstance(content, list):
        data["content"] = [
            {**block, "args": _strip_call_args(block["args"])}
            if isinstance(block, dict)
            and block.get("type") == "tool_call"
            and isinstance(block.get("args"), dict)
            else block
            for block in content
        ]
    return part


def _sum_usage(messages) -> dict[str, int] | None:
    """汇总本轮所有模型调用的 token 用量，字段定义见 `TokenUsage`（api/chat/schemas.py）。

    口径是「每次模型调用的 input + output 之和」：每轮都会把上下文重新发一遍，
    所以各次调用相加才是实际消耗（也是计费口径）。`cache_read` 是 input 的子集，
    单独记一份但不重复计入 total。没有可统计的 usage 时返回 None，与
    `messages.token` 的可空列一致——写 `{}` 会让读方多一种「空但非空」的分支要处理。
    """
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    llm_calls = 0
    for message in messages:
        if not isinstance(message, AIMessage) or not message.usage_metadata:
            continue
        usage = cast("dict[str, Any]", message.usage_metadata)
        llm_calls += 1
        input_tokens += int(usage.get("input_tokens") or 0)
        output_tokens += int(usage.get("output_tokens") or 0)
        details = cast("dict[str, Any]", usage.get("input_token_details") or {})
        cache_read_tokens += int(details.get("cache_read") or 0)

    if not llm_calls:
        return None
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "llm_calls": llm_calls,
    }


def _round_parts(
    round_messages, duration: int
) -> tuple[list[dict], dict[str, int] | None]:
    """把本轮消息转成 parts，并把 usage 附在末尾（有的话）。返回 (parts, token)。

    usage 同时作为 parts 的最后一项落库，且把本轮 duration 一并塞进去：前端只认
    parts 里的这一项来展示用量与耗时，不读顶层 `messages.token` / `duration`
    （顶层 token 列仍写入，兼容其它读方）。无用量时不加，避免多渲染一个空 part。
    """
    token = _sum_usage(round_messages)
    parts = [_part_for_storage(msg) for msg in round_messages]
    if token:
        parts.append({"type": "usage", "data": {**token, "duration": duration}})
    return parts, token


async def _plan_parts(session, round_messages) -> list[dict]:
    """把本轮 write_plan 产出的计划作为 `{type:"plan"}` part 追加，供历史还原卡片。

    通过 tool_call_id 关联：write_plan 工具落 plans 行时带了 LangChain 的
    tool_call_id，这里从本轮 AI 消息的 tool_calls 里找同名调用。
    """
    tool_call_ids: list[str] = []
    for message in round_messages:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls or []:
            if call.get("name") == "write_plan" and call.get("id"):
                tool_call_ids.append(str(call["id"]))
    if not tool_call_ids:
        return []

    plans = (
        await session.scalars(
            select(Plan)
            .where(Plan.tool_call_id.in_(tool_call_ids))
            .order_by(Plan.created_at)
        )
    ).all()
    return [
        {
            "type": "plan",
            "data": {
                "id": plan.id,
                "title": plan.title,
                "path": plan.path,
                "content": plan.content,
                "status": plan.status,
                "parent_id": plan.parent_id,
            },
        }
        for plan in plans
    ]


async def persist_round(
    state, status: MessageStatus = MessageStatus.complete
) -> dict[str, Any]:
    """把本轮对话落进 messages 表，返回给前端的 usage 事件 payload。

    返回形状固定为 ``{"id": str | None, "duration": int | None, "usage": dict | None}``：
    正常轮 id 是落库主键、duration 是本轮耗时；空轮（如 plan 分支没有
    currentRoundMessages）不写库行，三个字段都是 None。

    status 由 finish 节点给：正常跑完是 complete，被 abort 中止的是 interrupted。

    这是 assistant 轮次的**唯一落库路径**，而且它是 recent 才真正跑起来的——finish
    以前是同步节点、调用本函数却没 await，coroutine 建完就丢，所以 messages 表里
    长期只有 user 那一行。改动见 node/finish.py。

    落库 role 是 Role.assistant（见下方构造处），与续跑守卫配套：续跑分支
    （api/agent/service.py 的 _continue_state）要求**最后一条是 user** 才允许续跑，
    所以正常跑完的会话（最后一条 assistant）续跑会 409，只有被中断的轮次能续——
    这正是想要的语义。改这里的 role 会直接影响那个守卫。
    """
    # session_id 在 try **之前**取。原来它在 try 里绑定，于是除了 SessionLocal()
    # 本身失败之外的任何异常（比如 currentRoundMessages 缺 key），except 里引用
    # session_id 都会再抛一个 UnboundLocalError，把真正的错误盖掉。
    session_id = state["session"]["id"]

    # 用 .get 而不是 []：currentRoundMessages 只有 codeAgent 会写。planAgent 分支
    # （sync 占位节点）永远没有这个 key，取不着就是 KeyError，而异常从节点抛出会让
    # 整轮 run 失败——收尾节点自己把跑完的一轮搞挂，是最不该发生的失败方式。
    round_messages = state.get("currentRoundMessages") or []

    # 一条都没有就不写。空数组在 JSONB 里是合法值但没有意义，前端还要为一个空气泡
    # 多渲染一条；而且中止在第一次模型调用之前正是这种情况。仍然返回 payload 形状，
    # 让 finish 无条件转发（usage 为 null 会覆盖前端上一轮的残留值）。
    if not round_messages:
        return {"id": None, "duration": None, "usage": None}

    try:
        async with SessionLocal() as session:
            # 毫秒，与 Messages.duration 的单位一致。started_at 是 classify 必写的，
            # 缺失即 bug，直接 KeyError 暴露。
            duration = int(time.time() * 1000) - state["started_at"]
            # round_messages 只含本轮新增消息（排除历史、本轮用户输入和合成摘要），
            # 对其中 AI 消息的 usage 求和即本轮真实消耗；usage + duration 附进 parts 末尾。
            parsts, token = _round_parts(round_messages, duration)
            parsts.extend(await _plan_parts(session, round_messages))
            message = Messages(
                session_id=session_id,
                role=Role.assistant,
                status=status,
                model=state["model"],
                parts=parsts,
                mode=state["mode"],
                duration=duration,
                token=token,
            )
            session.add(message)
            await session.commit()
            # commit 后主键才有值（default=new_id 在 flush 时执行）。
            return {"id": message.id, "duration": duration, "usage": token}
    except Exception as exc:
        logger.exception("persist_round 失败 session_id=%s", session_id)
        raise exc
