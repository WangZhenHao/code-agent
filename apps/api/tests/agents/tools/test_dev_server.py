"""`agents/tools/dev_server.py` 的离线测试：不连沙箱、不连库、不连 WS。

测的是两件容易静默出错的事：WS 事件的阶段/终态顺序，以及失败时有没有把日志
摘要带出去（前端和模型都靠它定位问题）。工具是 `@tool` 包装过的，直接测内部
的 `_install` / `_start`，免得构造 ToolCall。

跑法：uv run python -m unittest tests.agents.tools.test_dev_server
"""

from __future__ import annotations

import unittest
from unittest import mock

from app.agents.tools import dev_server

SID = "s1"


class InstallDependenciesTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sandbox = mock.Mock()
        self._publish = mock.Mock()
        self._run = mock.Mock()
        stack = [
            mock.patch.object(dev_server, "publish_setup", self._publish),
            mock.patch.object(dev_server, "run_shell_raw", self._run),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def _stages(self) -> list[tuple[str, str]]:
        return [(c.args[1], c.args[2]) for c in self._publish.call_args_list]

    async def test_success_publishes_running_then_success(self):
        self._run.return_value = ("Added 120 packages", "", 0)
        with mock.patch.object(dev_server, "_has_package_json", return_value=True):
            text = await dev_server._install(SID, self.sandbox)

        self._run.assert_called_once_with(
            self.sandbox, dev_server.INSTALL_COMMAND, dev_server.INSTALL_TIMEOUT
        )
        self.assertEqual(
            self._stages(),
            [("dependencies", "running"), ("dependencies", "success")],
        )
        self.assertIn("依赖安装完成", text)

    async def test_failure_carries_stderr(self):
        self._run.return_value = ("", "ERR_PNPM_NO_LOCKFILE  Cannot install", 1)
        with mock.patch.object(dev_server, "_has_package_json", return_value=True):
            text = await dev_server._install(SID, self.sandbox)

        self.assertEqual(self._stages()[-1], ("dependencies", "failed"))
        message = self._publish.call_args.args[3]
        self.assertIn("ERR_PNPM_NO_LOCKFILE", message)
        self.assertIn("exit code", text)

    async def test_unexpected_exception_becomes_event_and_text(self):
        # 工具不许把异常冒泡给图：没转换的异常会让整轮节点失败。
        self._run.side_effect = RuntimeError("tunnel down")
        with mock.patch.object(dev_server, "_has_package_json", return_value=True):
            text = await dev_server._install(SID, self.sandbox)

        self.assertEqual(self._stages()[-1], ("dependencies", "failed"))
        self.assertIn("tunnel down", self._publish.call_args.args[3])
        self.assertIn("tunnel down", text)

    async def test_missing_package_json_publishes_nothing(self):
        with mock.patch.object(dev_server, "_has_package_json", return_value=False):
            text = await dev_server._install(SID, self.sandbox)

        self._publish.assert_not_called()
        self._run.assert_not_called()
        self.assertIn("codegen init", text)


class StartWebServerTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sandbox = mock.Mock()
        self._publish = mock.Mock()
        self._ensure = mock.AsyncMock()
        self._ready = mock.Mock(return_value=False)
        self._deps = mock.Mock(return_value=True)
        self._log = mock.Mock(return_value="Error: port 3000 in use")
        stack = [
            mock.patch.object(dev_server, "publish_setup", self._publish),
            mock.patch.object(dev_server, "ensure_dev_server", self._ensure),
            mock.patch.object(dev_server, "dev_server_ready", self._ready),
            mock.patch.object(dev_server, "has_dependencies", self._deps),
            mock.patch.object(dev_server, "dev_server_log", self._log),
            mock.patch.object(
                dev_server, "sandbox_url", lambda s: "http://abc.localtest.me/"
            ),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def _stages(self) -> list[tuple[str, str]]:
        return [(c.args[1], c.args[2]) for c in self._publish.call_args_list]

    async def test_running_skips_start_but_syncs_status(self):
        # 已在跑：ensure_dev_server 只探测、不重启，但会把库里状态补齐。
        self._ready.return_value = True
        self._ensure.return_value = True
        text = await dev_server._start(SID, self.sandbox)

        self._ensure.assert_awaited_once_with(SID, self.sandbox)
        self.assertEqual(self._stages(), [("server", "success")])
        self.assertIn("http://abc.localtest.me/", text)

    async def test_success_after_ensure(self):
        self._ensure.return_value = True
        text = await dev_server._start(SID, self.sandbox)

        self._ensure.assert_awaited_once_with(SID, self.sandbox)
        self.assertEqual(self._stages(), [("server", "running"), ("server", "success")])
        self.assertIn("http://abc.localtest.me/", text)

    async def test_failure_carries_log_tail(self):
        self._ensure.return_value = False
        text = await dev_server._start(SID, self.sandbox)

        self.assertEqual(self._stages()[-1], ("server", "failed"))
        self.assertEqual(self._publish.call_args.args[3], "Error: port 3000 in use")
        self.assertIn("/tmp/next.log", text)

    async def test_ensure_exception_stops_with_failed_event(self):
        self._ensure.side_effect = RuntimeError("sandbox gone")
        text = await dev_server._start(SID, self.sandbox)

        self.assertEqual(self._stages()[-1], ("server", "failed"))
        self.assertIn("sandbox gone", self._publish.call_args.args[3])
        self.assertIn("sandbox gone", text)

    async def test_missing_dependencies_stops_before_starting(self):
        self._deps.return_value = False
        text = await dev_server._start(SID, self.sandbox)

        self._ensure.assert_not_awaited()
        self._publish.assert_not_called()
        self.assertIn("install_dependencies", text)


if __name__ == "__main__":
    unittest.main()
