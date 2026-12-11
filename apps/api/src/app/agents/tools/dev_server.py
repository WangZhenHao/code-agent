"""install_dependencies / start_web_server：agent 自己装依赖、起 dev server。

为什么是专用工具而不是让模型用 `execute` 跑 `pnpm install` / `nohup pnpm run dev`：

- 前端要在 WS 上看到「安装中 / 安装完成 / 启动中 / 失败」的进度。专用工具的
  入口和终点是确定的，事件与命令一一对应；靠后端正则嗅探 `execute` 的命令，
  换个写法（`pnpm i`、`yarn add`）就漏了。
- 失败时可以把 `/tmp/next.log` 的尾部一起带进事件和工具结果，模型知道下一步
  该看什么，用户也不用翻日志。
- dev server 的探测/兜底/写库/推送都集中在 `api/sandbox/preview.py`，
  本模块只做「调它、把结果包成事件和文本」。

两个工具都是 **async**：`events.publish` 最终往 asyncio.Queue 里塞（见
`ws/core/connection.py`），不能从工作线程调用；阻塞的 shell 用
`asyncio.to_thread` 丢出去，不占事件循环。
"""

from __future__ import annotations

import asyncio
import logging
from typing import cast

from k8s_agent_sandbox.sandbox import Sandbox
from langchain_core.tools import BaseTool, tool

from app.agents.tools._common import (
    MAX_OUTPUT_CHARS,
    SandboxLike,
    SandboxToolError,
    run_shell_raw,
    truncate,
)
from app.api.sandbox.client import sandbox_url
from app.api.sandbox.preview import (
    dev_server_log,
    dev_server_ready,
    ensure_dev_server,
    has_dependencies,
    publish_setup,
)

logger = logging.getLogger(__name__)

# pnpm 是模板约定的包管理器（见 agent_prompt 与 codegen 模板）。首次安装可能
# 拉几百个包，默认 120s 不够，用工具上限 600s。
INSTALL_COMMAND = "pnpm install"
INSTALL_TIMEOUT = 600

# 事件 message / 工具输出里只留末尾这么多字符：日志头部是版本信息，有价值的
# 报错基本在尾部，整段塞进事件既超长又没人看。
_TAIL_CHARS = 2000

_HAS_PACKAGE_JSON = "sh -c 'test -f /workspace/package.json; echo $?'"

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

前置条件：package.json 与 node_modules 都存在（先调用 install_dependencies）。
启动失败时返回 /tmp/next.log 的日志尾部，按日志修复后重试。"""


def _tail(text: str, limit: int = _TAIL_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "…" + text[-limit:]


def _has_package_json(sandbox: Sandbox) -> bool:
    """项目是否已经初始化。异常一律当没有，交给模型看到提示后自己处理。"""
    commands = sandbox.commands
    if commands is None:
        return False
    try:
        return (commands.run(_HAS_PACKAGE_JSON).stdout or "").strip() == "0"
    except Exception:
        return False


async def _install(session_id: str, sandbox: Sandbox) -> str:
    if not await asyncio.to_thread(_has_package_json, sandbox):
        return (
            "错误：/workspace 下没有 package.json。请先用 codegen init 建项目，"
            "再调用 install_dependencies。"
        )

    publish_setup(session_id, "dependencies", "running")
    try:
        # Sandbox 的 commands 是可选属性，SandboxLike 是工具层的结构协议；
        # 这里句柄来自已就绪的沙箱，命令接口必然存在（缺失时 run_shell_raw 会报错）。
        stdout, stderr, exit_code = await asyncio.to_thread(
            run_shell_raw, cast(SandboxLike, sandbox), INSTALL_COMMAND, INSTALL_TIMEOUT
        )
    except SandboxToolError as exc:
        publish_setup(session_id, "dependencies", "failed", str(exc))
        return f"错误：{exc}"
    except Exception as exc:  # noqa: BLE001 - 工具不许把异常冒泡给图（见 _common.safe_call）
        detail = f"{type(exc).__name__}: {exc}"
        publish_setup(session_id, "dependencies", "failed", detail)
        return f"错误：{detail}"

    if exit_code != 0:
        detail = _tail(stderr or stdout) or "（无输出）"
        publish_setup(session_id, "dependencies", "failed", detail)
        return (
            f"依赖安装失败（exit code: {exit_code}）。请按输出修复后重试。\n"
            f"{truncate(detail, MAX_OUTPUT_CHARS)}"
        )

    publish_setup(session_id, "dependencies", "success", _tail(stdout))
    return f"依赖安装完成。\n{truncate(_tail(stdout))}"


async def _start(session_id: str, sandbox: Sandbox) -> str:
    url = sandbox_url(sandbox)

    # 已经在跑是常态：同一会话第二轮对话或模型重复调用。仍然走一遍
    # ensure_dev_server——它只做探测，但会把库里的预览状态补齐（沙箱刚恢复时
    # 库里可能还是旧值），前端才能拿到地址。
    if await asyncio.to_thread(dev_server_ready, sandbox):
        try:
            await ensure_dev_server(session_id, sandbox)
        except Exception as exc:  # noqa: BLE001 - 同上，异常转成事件 + 文本
            detail = f"{type(exc).__name__}: {exc}"
            publish_setup(session_id, "server", "failed", detail)
            return f"错误：{detail}"
        publish_setup(session_id, "server", "success")
        return f"开发服务器已在运行：{url}"

    if not await asyncio.to_thread(has_dependencies, sandbox):
        return (
            "错误：/workspace 下缺少 package.json 或 node_modules。"
            "请先建项目并调用 install_dependencies，再启动服务器。"
        )

    publish_setup(session_id, "server", "running")
    try:
        ready = await ensure_dev_server(session_id, sandbox)
    except Exception as exc:  # noqa: BLE001 - 同上，异常转成事件 + 文本
        detail = f"{type(exc).__name__}: {exc}"
        publish_setup(session_id, "server", "failed", detail)
        return f"错误：{detail}"

    if ready:
        publish_setup(session_id, "server", "success")
        return f"开发服务器已启动：{url}"

    log = await asyncio.to_thread(dev_server_log, sandbox)
    detail = _tail(log) or "（/tmp/next.log 无内容）"
    publish_setup(session_id, "server", "failed", detail)
    return (
        "开发服务器未在预期时间内就绪。请检查依赖是否装全、"
        "/workspace/package.json 的 dev 脚本是否可用，修复后重试。\n"
        f"日志尾部（/tmp/next.log）：\n{truncate(detail, MAX_OUTPUT_CHARS)}"
    )


def build_dev_server_tools(session_id: str, sandbox: Sandbox) -> list[BaseTool]:
    """产出装依赖、起服务器两个工具，绑定到当前会话与沙箱。

    session_id 用来推 WS 事件（devbox = 会话 id），sandbox 是已就绪的句柄——
    工具在 `code_agent` 里建，那时沙箱一定已经启动（`start_agent_run` 保证）。
    """

    @tool("install_dependencies", description=INSTALL_DESCRIPTION)
    async def install_dependencies() -> str:
        return await _install(session_id, sandbox)

    @tool("start_web_server", description=START_DESCRIPTION)
    async def start_web_server() -> str:
        return await _start(session_id, sandbox)

    return [install_dependencies, start_web_server]
