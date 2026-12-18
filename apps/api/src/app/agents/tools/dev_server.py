"""install_dependencies / start_web_server：agent 自己装依赖、起 dev server。

为什么是专用工具而不是让模型用 `execute` 跑 `pnpm install` / `nohup pnpm run dev`：

- 前端要在 WS 上看到「安装中 / 安装完成 / 启动中 / 失败」的进度。专用工具的
  入口和终点是确定的，事件与命令一一对应；靠后端正则嗅探 `execute` 的命令，
  换个写法（`pnpm i`、`yarn add`）就漏了。
- 失败时可以把 `/tmp/next.log` 的尾部一起带进事件和工具结果，模型知道下一步
  该看什么，用户也不用翻日志。
- 动作本身（装依赖、探测/兜底/写库/推送）集中在 `api/sandbox/preview.py`，
  WS 的 `web.sandbox_preview_start` 后台流程也复用同一套，本模块只做工具包装。

两个工具都是 **async**：`events.publish` 最终往 asyncio.Queue 里塞（见
`ws/core/connection.py`），不能从工作线程调用；阻塞的 shell 用
`asyncio.to_thread` 丢出去，不占事件循环。
"""

from __future__ import annotations

from k8s_agent_sandbox.sandbox import Sandbox
from langchain_core.tools import BaseTool, tool

from app.api.sandbox import preview

INSTALL_DESCRIPTION = """安装 /workspace 里 package.json 声明的依赖（执行 pnpm install）。

使用时机：
- 用 codegen init 建完项目后；
- 修改 package.json 的 dependencies/devDependencies 后需要重新安装时。
（`pnpm add <pkg>` 会顺带安装，不需要再调这个工具。）

前置条件：/workspace 下必须已有 package.json，否则返回错误提示。

执行期间会向前端推送安装进度；安装较慢是正常的，等待返回即可。"""

START_DESCRIPTION = """启动 /workspace 里的 Web 开发服务器（监听 3000 端口），并等待它就绪。

使用时机：业务代码写完、需要让用户看到页面时调用一次。已在运行时直接返回地址，
不会重复启动。不要用 execute 自己跑 pnpm dev / next dev —— 那样前端收不到启动
状态，预览也不会被登记。

工具返回前已经探测过页面可访问（HTTP 200），成功结果里会明确写出；看到成功结果
后不需要再用 bash / curl 重复验证页面。

前置条件：package.json 与 node_modules 都存在（先调用 install_dependencies）。
启动失败时返回 /tmp/next.log 的日志尾部，按日志修复后重试。"""


def build_dev_server_tools(session_id: str, sandbox: Sandbox) -> list[BaseTool]:
    """产出装依赖、起服务器两个工具，绑定到当前会话与沙箱。

    session_id 用来推 WS 事件（devbox = 会话 id），sandbox 是已就绪的句柄——
    工具在 `code_agent` 里建，那时沙箱一定已经启动（`start_agent_run` 保证）。
    """

    @tool("install_dependencies", description=INSTALL_DESCRIPTION)
    async def install_dependencies() -> str:
        _, text = await preview.install_dependencies(session_id, sandbox)
        return text

    @tool("start_web_server", description=START_DESCRIPTION)
    async def start_web_server() -> str:
        _, text = await preview.start_web_server(session_id, sandbox)
        return text

    return [install_dependencies, start_web_server]
