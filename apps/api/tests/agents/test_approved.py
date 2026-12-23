"""approved 断点节点与相关路由的离线测试。"""

from __future__ import annotations

import unittest
from unittest import mock

from app.agents.graphs import route_after_approved, route_after_finish
from app.agents.node import approved as approved_module
from app.agents.node.approved import approved


class _FakeResult:
    def __init__(self):
        self.rows = []

    def values(self, **kw):
        self.rows.append(kw)
        return self


class _FakeSession:
    def __init__(self):
        self.executed = []
        self.commits = 0

    async def execute(self, stmt):
        self.executed.append(stmt)
        return _FakeResult()

    async def commit(self):
        self.commits += 1


class _FakeSessionLocal:
    def __init__(self, session):
        self._session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        return False


PENDING = {"id": "p1", "title": "计划", "path": ".code-agent/plan-p1.md"}


class ApprovedNodeTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_no_pending_plan_passes_through(self):
        with mock.patch.object(
            approved_module, "interrupt", side_effect=AssertionError("不该挂起")
        ):
            result = await approved({"pending_plan": None})
        self.assertIsNone(result["pending_plan"])
        self.assertIsNone(result["plan_decision"])

    async def test_first_call_interrupts_with_plan(self):
        from langgraph.errors import GraphInterrupt

        with (
            mock.patch.object(
                approved_module, "interrupt", side_effect=GraphInterrupt()
            ) as fake,
            self.assertRaises(GraphInterrupt),
        ):
            await approved({"pending_plan": PENDING})
        fake.assert_called_once_with({"kind": "plan_approval", "plan": PENDING})

    async def test_execute_routes_to_code_agent(self):
        session = _FakeSession()
        with (
            mock.patch.object(
                approved_module,
                "interrupt",
                return_value={"action": "execute"},
            ),
            mock.patch.object(
                approved_module, "SessionLocal", _FakeSessionLocal(session)
            ),
        ):
            result = await approved({"pending_plan": PENDING})

        self.assertEqual(result["mode"], "agent")
        self.assertIn(".code-agent/plan-p1.md", result["input"][0]["text"])
        self.assertIsNone(result["pending_plan"])
        self.assertEqual(result["plan_decision"]["action"], "execute")
        self.assertEqual(session.commits, 1)

    async def test_revise_routes_to_plan_agent_keeps_plan_pending(self):
        session = _FakeSession()
        with (
            mock.patch.object(
                approved_module,
                "interrupt",
                return_value={"action": "revise", "feedback": "加测试"},
            ),
            mock.patch.object(
                approved_module, "SessionLocal", _FakeSessionLocal(session)
            ),
        ):
            result = await approved({"pending_plan": PENDING})

        self.assertEqual(result["mode"], "plan")
        self.assertIn("加测试", result["input"][0]["text"])
        self.assertIsNone(result["pending_plan"])
        self.assertEqual(session.commits, 0)

    async def test_discard_clears_pending_and_updates_status(self):
        session = _FakeSession()
        with (
            mock.patch.object(
                approved_module,
                "interrupt",
                return_value={"action": "discard"},
            ),
            mock.patch.object(
                approved_module, "SessionLocal", _FakeSessionLocal(session)
            ),
        ):
            result = await approved({"pending_plan": PENDING})

        self.assertIsNone(result["pending_plan"])
        self.assertEqual(result["plan_decision"]["action"], "discard")
        self.assertNotIn("mode", result)
        self.assertEqual(session.commits, 1)

    async def test_unknown_action_falls_back_to_discard(self):
        session = _FakeSession()
        with (
            mock.patch.object(
                approved_module,
                "interrupt",
                return_value={"action": "bogus"},
            ),
            mock.patch.object(
                approved_module, "SessionLocal", _FakeSessionLocal(session)
            ),
        ):
            result = await approved({"pending_plan": PENDING})
        self.assertEqual(result["plan_decision"]["action"], "discard")


class RouteTestCase(unittest.TestCase):
    def test_finish_with_pending_plan_goes_to_approved(self):
        self.assertEqual(route_after_finish({"pending_plan": PENDING}), "approved")

    def test_finish_without_plan_ends(self):
        self.assertEqual(route_after_finish({}), "__end__")
        self.assertEqual(route_after_finish({"pending_plan": None}), "__end__")

    def test_approved_routes_by_action(self):
        self.assertEqual(
            route_after_approved({"plan_decision": {"action": "execute"}}),
            "codeAgent",
        )
        self.assertEqual(
            route_after_approved({"plan_decision": {"action": "revise"}}),
            "planAgent",
        )
        self.assertEqual(
            route_after_approved({"plan_decision": {"action": "discard"}}),
            "__end__",
        )
        self.assertEqual(route_after_approved({}), "__end__")


if __name__ == "__main__":
    unittest.main()
