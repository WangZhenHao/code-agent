"""plan 模式专用工具（ask_user / write_plan）的离线测试。"""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from unittest import mock

from langgraph.errors import GraphInterrupt

from app.agents.tools.plan import build_ask_user_tool, build_write_plan_tool


@dataclass
class _ExecResult:
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0


class _FakeCommands:
    def __init__(self):
        self.commands: list[str] = []

    def run(self, command: str, timeout: int = 60):
        self.commands.append(command)
        return _ExecResult()


class _FakeFiles:
    def __init__(self):
        self.written: dict[str, str] = {}

    def write(self, path: str, content: bytes | str, timeout: int = 60):
        self.written[path] = content if isinstance(content, str) else content.decode()
        return None


class _FakeSandbox:
    def __init__(self):
        self.commands = _FakeCommands()
        self.files = _FakeFiles()


class _FakeSession:
    def __init__(self):
        self.added: list = []
        self.commits = 0

    def add(self, obj):
        self.added.append(obj)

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


class _FakeThreadSession:
    def __init__(self):
        self.events: list[dict] = []

    def _emit(self, event):
        self.events.append(event)


class AskUserToolTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_ask_user_emits_batch_event_and_interrupts(self):
        thread = _FakeThreadSession()
        with (
            mock.patch(
                "app.agents.threading.thread_session.get_session",
                return_value=thread,
            ),
            # interrupt() 需要 LangGraph 运行时上下文，单测里用假实现替代
            mock.patch(
                "app.agents.tools.plan.interrupt",
                side_effect=GraphInterrupt(),
            ) as fake_interrupt,
        ):
            tool = build_ask_user_tool("s1")
            with self.assertRaises(GraphInterrupt):
                await tool.ainvoke(
                    {
                        "name": "ask_user",
                        "type": "tool_call",
                        "id": "call_q1",
                        "args": {
                            "questions": [
                                {
                                    "id": "q1",
                                    "question": "用哪个框架？",
                                    "options": ["Next.js", "Vue"],
                                    "allow_free_text": True,
                                },
                                {
                                    "id": "q2",
                                    "question": "要不要登录？",
                                    "options": ["要", "不要"],
                                },
                            ]
                        },
                    }
                )

        self.assertTrue(thread.events)
        payload = thread.events[0]["params"]["data"]["payload"]
        # question_id 取 tool_call_id：恢复重跑时保持同一个 id，前端据此去重
        self.assertEqual(payload["question_id"], "call_q1")
        self.assertEqual(payload["kind"], "ask_user")
        self.assertEqual(len(payload["questions"]), 2)
        self.assertEqual(payload["questions"][0]["id"], "q1")
        self.assertEqual(payload["questions"][0]["options"], ["Next.js", "Vue"])
        self.assertTrue(payload["questions"][0]["allow_free_text"])
        self.assertEqual(payload["questions"][1]["question"], "要不要登录？")
        self.assertTrue(payload["questions"][1]["allow_free_text"])
        fake_interrupt.assert_called_once()


class WritePlanToolTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_write_plan_writes_file_and_row(self):
        sandbox = _FakeSandbox()
        session = _FakeSession()
        thread = _FakeThreadSession()
        with (
            mock.patch(
                "app.agents.tools.plan.SessionLocal", _FakeSessionLocal(session)
            ),
            mock.patch(
                "app.agents.threading.thread_session.get_session", return_value=thread
            ),
        ):
            tool = build_write_plan_tool(sandbox, "s1")
            result = await tool.ainvoke(
                {
                    "name": "write_plan",
                    "type": "tool_call",
                    "id": "call_1",
                    "args": {
                        "title": "改造登录",
                        "content": "# 计划\n\n1. 改 a.py",
                    },
                }
            )

        text = str(result.content)
        self.assertIn(".code-agent/plan-", text)
        self.assertEqual(len(sandbox.files.written), 1)
        path, content = next(iter(sandbox.files.written.items()))
        self.assertTrue(path.startswith(".code-agent/plan-"))
        self.assertEqual(content, "# 计划\n\n1. 改 a.py")

        self.assertEqual(len(session.added), 1)
        plan = session.added[0]
        self.assertEqual(plan.session_id, "s1")
        self.assertEqual(plan.title, "改造登录")
        self.assertEqual(plan.path, path)
        self.assertEqual(plan.tool_call_id, "call_1")
        self.assertEqual(plan.status, "pending")

        self.assertEqual(thread.events[0]["params"]["data"]["name"], "plan")
        payload = thread.events[0]["params"]["data"]["payload"]
        self.assertEqual(payload["path"], path)
        self.assertEqual(payload["content"], "# 计划\n\n1. 改 a.py")

    async def test_empty_content_is_rejected(self):
        sandbox = _FakeSandbox()
        tool = build_write_plan_tool(sandbox, "s1")
        result = await tool.ainvoke(
            {
                "name": "write_plan",
                "type": "tool_call",
                "id": "call_2",
                "args": {"title": "t", "content": "  "},
            }
        )
        self.assertIn("错误", str(result.content))
        self.assertEqual(sandbox.files.written, {})


if __name__ == "__main__":
    unittest.main()
