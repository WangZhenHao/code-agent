"""ThreadSession 的 interrupt 恢复路径测试：不连库、不连沙箱。"""

from __future__ import annotations

import unittest
from unittest import mock

from langgraph.types import Command

from app.agents.threading.thread_session import ThreadSession


class _FakeGraph:
    def __init__(self, interrupts=()):
        self.inputs: list = []
        self.aupdate_calls: list = []
        self.interrupts = interrupts

    async def aupdate_state(self, config, values):
        self.aupdate_calls.append((config, values))

    async def aget_state(self, config):
        graph = self

        class _Snapshot:
            interrupts = graph.interrupts

        return _Snapshot()

    async def astream_events(self, graph_input, config, **kwargs):
        self.inputs.append(graph_input)

        async def _iter():
            if False:
                yield None

        return _iter()


class ResumeRunTestCase(unittest.IsolatedAsyncioTestCase):
    async def _drain(self, session: ThreadSession):
        task = session._run_task
        if task is not None:
            await task

    async def test_start_run_clears_aborted(self):
        graph = _FakeGraph()
        session = ThreadSession("s1")
        with mock.patch(
            "app.agents.graphs.get_graph", mock.AsyncMock(return_value=graph)
        ):
            await session.start_run({"mode": "plan", "session": {"id": "s1"}})
            await self._drain(session)

        self.assertEqual(len(graph.aupdate_calls), 1)
        self.assertIsInstance(graph.inputs[0], dict)

    async def test_resume_run_sends_command_and_skips_aupdate(self):
        graph = _FakeGraph()
        session = ThreadSession("s1")
        with mock.patch(
            "app.agents.graphs.get_graph", mock.AsyncMock(return_value=graph)
        ):
            await session.resume_run("Next.js")
            await self._drain(session)

        self.assertEqual(graph.aupdate_calls, [])
        self.assertEqual(len(graph.inputs), 1)
        self.assertIsInstance(graph.inputs[0], Command)
        self.assertEqual(graph.inputs[0].resume, "Next.js")

    async def test_cancel_on_pending_interrupt_resumes_aborted(self):
        graph = _FakeGraph(interrupts=(object(),))
        session = ThreadSession("s1")
        with mock.patch(
            "app.agents.graphs.get_graph", mock.AsyncMock(return_value=graph)
        ):
            self.assertTrue(await session.cancel())
            await self._drain(session)

        self.assertEqual(len(graph.inputs), 1)
        self.assertIsInstance(graph.inputs[0], Command)
        # 恢复出的这一轮立刻判中止：run 已跑完且没有挂起
        self.assertFalse(session.is_running())

    async def test_cancel_without_interrupt_returns_false(self):
        graph = _FakeGraph(interrupts=())
        session = ThreadSession("s1")
        with mock.patch(
            "app.agents.graphs.get_graph", mock.AsyncMock(return_value=graph)
        ):
            self.assertFalse(await session.cancel())


if __name__ == "__main__":
    unittest.main()
