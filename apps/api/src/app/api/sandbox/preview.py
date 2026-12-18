"""沙箱内的预览服务：检查项目、装依赖、起 dev server、写库、推给前端。

前端通过 WS 请求 `web.sandbox_preview_start` 触发预览：

1. 请求侧（`request_preview_start`）只查库判断：dev server 已经在跑就直接返回
   running 快照；否则落 building、返回 building 快照，并把后续流程丢到后台任务
   `_run_preview_start`（不阻塞 WS，冷启动一次沙箱最长 180s）。
2. 后台任务：起沙箱 → 检查 `/workspace/package.json` → 没有项目则回到 idle →
   有项目则装依赖（推 `web.setup_status_changed` stage=dependencies）→ 起 dev
   server（推 stage=server 与 `web.server_status_changed`）。

agent 的 `install_dependencies` / `start_web_server` 工具复用同一套
`install_dependencies` / `start_web_server` 动作，靠按会话的锁避免两边同时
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

# 项目是否已初始化。和上面的区别：不要求 node_modules——WS 触发预览时项目可能
# 刚建好还没装依赖，这时应该自动去装。
HAS_PACKAGE_JSON_COMMAND = "sh -c 'test -f /workspace/package.json; echo $?'"

# 安装依赖。pnpm 是模板约定的包管理器（见 agent_prompt 与 codegen 模板）。首次安装
# 可能拉几百个包，默认 120s 不够，给 600s。
INSTALL_COMMAND = "sh -c 'cd /workspace && pnpm install'"
INSTALL_TIMEOUT = 600

# 沙箱刚 resume / 重建时，头几条 /execute 常被 router 打回 502：router 缓存的 Pod IP
# 还指向旧 Pod，或新 Pod 的 Service / DNS 还没就绪。SDK 收到 5xx 会清掉自己的 Pod IP
# 缓存，下一次请求重新解析即可成功，所以这里短暂重试几次，别把偶发 502 丢给模型。
# 超时不重试：/execute 超时并不代表命令被杀，重跑等于把 600s 的命令再来一遍。
_RUN_SHELL_ATTEMPTS = 5
_RUN_SHELL_RETRY_INTERVAL = 2.0

# 事件 message / 工具输出里只留末尾这么多字符：日志头部是版本信息，有价值的
# 报错基本在尾部，整段塞进事件既超长又没人看。
_TAIL_CHARS = 2000

# 首次编译通常十几秒，给足余量。
_PROBE_INTERVAL = 1.5
_PROBE_ATTEMPTS = 60

# 沙箱刚 resume 时命令接口可能还没真正可用：检查 package.json 失败时重试几次，
# 避免把「沙箱没就绪」误判成「没有项目」。
_PACKAGE_CHECK_INTERVAL = 1.5
_PACKAGE_CHECK_ATTEMPTS = 10

# 后台任务要留强引用：只被事件循环弱引用着的话可能中途被 GC，异常也会被静默吞掉。
_tasks: set[asyncio.Task] = set()

# WS 触发的「装依赖 + 起服务」任务，按 session_id 去重；_tasks 负责强引用。
_start_tasks: dict[str, asyncio.Task] = {}

# agent 工具与 WS 触发共用同一把锁：否则两边同时探测失败会各起一个 dev server，
# 后起的那个因端口占用直接失败。
_start_locks: dict[str, asyncio.Lock] = {}


def _tail(text: str, limit: int = _TAIL_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "…" + text[-limit:]


def _is_timeout_error(exc: BaseException) -> bool:
    """异常链上是否有超时。

    SDK 把底层 requests 异常包在 SandboxRequestError 里，顶层类型看不出原因，
    要顺着 __cause__ / __context__ 走到底。
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if "Timeout" in type(cur).__name__ or "timeout" in str(cur).lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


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


async def request_preview_start(row: Session) -> dict[str, Any]:
    """`web.sandbox_preview_start` 的请求侧逻辑：已在跑返回 running，否则起后台任务。

    `row` 是调用方 `resolve_devbox` 查出来的 Session 行（已完成归属校验）。
    后台任务按 session_id 去重：同一个会话重复触发不会重复装依赖/起服务。
    """
    if row.preview_status == PreviewStatus.running.value:
        return preview_params(row)

    # 已有后台任务在跑：直接回 building，不重复写库/推送。
    running = _start_tasks.get(row.id)
    if running is not None and not running.done():
        return preview_payload(PreviewStatus.building.value, None)

    # 保留已有的 preview_time：它标记「沙箱在跑」，building 阶段不该把它清掉。
    await persist_preview(row.id, PreviewStatus.building, None, row.preview_time)
    _publish(row.id, PreviewStatus.building, None)
    _schedule_preview_start(row.id)
    return preview_payload(PreviewStatus.building.value, None)


