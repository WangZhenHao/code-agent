"""planAgent 提问后挂起等待用户回答的进程内注册表。

ask_user 工具登记一个问题、await 它的 Future；`POST /agents/{id}/answer`
在另一个请求里 resolve 这个 Future，工具拿到答案继续跑。与 abort_agent
一样是**进程内**的：多副本部署时答案可能落到别的副本，届时会 404——
和现有 abort 的限制一致，不在这一层解决。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field


@dataclass
class PendingQuestion:
    question_id: str
    session_id: str
    question: str
    options: list[str]
    allow_free_text: bool
    future: asyncio.Future[str] = field(repr=False)


# question_id -> PendingQuestion
_pending: dict[str, PendingQuestion] = {}


def register_question(
    session_id: str,
    question: str,
    options: list[str],
    allow_free_text: bool,
) -> PendingQuestion:
    question_id = uuid.uuid4().hex[:12]
    loop = asyncio.get_running_loop()
    pending = PendingQuestion(
        question_id=question_id,
        session_id=session_id,
        question=question,
        options=options,
        allow_free_text=allow_free_text,
        future=loop.create_future(),
    )
    _pending[question_id] = pending
    return pending


def resolve_question(question_id: str, answer: str) -> PendingQuestion | None:
    """回答一个问题。找不到（已答/已中止/不属于本会话由调用方校验）返回 None。"""
    pending = _pending.pop(question_id, None)
    if pending is None or pending.future.done():
        return None
    pending.future.set_result(answer)
    return pending


def get_question(question_id: str) -> PendingQuestion | None:
    return _pending.get(question_id)


def discard_question(question_id: str) -> None:
    _pending.pop(question_id, None)
