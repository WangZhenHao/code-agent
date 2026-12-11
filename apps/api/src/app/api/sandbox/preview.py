"""沙箱内的预览服务：探测 / 兜底拉起 dev server、写库、推给前端。

开发服务器由 agent 通过 `install_dependencies` / `start_web_server` 工具主动拉起
（见 `agents/tools/dev_server.py`）。本模块负责两件事：

1. **探测与兜底**：每次 agent run 开始时 `start_preview` 在后台跑一遍——服务已在
   跑就同步状态；`/workspace` 里有 `node_modules` 但服务没起来（典型是沙箱被
   sweeper 暂停后恢复，PVC 里的依赖还在）就兜底拉起一次；项目还没建好则保持
   idle，不再像以前那样每次都落一个 failed。
2. **状态出口**：写 `sessions.preview_*` 并推 `web.server_status_changed`。
   agent 工具与本模块共用 `ensure_dev_server`，靠同一把按会话的锁避免两边同时
   探测失败、各起一个 dev server 抢 3000。

就绪的判据仍是 `localhost:3000` 返回 200，而不是「命令跑完了」。

另外承载 WS 层「读预览状态」的两个纯函数：`resolve_devbox`（归属校验）与
`preview_params`（Session 行 → 预览对象）。放这里是因为它们和推送共用同一份
形状定义，拆开会两边字段漂移。注意这带来一条反向依赖：本模块 import
`ws.core.auth` 取领域异常——`ws.core.auth` 不 import sandbox，不成环。
"""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any, Literal

from k8s_agent_sandbox.sandbox import Sandbox
from sqlalchemy import func, select, update

from app.api.sandbox.client import sandbox_url
from app.api.sandbox.service import persist_preview
from app.api.ws.core import events
from app.api.ws.core.auth import CLOSE_NOT_FOUND, WsAuthError
from app.api.ws.schemas import (
    PreviewStatusResult,
    ServerStatusChangedParams,
    SetupStatusChangedParams,
)
from app.db.models.session import PreviewStatus, Session, SessionStatus
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

# 沙箱内 Next dev server 的端口（与 deploy/api/sandbox-ingress 的 X-Sandbox-Port 一致）。
DEV_PORT = 3000

# 后台起 dev server。运行时 /execute 用 shlex.split 不经 shell，所以显式 `sh -c`，
# 末尾 `&` 让 shell 立刻返回、不阻塞到超时。每次起 run 都跑一遍是幂等的（nohup
# 重启），保证沙箱被回收重建后预览仍然可用。
PREVIEW_COMMAND = (
    "sh -c 'cd /workspace && nohup pnpm run dev --port 3000 > /tmp/next.log 2>&1 &'"
)

# -L 跟随重定向：项目模板的首页可能直接 redirect（比如 / → /chat），根路径回 307
# 并不代表没起来。跟随后的最终状态码才是判据；重定向成环由 curl 报错，同样算未就绪。
PROBE_COMMAND = (
    f"sh -c 'curl -sL -o /dev/null -w %{{http_code}} localhost:{DEV_PORT}/ 2>/dev/null'"
)

# 是否已经可以兜底启动：有项目、且依赖装过。两者缺一都说明 agent 还没走到启动
# 这一步，此时自动拉起只会白跑并落一个 failed。
HAS_DEPS_COMMAND = (
    "sh -c 'test -f /workspace/package.json && test -d /workspace/node_modules; "
    "echo $?'"
)

# 首次编译通常十几秒，给足余量。
_PROBE_INTERVAL = 1.5
_PROBE_ATTEMPTS = 60

# 后台任务要留强引用：只被事件循环弱引用着的话可能中途被 GC，异常也会被静默吞掉。
_tasks: set[asyncio.Task] = set()

# WS 触发的「启沙箱 + 起预览」任务，按 session_id 去重；_tasks 负责强引用。
_ensure_tasks: dict[str, asyncio.Task] = {}

# agent 工具与 run 开头的兜底共用同一把锁：否则两边同时探测失败会各起一个
# dev server，后起的那个因端口占用直接失败。
_start_locks: dict[str, asyncio.Lock] = {}


def preview_payload(status: str, preview_url: str | None) -> dict[str, Any]:
    """预览对象的对外形状。推送和 `web.preview_status` 应答共用这一份定义。"""
    return {
        "status": status,
        "preview_url": preview_url,
        # 由 status 推导，不是独立数据：running 才算开了预览
        "preview_enabled": status == PreviewStatus.running.value,
    }