def _schedule_preview_start(session_id: str) -> None:
    """后台跑 `_run_preview_start`，按 session_id 去重。不 await、不抛异常。"""
    running = _start_tasks.get(session_id)
    if running is not None and not running.done():
        return
    task = asyncio.create_task(_run_preview_start(session_id))
    _start_tasks[session_id] = task
    _tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _tasks.discard(t)
        # 只有还是自己占着槽位时才清，避免清掉后起的新任务
        if _start_tasks.get(session_id) is t:
            _start_tasks.pop(session_id, None)

    task.add_done_callback(_done)


async def _run_preview_start(session_id: str) -> None:
    """后台：起沙箱 → 有项目就装依赖 + 起服务，全程推送进度。"""
    # 延迟 import：service 会拉进 k8s SDK，放在模块顶层会让 preview 的纯函数
    # （preview_payload 等）也背上这个依赖。
    from app.api.sandbox.service import start_sandbox

    try:
        sandbox = await start_sandbox(session_id)
    except Exception:
        logger.exception("沙箱启动失败 id=%s", session_id)
        await _fail_preview(session_id)
        return

    try:
        has_project = await asyncio.to_thread(_wait_package_json, sandbox)
        if has_project is None:
            # 重试后命令仍跑不通（沙箱刚恢复但还没就绪、隧道断了等）：落 failed，
            # 不能当成「没有项目」回到 idle，否则前端看不到任何失败提示。
            logger.warning("沙箱命令不可用，无法检查项目 id=%s", session_id)
            await _fail_preview(session_id)
            return
        if not has_project:
            # 还没建项目：回到 idle，不装依赖也不落 failed；等 agent 建好项目后
            # 前端再次请求 web.sandbox_preview_start 会重新走这里。
            await persist_preview(session_id, PreviewStatus.idle, None, None)
            _publish(session_id, PreviewStatus.idle, None)
            return

        installed, _ = await install_dependencies(session_id, sandbox)
        if not installed:
            await _fail_preview(session_id)
            return

        started, _ = await start_web_server(session_id, sandbox)
        if not started:
            await _fail_preview(session_id)
    except Exception:
        # 后台任务里的异常没有调用方接，只能记日志并落 failed，不能让任务静默死掉。
        logger.exception("预览启动失败 id=%s", session_id)
        await _fail_preview(session_id)


async def _fail_preview(session_id: str) -> None:
    await persist_preview(session_id, PreviewStatus.failed, None, None)
    _publish(session_id, PreviewStatus.failed, None)


