"""plan 相关接口业务层（question / answer / decision）的离线测试。"""

from __future__ import annotations

import unittest
from unittest import mock

from fastapi import HTTPException

from app.api.agent import service
from app.api.agent.schemas import AnswerRequest, PlanDecisionRequest


class _FakeSession:
    def __init__(self, *results):
        self._results = list(results)

    async def scalar(self, _stmt):
        return self._results.pop(0) if self._results else None


ASK_PENDING = {
    "kind": "ask_user",
    "question_id": "call_q1",
    "questions": [
        {
            "id": "q1",
            "question": "用哪个框架？",
            "options": ["Next.js"],
            "allow_free_text": True,
        }
    ],
}

PLAN_PENDING = {
    "kind": "plan_approval",
    "plan": {"id": "p1", "title": "计划", "path": ".code-agent/plan-p1.md"},
}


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
                req=AnswerRequest(question_id="call_q1", answers={"q1": "a"}),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_answer_resumes_with_answers_dict(self):
        thread = mock.Mock()
        thread.resume_run = mock.AsyncMock(return_value="run-1")
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=ASK_PENDING),
            mock.patch.object(service, "get_session", return_value=thread),
        ):
            result = await service.agent_answer(
                session_id="s1",
                user_id=1,
                req=AnswerRequest(question_id="call_q1", answers={"q1": "Next.js"}),
                session=session,
            )
        thread.resume_run.assert_awaited_once_with(
            {"question_id": "call_q1", "answers": {"q1": "Next.js"}}
        )
        self.assertEqual(result, {"answered": True, "run_id": "run-1"})

    async def test_stale_question_id_is_409(self):
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=ASK_PENDING),
            self.assertRaises(HTTPException) as ctx,
        ):
            await service.agent_answer(
                session_id="s1",
                user_id=1,
                req=AnswerRequest(question_id="other", answers={"q1": "a"}),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_plan_approval_pending_is_not_answerable(self):
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=PLAN_PENDING),
            self.assertRaises(HTTPException) as ctx,
        ):
            await service.agent_answer(
                session_id="s1",
                user_id=1,
                req=AnswerRequest(question_id="call_q1", answers={"q1": "a"}),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 404)


class AgentPlanDecisionTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_action_is_422(self):
        session = _FakeSession("s1")
        with self.assertRaises(HTTPException) as ctx:
            await service.agent_plan_decision(
                session_id="s1",
                plan_id="p1",
                user_id=1,
                req=PlanDecisionRequest(action="bogus"),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 422)

    async def test_revise_requires_feedback(self):
        session = _FakeSession("s1")
        with self.assertRaises(HTTPException) as ctx:
            await service.agent_plan_decision(
                session_id="s1",
                plan_id="p1",
                user_id=1,
                req=PlanDecisionRequest(action="revise", feedback="  "),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 422)

    async def test_no_pending_approval_is_404(self):
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=None),
            self.assertRaises(HTTPException) as ctx,
        ):
            await service.agent_plan_decision(
                session_id="s1",
                plan_id="p1",
                user_id=1,
                req=PlanDecisionRequest(action="execute"),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_plan_id_mismatch_is_409(self):
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=PLAN_PENDING),
            self.assertRaises(HTTPException) as ctx,
        ):
            await service.agent_plan_decision(
                session_id="s1",
                plan_id="other",
                user_id=1,
                req=PlanDecisionRequest(action="execute"),
                session=session,
            )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_execute_resumes_with_decision(self):
        thread = mock.Mock()
        thread.resume_run = mock.AsyncMock(return_value="run-2")
        session = _FakeSession("s1")
        with (
            mock.patch.object(service, "_pending_interrupt", return_value=PLAN_PENDING),
            mock.patch.object(service, "get_session", return_value=thread),
        ):
            result = await service.agent_plan_decision(
                session_id="s1",
                plan_id="p1",
                user_id=1,
                req=PlanDecisionRequest(action="execute"),
                session=session,
            )
        thread.resume_run.assert_awaited_once_with(
            {"action": "execute", "feedback": ""}
        )
        self.assertEqual(result, {"decided": True, "run_id": "run-2"})


if __name__ == "__main__":
    unittest.main()
