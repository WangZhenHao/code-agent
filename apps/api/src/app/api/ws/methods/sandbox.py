"""`web.sandbox_preview_start` / `web.preview_heartbeat`：启动预览与续期。

两个方法都只做「查库 + 起后台任务」，不在请求里等 k8s：冷启动一次沙箱最长
180s，挂在请求上会把 WS 调用方卡死。启动后的状态变化仍由
`web.server_status_changed` 推送，所以这里的应答是「发起前/发起时」的快照。

`web.sandbox_preview_start` 已在运行就直接返回 running 快照；否则落 building、
返回 building 快照，后台按「有项目 → 装依赖 → 起 dev server」执行并推送
`web.setup_status_changed` / `web.server_status_changed`。
心跳只把 `preview_time` 刷成当前时刻，沙箱已被回收就返回 `extended=false`，不复活。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from app.api.ws.core.registry import rpc_method

if TYPE_CHECKING:
    from app.api.ws.core.connection import ConnectionContext


class _NoParams(BaseModel):
    """两个方法暂时都不接受参数。留着模型而不是 `params_model=None`，将来加
    字段时校验直接生效。"""

    model_config = ConfigDict(extra="forbid")


class SandboxStatusResult(BaseModel):
    """预览状态快照。字段集与 `preview_payload` 一致，前端只认一套形状。"""

    status: str
    preview_url: str | None = None
    preview_enabled: bool = False


class PreviewHeartbeatResult(BaseModel):
    """续期结果。只回「续没续上」，状态变化走推送，不再重复一份快照。

    `extended=false` 表示沙箱已经不在跑了（preview_time 为 NULL），前端据此
    决定要不要重新发一次 `web.sandbox_preview_start`。
    """

    session_id: str
    extended: bool = False


@rpc_method(
    "web.sandbox_preview_start",
    params_model=_NoParams,
    result_model=SandboxStatusResult,
)
async def sandbox_preview_start(
    ctx: ConnectionContext, params: _NoParams
) -> SandboxStatusResult:
    # 延迟 import：sandbox 包会拉进 k8s SDK / DB / hub 一整串，注册表本身
    # 只依赖 registry（同 web.preview_status 的理由）。
    from app.api.sandbox.preview import request_preview_start, resolve_devbox

    row = await resolve_devbox(ctx.session_id, ctx.user.id)
    return SandboxStatusResult(**await request_preview_start(row))


@rpc_method(
    "web.preview_heartbeat", params_model=_NoParams, result_model=PreviewHeartbeatResult
)
async def preview_heartbeat(
    ctx: ConnectionContext, params: _NoParams
) -> PreviewHeartbeatResult:
    from app.api.sandbox.preview import resolve_devbox, touch_preview

    # 行数据用不上，但这次查询就是归属校验（不属于你的 devbox 直接 4404）。
    await resolve_devbox(ctx.session_id, ctx.user.id)
    extended = await touch_preview(ctx.session_id)
    return PreviewHeartbeatResult(session_id=ctx.session_id, extended=extended)