async def resolve_devbox(session_id: str, user_id: int) -> Session:
    """确认会话存在、未删除、且归当前用户。

    三种失败共用 4404（对齐 HTTP 层「归属错一律 404」）：区分开等于告诉攻击者
    「这个 id 存在，只是不是你的」。
    """
    async with SessionLocal() as session:
        row = await session.scalar(
            select(Session).where(
                Session.id == session_id,
                Session.user_id == user_id,
                Session.status != SessionStatus.delete,
            )
        )
    if row is None:
        raise WsAuthError(CLOSE_NOT_FOUND, "devbox 不存在")
    return row


def preview_params(row: Session) -> dict[str, Any]:
    """Session 行 → 预览对象。形状与推送共用 `preview_payload`，避免两边字段漂移。"""
    return preview_payload(
        row.preview_status or PreviewStatus.idle.value, row.preview_url
    )


async def touch_preview(session_id: str) -> bool:
    """把 preview_time 刷成当前时刻，用来续期；沙箱不在跑时不动。

    不加 preview_status 条件、只认 preview_time IS NOT NULL：它是「有一个在跑的
    沙箱」的唯一标记（见 Session.preview_time 的注释）。回收器只看这一列，续期
    也只改这一列，两边口径一致。返回是否真的刷新了——已经停了就返回 False，
    调用方据此知道续期没生效。
    """
    async with SessionLocal() as session:
        # 用 RETURNING 而不是 rowcount 判断是否命中：mypy 认为 execute() 返回的是
        # Result，不带 rowcount；RETURNING 同时给出「更新了哪一行」的确定结果。
        result = await session.execute(
            update(Session)
            .where(Session.id == session_id, Session.preview_time.is_not(None))
            .values(preview_time=func.now())
            .returning(Session.id)
        )
        await session.commit()
    return result.first() is not None


def start_preview(session_id: str, sandbox: Sandbox) -> None:
    """后台保证预览可用，并推送最终状态。不 await、不抛异常。"""
    task = asyncio.create_task(_ensure(session_id, sandbox))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def ensure_sandbox_and_preview(session_id: str) -> None:
    """后台拉起沙箱 + 预览。WS 只有 session_id，拿不到句柄时走这里。

    和 `start_preview` 一样不 await、不抛异常。按 session_id 去重：同一会话已有
    任务在跑就不再起——`start_sandbox` 自己有锁，但重复任务会让第二次调用白等
    create/resume 的超时窗口，再白跑一遍 probe。
    """
    running = _ensure_tasks.get(session_id)
    if running is not None and not running.done():
        return
    task = asyncio.create_task(_start_sandbox_then_preview(session_id))
    _ensure_tasks[session_id] = task
    _tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _tasks.discard(t)
        # 只有还是自己占着槽位时才清，避免清掉后起的新任务
        if _ensure_tasks.get(session_id) is t:
            _ensure_tasks.pop(session_id, None)

    task.add_done_callback(_done)


async def _start_sandbox_then_preview(session_id: str) -> None:
    # 延迟 import：service 会拉进 k8s SDK，放在模块顶层会让 preview 的纯函数
    # （preview_payload 等）也背上这个依赖。
    from app.api.sandbox.service import start_sandbox

    try:
        sandbox = await start_sandbox(session_id)
    except Exception:
        logger.exception("沙箱启动失败 id=%s", session_id)
        await persist_preview(session_id, PreviewStatus.failed, None, None)
        _publish(session_id, PreviewStatus.failed, None)
        return
    start_preview(session_id, sandbox)


async def _ensure(session_id: str, sandbox: Sandbox) -> None:
    """每个 run 开头跑一遍：同步状态，必要时兜底拉起。

    只有 `/workspace` 里已经有 package.json + node_modules 才动手。项目还没建、
    依赖还没装时 agent 会自己调工具，这里保持 idle——以前无条件尝试启动，空目录
    的会话每次发消息都落一个 failed，前端一进来就是错误态。
    """
    try:
        if not await asyncio.to_thread(has_dependencies, sandbox):
            return
        await ensure_dev_server(session_id, sandbox)
    except Exception:
        # 后台任务里的异常没有调用方接，只能记日志，不能让任务静默死掉。
        logger.exception("预览启动失败 id=%s", session_id)


