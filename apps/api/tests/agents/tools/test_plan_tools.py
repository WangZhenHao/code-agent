"""plan 模式专用工具（ask_user / write_plan）的离线测试。"""

from __future__ import annotations

import asyncio
import unittest
from dataclasses import dataclass
from unittest import mock

from app.agents.helper.ask_user import register_question, resolve_question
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
    async def test_ask_user_pauses_and_returns_answer(self):
        thread = _FakeThreadSession()
        with mock.patch(
            "app.agents.threading.thread_session.get_session", return_value=thread
        ):
            tool = build_ask_user_tool("s1")
            task = asyncio.create_task(
                tool.ainvoke(
                    {
                        "question": "用哪个框架？",
                        "options": ["Next.js", "Vue"],
                        "allow_free_text": True,
                    }
                )
            )
            # 让工具跑到 await future 处，事件已经发出
            for _ in range(20):
                if thread.events:
                    break
                await asyncio.sleep(0)
            self.assertTrue(thread.events)
            payload = thread.events[0]["params"]["data"]["payload"]
            self.assertEqual(payload["question"], "用哪个框架？")
            self.assertEqual(payload["options"], ["Next.js", "Vue"])
            self.assertTrue(payload["allow_free_text"])

            # 模拟用户回答
            self.assertIsNotNone(resolve_question(payload["question_id"], "Next.js"))
            result = await asyncio.wait_for(task, timeout=1)
            self.assertIn("Next.js", str(result))

    async def test_resolving_missing_question_returns_none(self):
        self.assertIsNone(resolve_question("nope", "x"))

    async def test_registered_question_has_unique_id(self):
        q1 = register_question("s1", "q", ["a"], True)
        q2 = register_question("s1", "q", ["a"], True)
        self.assertNotEqual(q1.question_id, q2.question_id)
        q1.future.cancel()
        q2.future.cancel()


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
