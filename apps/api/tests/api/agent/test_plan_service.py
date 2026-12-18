"""plan 相关接口业务层（answer / plans / status）的离线测试。"""

from __future__ import annotations

import unittest

from fastapi import HTTPException

from app.agents.helper.ask_user import register_question
from app.api.agent import service
from app.api.agent.schemas import AnswerRequest


class _FakeSession:
    def __init__(self, *results):
        self._results = list(results)

    async def scalar(self, _stmt):
        return self._results.pop(0) if self._results else None


class AgentAnswerTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_question_returns_404(self):
        session = _FakeSession("s1")
        with self.assertRaises(HTTPException) as ctx:
            await service.agent_answer(
                session_id="s1",
                user_id=1,
                req=AnswerRequest(question_id="missing", answer="x"),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_answer_resolves_pending_question(self):
        pending = register_question("s1", "q", ["a", "b"], True)
        session = _FakeSession("s1")
        result = await service.agent_answer(
            session_id="s1",
            user_id=1,
            req=AnswerRequest(question_id=pending.question_id, answer="a"),
            session=session,
        )
        self.assertEqual(result, {"answered": True})
        self.assertEqual(await pending.future, "a")

    async def test_question_of_other_session_is_404(self):
        pending = register_question("other", "q", ["a"], True)
        session = _FakeSession("s1")
        with self.assertRaises(HTTPException) as ctx:
            await service.agent_answer(
                session_id="s1",
                user_id=1,
                req=AnswerRequest(question_id=pending.question_id, answer="a"),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 404)
        pending.future.cancel()


class AgentPlanStatusTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_status_is_422(self):
        session = _FakeSession("s1")
        with self.assertRaises(HTTPException) as ctx:
            await service.agent_plan_status(
                session_id="s1",
                plan_id="p1",
                user_id=1,
                status="pending",
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 422)

    async def test_missing_plan_is_404(self):
        session = _FakeSession("s1", None)
        with self.assertRaises(HTTPException) as ctx:
            await service.agent_plan_status(
                session_id="s1",
                plan_id="p1",
                user_id=1,
                status="executed",
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