async def ensure_dev_server(session_id: str, sandbox: Sandbox) -> bool:
    """保证 dev server 可用：已就绪就同步状态，否则拉起并轮询。

    agent 的 `start_web_server` 工具与 run 开头的兜底都走这里，所以按会话加锁
    （见 `_start_locks`）；重复调用在锁内会先 probe，已在跑就不会重启。
    返回是否就绪，调用方据此决定工具结果与事件。
    """
    lock = _start_locks.setdefault(session_id, asyncio.Lock())
    async with lock:
        url = sandbox_url(sandbox)
        if await asyncio.to_thread(_probe, sandbox):
            # 状态没变（库里已是同一 URL 的 running）就不重复写库 + 推送，
            # 否则前端会因为同一条推送无谓地闪一下。
            current_status, current_url = await _current_preview(session_id)
            if current_status == PreviewStatus.running.value and current_url == url:
                return True
            await persist_preview(
                session_id, PreviewStatus.running, url, datetime.now(UTC)
            )
            _publish(session_id, PreviewStatus.running, url)
            return True

        await persist_preview(session_id, PreviewStatus.building, None, None)
        ready = await asyncio.to_thread(start_and_wait, sandbox)
        status = PreviewStatus.running if ready else PreviewStatus.failed
        if not ready:
            logger.warning(
                "预览未在预期时间内就绪 id=%s，看看沙箱内 /tmp/next.log", session_id
            )
        await persist_preview(session_id, status, url, datetime.now(UTC))
        _publish(session_id, status, url)
        return ready


async def _current_preview(session_id: str) -> tuple[str | None, str | None]:
    """读库里当前的 (preview_status, preview_url)，用来判断是否已经推送过。"""
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(Session.preview_status, Session.preview_url).where(
                    Session.id == session_id
                )
            )
        ).first()
    return (row[0], row[1]) if row else (None, None)


def _publish(session_id: str, status: PreviewStatus, url: str | None) -> None:
    try:
        events.publish(
            session_id,
            events.SERVER_STATUS_CHANGED,
            ServerStatusChangedParams(
                preview=PreviewStatusResult(**preview_payload(status.value, url))
            ),
        )
    except Exception:
        # 推送是尽力而为：没人连着返回 0，序列化失败也只影响显示。
        logger.warning("预览状态推送失败 id=%s", session_id, exc_info=True)


def publish_setup(
    session_id: str,
    stage: Literal["dependencies", "server"],
    status: Literal["running", "success", "failed"],
    message: str | None = None,
) -> None:
    """推送 ``web.setup_status_changed``：agent 准备环境的进度。

    和 `_publish` 一样是尽力而为——没人连着返回 0，序列化失败也不该影响工具本身。
    """
    try:
        events.publish(
            session_id,
            events.SETUP_STATUS_CHANGED,
            SetupStatusChangedParams(stage=stage, status=status, message=message),
        )
    except Exception:
        logger.warning(
            "准备进度推送失败 id=%s stage=%s", session_id, stage, exc_info=True
        )


def _probe(sandbox: Sandbox) -> bool:
    """同步探测：dev server 已经在应答。任何异常都当没就绪。"""
    commands = sandbox.commands
    if commands is None:
        return False
    try:
        stdout = commands.run(PROBE_COMMAND).stdout or ""
        return stdout.strip() == "200"
    except Exception:
        return False


def dev_server_ready(sandbox: Sandbox) -> bool:
    """`_probe` 的公开名，给 agent 工具判断「是否已经在跑」。"""
    return _probe(sandbox)


def has_dependencies(sandbox: Sandbox) -> bool:
    """`/workspace` 里已有项目且装过依赖。异常/未装一律 False。"""
    commands = sandbox.commands
    if commands is None:
        return False
    try:
        stdout = commands.run(HAS_DEPS_COMMAND).stdout or ""
        return stdout.strip() == "0"
    except Exception:
        return False


def dev_server_log(sandbox: Sandbox, lines: int = 40) -> str:
    """dev server 的日志尾部，失败时作为事件 message / 工具输出。"""
    commands = sandbox.commands
    if commands is None:
        return ""
    try:
        stdout = commands.run(
            f"sh -c 'tail -n {int(lines)} /tmp/next.log 2>/dev/null'"
        ).stdout
        return (stdout or "").strip()
    except Exception:
        return ""


def start_and_wait(sandbox: Sandbox) -> bool:
    """同步：拉起 dev server 并轮询就绪。整体在 to_thread 里跑，不占事件循环。"""
    commands = sandbox.commands
    if commands is None:
        raise RuntimeError("沙箱没有暴露 commands 接口，无法启动预览服务")
    commands.run(PREVIEW_COMMAND)
    for _ in range(_PROBE_ATTEMPTS):
        if _probe(sandbox):
            return True
        time.sleep(_PROBE_INTERVAL)
    return False
