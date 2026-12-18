"""`api/sandbox/preview.py` 的离线测试：不连沙箱、不连库、不连 WS。

测三组容易静默出错的事：

  - 请求侧：已在运行直接返回 running 快照、不落 building；否则落 building、
    推 building、起后台任务并返回 building 快照；
  - 后台流程：沙箱起不来落 failed；没有 package.json 回到 idle（不装依赖）；
    装依赖 → 起服务的顺序与失败时落 failed；
  - dev server 状态机：已在跑时不重启；探测 200 才算 running，超时是 failed；
    无论成败都写库并推送；安装/启动动作的 WS 事件阶段与失败日志摘要。

跑法：uv run python -m unittest tests.api.sandbox.test_preview
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from unittest import mock

from app.api.sandbox import preview
from app.db.models.session import PreviewStatus

SID = "s1"
URL = "http://abc.localtest.me/"


def _row(
    status: str = PreviewStatus.idle.value,
    preview_time: datetime | None = None,
) -> mock.Mock:
    row = mock.Mock()
    row.id = SID
    row.preview_status = status
    row.preview_url = URL if status == PreviewStatus.running.value else None
    row.preview_time = preview_time
    return row


class RequestPreviewStartTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._persist = mock.AsyncMock()
        self._publish = mock.Mock()
        self._schedule = mock.Mock()
        stack = [
            mock.patch.object(preview, "persist_preview", self._persist),
            mock.patch.object(preview, "_publish", self._publish),
            mock.patch.object(preview, "_schedule_preview_start", self._schedule),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    async def test_running_returns_snapshot_without_restarting(self):
        out = await preview.request_preview_start(_row(PreviewStatus.running.value))

        self.assertEqual(out["status"], PreviewStatus.running.value)
        self.assertEqual(out["preview_url"], URL)
        self.assertTrue(out["preview_enabled"])
        self._persist.assert_not_awaited()
        self._publish.assert_not_called()
        self._schedule.assert_not_called()

    async def test_idle_marks_building_and_schedules_background(self):
        now = datetime.now(UTC)
        out = await preview.request_preview_start(_row(preview_time=now))

        self.assertEqual(out["status"], PreviewStatus.building.value)
        self.assertIsNone(out["preview_url"])
        self.assertFalse(out["preview_enabled"])
        # 保留 preview_time：它标记沙箱在跑，building 不该清掉
        self._persist.assert_awaited_once_with(SID, PreviewStatus.building, None, now)
        self._publish.assert_called_once_with(SID, PreviewStatus.building, None)
        self._schedule.assert_called_once_with(SID)


class RunPreviewStartTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sandbox = mock.Mock()
        self._persist = mock.AsyncMock()
        self._publish = mock.Mock()
        self._start_sandbox = mock.AsyncMock(return_value=self.sandbox)
        self._install = mock.AsyncMock(return_value=(True, "ok"))
        self._start = mock.AsyncMock(return_value=(True, "ok"))
        self._wait_package = mock.Mock(return_value=True)
        stack = [
            mock.patch.object(preview, "persist_preview", self._persist),
            mock.patch.object(preview, "_publish", self._publish),
            mock.patch.object(preview, "_wait_package_json", self._wait_package),
            mock.patch.object(preview, "install_dependencies", self._install),
            mock.patch.object(preview, "start_web_server", self._start),
            mock.patch("app.api.sandbox.service.start_sandbox", self._start_sandbox),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    async def test_missing_package_json_goes_back_to_idle(self):
        self._wait_package.return_value = False
        await preview._run_preview_start(SID)

        self._persist.assert_awaited_once_with(SID, PreviewStatus.idle, None, None)
        self._publish.assert_called_once_with(SID, PreviewStatus.idle, None)
        self._install.assert_not_awaited()
        self._start.assert_not_awaited()

    async def test_unreachable_sandbox_marks_failed_not_idle(self):
        # 沙箱刚 resume 时命令可能暂时不可用：不能误判成「没有项目」回到 idle。
        self._wait_package.return_value = None
        await preview._run_preview_start(SID)

        self._persist.assert_awaited_once_with(SID, PreviewStatus.failed, None, None)
        self._publish.assert_called_once_with(SID, PreviewStatus.failed, None)
        self._install.assert_not_awaited()

    async def test_install_failure_marks_failed_without_starting(self):
        self._install.return_value = (False, "依赖安装失败")
        await preview._run_preview_start(SID)

        self._start.assert_not_awaited()
        self._persist.assert_awaited_once_with(SID, PreviewStatus.failed, None, None)
        self._publish.assert_called_once_with(SID, PreviewStatus.failed, None)

    async def test_success_installs_then_starts(self):
        await preview._run_preview_start(SID)

        self._install.assert_awaited_once_with(SID, self.sandbox)
        self._start.assert_awaited_once_with(SID, self.sandbox)
        self._persist.assert_not_awaited()
        self._publish.assert_not_called()

    async def test_start_failure_marks_failed(self):
        self._start.return_value = (False, "启动失败")
        await preview._run_preview_start(SID)

        self._persist.assert_awaited_once_with(SID, PreviewStatus.failed, None, None)
        self._publish.assert_called_once_with(SID, PreviewStatus.failed, None)

    async def test_sandbox_failure_marks_failed(self):
        self._start_sandbox.side_effect = RuntimeError("no sandbox")
        await preview._run_preview_start(SID)

        self._persist.assert_awaited_once_with(SID, PreviewStatus.failed, None, None)
        self._publish.assert_called_once_with(SID, PreviewStatus.failed, None)
        self._install.assert_not_awaited()

    async def test_unexpected_exception_marks_failed(self):
        self._install.side_effect = RuntimeError("boom")
        await preview._run_preview_start(SID)

        self._persist.assert_awaited_once_with(SID, PreviewStatus.failed, None, None)
        self._publish.assert_called_once_with(SID, PreviewStatus.failed, None)


class InstallDependenciesTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sandbox = mock.Mock()
        self.sandbox.commands.run.return_value = mock.Mock(
            stdout="Added 120 packages", stderr="", exit_code=0
        )
        self._publish = mock.Mock()
        stack = [
            mock.patch.object(preview, "publish_setup", self._publish),
            mock.patch.object(preview, "_wait_package_json", return_value=True),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def _stages(self) -> list[tuple[str, str]]:
        return [(c.args[1], c.args[2]) for c in self._publish.call_args_list]

    async def test_success_publishes_running_then_success(self):
        ok, text = await preview.install_dependencies(SID, self.sandbox)

        self.assertTrue(ok)
        self.sandbox.commands.run.assert_called_once_with(
            preview.INSTALL_COMMAND, timeout=preview.INSTALL_TIMEOUT
        )
        self.assertEqual(
            self._stages(),
            [("dependencies", "running"), ("dependencies", "success")],
        )
        self.assertIn("依赖安装完成", text)

    async def test_failure_carries_stderr(self):
        self.sandbox.commands.run.return_value = mock.Mock(
            stdout="", stderr="ERR_PNPM_NO_LOCKFILE", exit_code=1
        )
        ok, text = await preview.install_dependencies(SID, self.sandbox)

        self.assertFalse(ok)
        self.assertEqual(self._stages()[-1], ("dependencies", "failed"))
        self.assertIn("ERR_PNPM_NO_LOCKFILE", self._publish.call_args.args[3])
        self.assertIn("exit code", text)

    async def test_unexpected_exception_becomes_event_and_text(self):
        self.sandbox.commands.run.side_effect = RuntimeError("tunnel down")
        with mock.patch.object(preview, "_RUN_SHELL_RETRY_INTERVAL", 0):
            ok, text = await preview.install_dependencies(SID, self.sandbox)

        self.assertFalse(ok)
        self.assertEqual(self._stages()[-1], ("dependencies", "failed"))
        self.assertIn("tunnel down", self._publish.call_args.args[3])
        self.assertIn("tunnel down", text)

    async def test_transient_sandbox_error_is_retried(self):
        # 沙箱刚 resume 时 router 可能先回 502，重试到成功即可，不该报错给模型。
        self.sandbox.commands.run.side_effect = [
            RuntimeError("Failed to communicate with the sandbox"),
            mock.Mock(stdout="Added 120 packages", stderr="", exit_code=0),
        ]
        with mock.patch.object(preview, "_RUN_SHELL_RETRY_INTERVAL", 0):
            ok, text = await preview.install_dependencies(SID, self.sandbox)

        self.assertTrue(ok)
        self.assertEqual(self.sandbox.commands.run.call_count, 2)
        self.assertEqual(self._stages()[-1], ("dependencies", "success"))
        self.assertIn("依赖安装完成", text)

    async def test_timeout_is_not_retried(self):
        # 超时不重试：再跑一遍等于把同一段可能还在执行的命令从头再来。
        class ReadTimeout(Exception):
            pass

        self.sandbox.commands.run.side_effect = ReadTimeout("read timeout")
        ok, text = await preview.install_dependencies(SID, self.sandbox)

        self.assertFalse(ok)
        self.assertEqual(self.sandbox.commands.run.call_count, 1)
        self.assertEqual(self._stages()[-1], ("dependencies", "failed"))
        self.assertIn("read timeout", text)

    async def test_missing_package_json_publishes_nothing(self):
        with mock.patch.object(preview, "_wait_package_json", return_value=False):
            ok, text = await preview.install_dependencies(SID, self.sandbox)

        self.assertFalse(ok)
        self._publish.assert_not_called()
        self.sandbox.commands.run.assert_not_called()
        self.assertIn("codegen init", text)

    async def test_unavailable_sandbox_on_package_check_fails_without_running(self):
        with mock.patch.object(preview, "_wait_package_json", return_value=None):
            ok, text = await preview.install_dependencies(SID, self.sandbox)

        self.assertFalse(ok)
        self.assertEqual(self._stages()[-1], ("dependencies", "failed"))
        self.sandbox.commands.run.assert_not_called()
        self.assertIn("暂不可用", text)


class StartWebServerTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sandbox = mock.Mock()
        self._publish = mock.Mock()
        self._ensure = mock.AsyncMock()
        self._ready = mock.Mock(return_value=False)
        self._deps = mock.Mock(return_value=True)
        self._log = mock.Mock(return_value="Error: port 3000 in use")
        stack = [
            mock.patch.object(preview, "publish_setup", self._publish),
            mock.patch.object(preview, "ensure_dev_server", self._ensure),
            mock.patch.object(preview, "dev_server_ready", self._ready),
            mock.patch.object(preview, "has_dependencies", self._deps),
            mock.patch.object(preview, "dev_server_log", self._log),
            mock.patch.object(preview, "sandbox_url", lambda s: URL),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def _stages(self) -> list[tuple[str, str]]:
        return [(c.args[1], c.args[2]) for c in self._publish.call_args_list]

    async def test_running_skips_start_but_syncs_status(self):
        self._ready.return_value = True
        self._ensure.return_value = True
        ok, text = await preview.start_web_server(SID, self.sandbox)

        self.assertTrue(ok)
        self._ensure.assert_awaited_once_with(SID, self.sandbox)
        self.assertEqual(self._stages(), [("server", "success")])
        self.assertIn(URL, text)
        self.assertIn("HTTP 200", text)

    async def test_success_after_ensure(self):
        self._ensure.return_value = True
        ok, text = await preview.start_web_server(SID, self.sandbox)

        self.assertTrue(ok)
        self._ensure.assert_awaited_once_with(SID, self.sandbox)
        self.assertEqual(self._stages(), [("server", "running"), ("server", "success")])
        self.assertIn(URL, text)
        self.assertIn("HTTP 200", text)

    async def test_failure_carries_log_tail(self):
        self._ensure.return_value = False
        ok, text = await preview.start_web_server(SID, self.sandbox)

        self.assertFalse(ok)
        self.assertEqual(self._stages()[-1], ("server", "failed"))
        self.assertEqual(self._publish.call_args.args[3], "Error: port 3000 in use")
        self.assertIn("/tmp/next.log", text)

    async def test_ensure_exception_stops_with_failed_event(self):
        self._ensure.side_effect = RuntimeError("sandbox gone")
        ok, text = await preview.start_web_server(SID, self.sandbox)

        self.assertFalse(ok)
        self.assertEqual(self._stages()[-1], ("server", "failed"))
        self.assertIn("sandbox gone", self._publish.call_args.args[3])
        self.assertIn("sandbox gone", text)

    async def test_missing_dependencies_stops_before_starting(self):
        self._deps.return_value = False
        ok, text = await preview.start_web_server(SID, self.sandbox)

        self.assertFalse(ok)
        self._ensure.assert_not_awaited()
        self._publish.assert_not_called()
        self.assertIn("install_dependencies", text)


class PreviewTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 替代同步 SDK 的时间开销：探测序列由 ready_after 控制（第几次探测返回 True）。
        self.sandbox = mock.Mock()
        self._persist = mock.AsyncMock()
        self._publish = mock.Mock()
        # 库里还没有预览记录是常态；具体分支在用例里改 return_value。
        self._current = mock.AsyncMock(return_value=(None, None))
        stack = [
            mock.patch.object(preview, "persist_preview", self._persist),
            mock.patch.object(preview, "_publish", self._publish),
            mock.patch.object(preview, "_current_preview", self._current),
            mock.patch.object(preview, "has_dependencies", return_value=True),
            mock.patch.object(preview, "sandbox_url", lambda s: URL),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    async def test_already_running_does_not_restart(self):
        with (
            mock.patch.object(preview, "_probe", return_value=True),
            mock.patch.object(preview, "start_and_wait") as start,
        ):
            await preview.ensure_dev_server(SID, self.sandbox)

        start.assert_not_called()
        self._persist.assert_awaited_once()
        args = self._persist.await_args.args
        self.assertEqual(args[1], PreviewStatus.running)
        self.assertEqual(args[2], URL)
        self._publish.assert_called_once_with(SID, PreviewStatus.running, URL)

    async def test_already_pushed_does_not_write_again(self):
        with (
            mock.patch.object(preview, "_probe", return_value=True),
            mock.patch.object(
                preview,
                "_current_preview",
                return_value=(
                    PreviewStatus.running.value,
                    URL,
                ),
            ),
        ):
            await preview.ensure_dev_server(SID, self.sandbox)

        self._persist.assert_not_awaited()
        self._publish.assert_not_called()

    async def test_not_running_goes_building_then_running(self):
        with (
            mock.patch.object(preview, "_probe", return_value=False),
            mock.patch.object(preview, "start_and_wait", return_value=True),
        ):
            await preview.ensure_dev_server(SID, self.sandbox)

        statuses = [c.args[1] for c in self._persist.await_args_list]
        self.assertEqual(statuses, [PreviewStatus.building, PreviewStatus.running])
        # building 阶段不带地址：dev server 还没起来，给了也是假的。
        self.assertIsNone(self._persist.await_args_list[0].args[2])
        self._publish.assert_called_once_with(SID, PreviewStatus.running, URL)

    async def test_timeout_is_failed_and_still_publishes(self):
        with (
            mock.patch.object(preview, "_probe", return_value=False),
            mock.patch.object(preview, "start_and_wait", return_value=False),
        ):
            await preview.ensure_dev_server(SID, self.sandbox)

        statuses = [c.args[1] for c in self._persist.await_args_list]
        self.assertEqual(statuses, [PreviewStatus.building, PreviewStatus.failed])
        self._publish.assert_called_once_with(SID, PreviewStatus.failed, URL)

    async def test_start_and_wait_polls_until_200(self):
        probe = mock.Mock(side_effect=[False, True])
        with (
            mock.patch.object(preview, "_probe", probe),
            mock.patch.object(preview, "_PROBE_INTERVAL", 0),
        ):
            self.assertTrue(preview.start_and_wait(self.sandbox))

        self.sandbox.commands.run.assert_called_once_with(preview.PREVIEW_COMMAND)
        self.assertEqual(probe.call_count, 2)

    async def test_start_and_wait_gives_up_after_attempts(self):
        with (
            mock.patch.object(preview, "_probe", return_value=False),
            mock.patch.object(preview, "_PROBE_INTERVAL", 0),
            mock.patch.object(preview, "_PROBE_ATTEMPTS", 3),
        ):
            self.assertFalse(preview.start_and_wait(self.sandbox))

    def test_probe_treats_errors_as_not_ready(self):
        self.sandbox.commands.run.side_effect = RuntimeError("pod gone")
        self.assertFalse(preview._probe(self.sandbox))

    def test_has_package_json(self):
        self.sandbox.commands.run.return_value = mock.Mock(stdout="0\n")
        self.assertTrue(preview.has_package_json(self.sandbox))
        self.sandbox.commands.run.return_value = mock.Mock(stdout="1\n")
        self.assertFalse(preview.has_package_json(self.sandbox))

    def test_probe_package_json_distinguishes_command_failure(self):
        self.sandbox.commands.run.return_value = mock.Mock(stdout="0")
        self.assertIs(preview.probe_package_json(self.sandbox), True)
        self.sandbox.commands.run.return_value = mock.Mock(stdout="1")
        self.assertIs(preview.probe_package_json(self.sandbox), False)
        self.sandbox.commands.run.side_effect = RuntimeError("pod not ready")
        self.assertIsNone(preview.probe_package_json(self.sandbox))
        self.sandbox.commands.run.side_effect = None
        self.sandbox.commands.run.return_value = mock.Mock(stdout="")
        self.assertIsNone(preview.probe_package_json(self.sandbox))

    def test_wait_package_json_retries_until_command_works(self):
        self.sandbox.commands.run.side_effect = [
            RuntimeError("pod not ready"),
            mock.Mock(stdout="0"),
        ]
        with mock.patch.object(preview, "_PACKAGE_CHECK_INTERVAL", 0):
            self.assertIs(preview._wait_package_json(self.sandbox), True)
        self.assertEqual(self.sandbox.commands.run.call_count, 2)

    def test_wait_package_json_gives_up_after_attempts(self):
        self.sandbox.commands.run.side_effect = RuntimeError("pod not ready")
        with (
            mock.patch.object(preview, "_PACKAGE_CHECK_INTERVAL", 0),
            mock.patch.object(preview, "_PACKAGE_CHECK_ATTEMPTS", 3),
        ):
            self.assertIsNone(preview._wait_package_json(self.sandbox))
        self.assertEqual(self.sandbox.commands.run.call_count, 3)

    def test_payload_shape_matches_rpc(self):
        # 推送和 web.preview_status 应答必须同形状，否则前端要写两套解析。
        payload = preview.preview_payload("running", "http://x/")
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["preview_url"], "http://x/")
        self.assertTrue(payload["preview_enabled"])
        self.assertFalse(preview.preview_payload("idle", None)["preview_enabled"])
        self.assertEqual(set(payload), {"status", "preview_url", "preview_enabled"})


if __name__ == "__main__":
    unittest.main()
