"""plan 模式专用工具：ask_user（向用户提问并挂起）与 write_plan（落盘计划文件）。

这两个工具只在 planAgent 里注册，不进 create_tools：它们都绑定 session_id，
且 write_plan 是 plan 模式下**唯一**允许的写文件入口（只写 .code-agent/plan-*.md），
不能混进通用工具集被 agent 模式误用。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Annotated, Any

from langchain_core.tools import BaseTool, InjectedToolCallId, tool
from langgraph.types import interrupt

from app.agents.tools._common import SandboxLike
from app.agents.tools.write_file import write_file
from app.db.ids import new_id
from app.db.models.plan import Plan, PlanStatus
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

ASK_USER_DESCRIPTION = """向用户一次性提出需要决策的全部问题，请用户选择后再继续。

调用后本轮会通过 LangGraph interrupt 挂起（状态存进 checkpointer），前端弹出问题卡片；
用户通过 `/agents/{id}/answer` 统一提交答案后以 Command(resume=...) 恢复，答案作为本工具返回值交还给你。
**把所有需要用户决定的问题放进一次调用**，不要分多次调用。

参数：
- questions: 问题列表，每项包含：
  - id: 问题标识（如 "q1"），用于对应答案；
  - question: 要问用户的问题，一句话说清背景和需要决定什么；
  - options: 2-4 个互斥选项，每个选项是一句可直接作为决定的完整描述；
  - allow_free_text: 是否允许用户输入自定义答案（默认 true）。
只有确实存在歧义、且不同选择会导致不同方案时才调用；能从代码库推断的不要问。"""

WRITE_PLAN_DESCRIPTION = """把最终实施计划保存成计划文件，交给用户审核后决定是否执行。

参数：
- title: 计划标题（简短概括要做什么）。
- content: 完整的 markdown 计划正文，包含改动点（文件相对路径、要做什么）、
  执行顺序、验证方式与关键取舍。不得包含服务器或本机的绝对路径。

每个计划会保存为工作区 `.code-agent/plan-<id>.md`，由后端写入——
plan 模式没有其他写文件手段。用户意图只是提问、不需要改代码时不要调用本工具。"""


def _emit_custom(session_id: str, name: str, payload: dict[str, Any]) -> None:
    """推一条 custom:<name> SSE 事件（与 finish 的 custom:usage 同形）。"""
    from app.agents.threading.thread_session import get_session

    try:
        get_session(session_id)._emit(
            {
                "type": "event",
                "method": "custom",
                "params": {
                    "namespace": [],
                    "data": {"name": name, "payload": payload},
                },
            }
        )
    except Exception:
        logger.exception("custom:%s 事件推送失败 session_id=%s", name, session_id)


def build_ask_user_tool(session_id: str) -> BaseTool:
    """构造绑定到该会话的 ask_user 工具。

    挂起用 LangGraph 原生 `interrupt()`：图会停在这个工具调用处，checkpoint 里
    保留完整状态；`POST /agents/{id}/answer` 用 `Command(resume=...)` 恢复后
    本工具重新执行，`interrupt()` 直接返回用户提交的答案（模型不会被重新调用）。

    一次调用可携带多个问题，前端统一提交。恢复时工具函数会从头再执行一遍，
    所以 question_id 必须**确定**（取 tool_call_id），前端按 id 去重；事件重复
    推送无害。每个问题，都有推荐的option 放在第一位，并且用括号提示是系统推荐的选项
    """

    @tool("ask_user", description=ASK_USER_DESCRIPTION)
    async def _ask_user(
        tool_call_id: Annotated[str, InjectedToolCallId],
        questions: list[dict[str, Any]],
    ) -> str:
        question_id = tool_call_id or uuid.uuid4().hex[:12]
        normalized: list[dict[str, Any]] = []
        for index, item in enumerate(questions):
            normalized.append(
                {
                    "id": str(item.get("id") or f"q{index + 1}"),
                    "question": str(item.get("question") or ""),
                    "options": [str(o) for o in (item.get("options") or [])],
                    "allow_free_text": bool(item.get("allow_free_text", True)),
                }
            )
        payload = {
            "kind": "ask_user",
            "question_id": question_id,
            "questions": normalized,
        }
        _emit_custom(session_id, "ask_user", payload)
        answer = interrupt(payload)
        answers: dict[str, Any] = {}
        if isinstance(answer, dict):
            answers = answer.get("answers") or {}
        lines = [
            f"{q['question']}\n用户的选择：{answers.get(q['id'], '（未回答）')}"
            for q in normalized
        ]
        return "用户对以下问题的回答：\n" + "\n".join(lines)

    return _ask_user


def build_write_plan_tool(sandbox: SandboxLike, session_id: str) -> BaseTool:
    """构造绑定到该沙箱与会话的 write_plan 工具。"""

    @tool("write_plan", description=WRITE_PLAN_DESCRIPTION)
    async def _write_plan(
        title: str,
        content: str,
        tool_call_id: Annotated[str, InjectedToolCallId],
    ) -> str:
        title = (title or "").strip() or "实施计划"
        if not (content or "").strip():
            return "错误：计划内容不能为空"

        plan_id = new_id()
        rel_path = f".code-agent/plan-{plan_id}.md"
        # sandbox 客户端是同步 requests，丢线程池避免阻塞事件循环。
        result = await asyncio.to_thread(write_file, sandbox, rel_path, content)
        if result.startswith("错误"):
            return result

        try:
            async with SessionLocal() as session:
                session.add(
                    Plan(
                        id=plan_id,
                        session_id=session_id,
                        title=title[:255],
                        path=rel_path,
                        content=content,
                        status=PlanStatus.pending,
                        tool_call_id=tool_call_id,
                    )
                )
                await session.commit()
        except Exception:
            logger.exception("写入 plans 表失败 session_id=%s", session_id)
            return "错误：计划文件已写入，但记录保存失败，请重试"

        _emit_custom(
            session_id,
            "plan",
            {
                "id": plan_id,
                "title": title,
                "path": rel_path,
                "content": content,
                "status": PlanStatus.pending,
            },
        )
        return (
            f"计划已保存为 {rel_path}（plan_id={plan_id}）。"
            "请用一两句话告知用户计划已生成，等待用户决定执行、丢弃或提出修改意见。"
        )

    return _write_plan