async def install_dependencies(session_id: str, sandbox: Sandbox) -> tuple[bool, str]:
    """装 `/workspace` 的依赖并推送进度，返回 (是否成功, 文本)。

    WS 触发的后台流程与 agent 的 `install_dependencies` 工具共用；文本给模型看，
    事件给前端看。缺 package.json 时不算失败（返回 False 但不推事件）。
    """
    project = await asyncio.to_thread(_wait_package_json, sandbox)
    if project is None:
        detail = "沙箱命令接口暂不可用（已重试），请稍后再调用 install_dependencies。"
        publish_setup(session_id, "dependencies", "failed", detail)
        return False, f"错误：{detail}"
    if not project:
        return (
            False,
            "错误：/workspace 下没有 package.json。请先用 codegen init 建项目，"
            "再调用 install_dependencies。",
        )

    publish_setup(session_id, "dependencies", "running")
    try:
        stdout, stderr, exit_code = await asyncio.to_thread(
            _run_shell, sandbox, INSTALL_COMMAND, INSTALL_TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001 - 任何异常都要变成事件和文本，不许冒泡
        detail = f"{type(exc).__name__}: {exc}"
        publish_setup(session_id, "dependencies", "failed", detail)
        return False, f"错误：{detail}"

    if exit_code != 0:
        detail = _tail(stderr or stdout) or "（无输出）"
        publish_setup(session_id, "dependencies", "failed", detail)
        return (
            False,
            f"依赖安装失败（exit code: {exit_code}）。请按输出修复后重试。\n{detail}",
        )

    publish_setup(session_id, "dependencies", "success", _tail(stdout))
    return True, f"依赖安装完成。\n{_tail(stdout)}"


async def start_web_server(session_id: str, sandbox: Sandbox) -> tuple[bool, str]:
    """起 dev server 并等待就绪，返回 (是否就绪, 文本)，进度走事件推送。

    WS 触发的后台流程与 agent 的 `start_web_server` 工具共用。已在运行时只探测
    并补齐库状态，不重启。
    """
    url = sandbox_url(sandbox)

    # 已经在跑是常态：同一会话第二轮对话或模型重复调用。仍然走一遍
    # ensure_dev_server——它只做探测，但会把库里的预览状态补齐（沙箱刚恢复时
    # 库里可能还是旧值），前端才能拿到地址。
    if await asyncio.to_thread(dev_server_ready, sandbox):
        try:
            await ensure_dev_server(session_id, sandbox)
        except Exception as exc:  # noqa: BLE001 - 异常转成事件 + 文本
            detail = f"{type(exc).__name__}: {exc}"
            publish_setup(session_id, "server", "failed", detail)
            return False, f"错误：{detail}"
        publish_setup(session_id, "server", "success")
        return True, f"开发服务器已在运行：{url}（已确认页面可访问，HTTP 200）"

    if not await asyncio.to_thread(has_dependencies, sandbox):
        return (
            False,
            "错误：/workspace 下缺少 package.json 或 node_modules。"
            "请先建项目并调用 install_dependencies，再启动服务器。",
        )

    publish_setup(session_id, "server", "running")
    try:
        ready = await ensure_dev_server(session_id, sandbox)
    except Exception as exc:  # noqa: BLE001 - 同上
        detail = f"{type(exc).__name__}: {exc}"
        publish_setup(session_id, "server", "failed", detail)
        return False, f"错误：{detail}"

    if ready:
        publish_setup(session_id, "server", "success")
        return True, f"开发服务器已启动：{url}（已确认页面可访问，HTTP 200）"

    log = await asyncio.to_thread(dev_server_log, sandbox)
    detail = _tail(log) or "（/tmp/next.log 无内容）"
    publish_setup(session_id, "server", "failed", detail)
    return (
        False,
        "开发服务器未在预期时间内就绪。请检查依赖是否装全、"
        "/workspace/package.json 的 dev 脚本是否可用，修复后重试。\n"
        f"日志尾部（/tmp/next.log）：\n{detail}",
    )


def _run_shell(
    sandbox: Sandbox, command: str, timeout: int = 120
) -> tuple[str, str, int]:
    """同步跑一条沙箱命令，返回 (stdout, stderr, exit_code)。异常由调用方处理。

    对非超时的连接类异常重试几次（见 `_RUN_SHELL_ATTEMPTS`）：沙箱刚 resume 时
    的 502 是瞬态的，重试即可；最后一次仍失败则原样抛出。
    """
    commands = sandbox.commands
    if commands is None:
        raise RuntimeError("沙箱没有暴露 commands 接口，无法执行命令")
    for attempt in range(_RUN_SHELL_ATTEMPTS):
        try:
            result = commands.run(command, timeout=timeout)
            break
        except Exception as exc:  # noqa: BLE001 - 判断后要么重试要么原样抛出
            if _is_timeout_error(exc) or attempt + 1 >= _RUN_SHELL_ATTEMPTS:
                raise
            logger.warning(
                "沙箱命令失败，准备重试 attempt=%d/%d：%s",
                attempt + 1,
                _RUN_SHELL_ATTEMPTS,
                exc,
            )
            time.sleep(_RUN_SHELL_RETRY_INTERVAL)
    return (
        getattr(result, "stdout", "") or "",
        getattr(result, "stderr", "") or "",
        int(getattr(result, "exit_code", -1)),
    )


async def ensure_dev_server(session_id: str, sandbox: Sandbox) -> bool:
    """保证 dev server 可用：已就绪就同步状态，否则拉起并轮询。

    按会话加锁（见 `_start_locks`）；重复调用在锁内会先 probe，已在跑就不会重启。
    返回是否就绪，调用方据此决定事件。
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
    """推送 ``web.setup_status_changed``：准备环境的进度。

    和 `_publish` 一样是尽力而为——没人连着返回 0，序列化失败也不该影响流程。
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


def probe_package_json(sandbox: Sandbox) -> bool | None:
    """检查 `/workspace/package.json`：True 存在，False 确认不存在，None 命令执行失败。

    区分 False 和 None 很重要：刚 resume 的沙箱上 `commands.run` 可能失败，把它
    当成「没有项目」会让预览静默回到 idle；这种情况应重试或落 failed。
    """
    commands = sandbox.commands
    if commands is None:
        return None
    try:
        stdout = (commands.run(HAS_PACKAGE_JSON_COMMAND).stdout or "").strip()
    except Exception:
        return None
    if stdout == "0":
        return True
    if stdout == "1":
        return False
    return None


def _wait_package_json(sandbox: Sandbox) -> bool | None:
    """`probe_package_json` 带重试：命令失败（None）时等一会儿再试。"""
    for i in range(_PACKAGE_CHECK_ATTEMPTS):
        state = probe_package_json(sandbox)
        if state is not None:
            return state
        if i + 1 < _PACKAGE_CHECK_ATTEMPTS:
            time.sleep(_PACKAGE_CHECK_INTERVAL)
    return None


def has_package_json(sandbox: Sandbox) -> bool:
    """`/workspace` 里已有项目（package.json）。异常/不存在一律 False。"""
    return probe_package_json(sandbox) is True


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
