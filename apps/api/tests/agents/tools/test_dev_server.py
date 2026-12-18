"""`agents/tools/dev_server.py` 的离线测试：验证工具壳把调用转给 preview 动作。

装依赖 / 起服务的细节（事件顺序、日志摘要）在 `tests/api/sandbox/test_preview.py`
里测；这里只关心工具绑定到了正确的 session / sandbox 并透传文本结果。

跑法：uv run python -m unittest tests.agents.tools.test_dev_server
"""

from __future__ import annotations

import unittest
from unittest import mock

from app.agents.tools import dev_server
from app.api.sandbox import preview

SID = "s1"


class BuildDevServerToolsTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sandbox = mock.Mock()

    async def test_install_tool_delegates_with_session_and_sandbox(self):
        install = mock.AsyncMock(return_value=(True, "依赖安装完成。"))
        with mock.patch.object(preview, "install_dependencies", install):
            tools = dev_server.build_dev_server_tools(SID, self.sandbox)
            text = await tools[0].ainvoke({})

        install.assert_awaited_once_with(SID, self.sandbox)
        self.assertEqual(text, "依赖安装完成。")

    async def test_start_tool_delegates_with_session_and_sandbox(self):
        start = mock.AsyncMock(return_value=(True, "开发服务器已启动：http://x/"))
        with mock.patch.object(preview, "start_web_server", start):
            tools = dev_server.build_dev_server_tools(SID, self.sandbox)
            text = await tools[1].ainvoke({})

        start.assert_awaited_once_with(SID, self.sandbox)
        self.assertEqual(text, "开发服务器已启动：http://x/")


if __name__ == "__main__":
    unittest.main()
