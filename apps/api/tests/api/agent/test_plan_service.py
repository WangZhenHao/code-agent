"""plan 相关接口业务层（answer / plans / status）的离线测试。"""

from __future__ import annotations

import unittest
from unittest import mock

from fastapi import HTTPException

from app.api.agent import service
from app.api.agent.schemas import AnswerRequest


class _FakeSession:
    def __init__(self, *results):
        self._results = list(results)

    async def scalar(self, _stmt):
        return self._results.pop(0) if self._results else None


class AgentAnswerTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_no_pending_question_returns_404(self):
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=None),
            self.assertRaises(HTTPException) as ctx,
        ):
            await service.agent_answer(
                session_id="s1",
                user_id=1,
                req=AnswerRequest(question_id="missing", answer="x"),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_answer_resumes_interrupted_graph(self):
        pending = {
            "question_id": "call_1",
            "question": "q",
            "options": ["a", "b"],
            "allow_free_text": True,
        }
        thread = mock.Mock()
        thread.resume_run = mock.AsyncMock(return_value="run-1")
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=pending),
            mock.patch.object(service, "get_session", return_value=thread),
        ):
            result = await service.agent_answer(
                session_id="s1",
                user_id=1,
                req=AnswerRequest(question_id="call_1", answer="a"),
                session=session,
            )
        thread.resume_run.assert_awaited_once_with("a")
        self.assertEqual(result, {"answered": True, "run_id": "run-1"})

    async def test_stale_question_id_is_409(self):
        pending = {"question_id": "call_1", "question": "q", "options": []}
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=pending),
            self.assertRaises(HTTPException) as ctx,
        ):
            await service.agent_answer(
                session_id="s1",
                user_id=1,
                req=AnswerRequest(question_id="other", answer="a"),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 409)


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
