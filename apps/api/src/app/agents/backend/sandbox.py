"""deepagents 沙箱后端：把会话所属的 k8s 沙箱接成 SandboxBackendProtocol。

deepagents 的 `BaseSandbox` 已经用 `execute` 实现了 ls/read/grep/glob，用
`upload_files/download_files` 实现 write/edit；子类只需要提供四个原语：
`execute`、`upload_files`、`download_files`、`id`。

底层是 `k8s_agent_sandbox` 的同步句柄（requests），因此这里保持同步实现：
deepagents 的异步包装（`aexecute` 等）默认走 `asyncio.to_thread`，在 async
图里不会阻塞事件循环。

路径视图：模型看到的是沙箱绝对路径，`/` 等价于 `/workspace`（文件 API 的根）。
`/workspace/src/a.py` 和 `/src/a.py` 都会落到同一个真实文件；`..` 与控制字符
沿用 `tools/_common.to_sandbox_path` 的拒绝规则。
"""

from __future__ import annotations

import logging

from deepagents.backends.protocol import (
    EditResult,
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
    WriteResult,
)
from deepagents.backends.sandbox import BaseSandbox

from app.agents.tools._common import (
    MAX_OUTPUT_CHARS,
    WORKSPACE,
    SandboxLike,
    SandboxToolError,
    run_shell_raw,
    to_sandbox_path,
)

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 300
MAX_TIMEOUT = 600


class K8sSandboxBackend(BaseSandbox):
    """把一个已就绪的沙箱句柄接入 deepagents 的文件/执行工具。"""

    def __init__(
        self,
        sandbox: SandboxLike,
        sandbox_id: str,
        *,
        default_timeout: int = DEFAULT_TIMEOUT,
    ) -> None:
        self._sandbox = sandbox
        self._sandbox_id = sandbox_id
        self._default_timeout = default_timeout

    @property
    def id(self) -> str:
        return self._sandbox_id

    # ------------------------------------------------------------------
    # 四个原语
    # ------------------------------------------------------------------

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """在沙箱的 /workspace 下执行命令（完整 shell 语法）。"""
        timeout = self._resolve_timeout(timeout)
        try:
            stdout, stderr, exit_code = run_shell_raw(
                self._sandbox, command, timeout=timeout
            )
        except SandboxToolError as exc:
            # execute 没有 error 字段，把基础设施错误当成一次失败命令交回模型。
            return ExecuteResponse(output=f"错误：{exc}", exit_code=-1)

        output = "\n".join(part for part in (stdout.rstrip(), stderr.rstrip()) if part)
        dropped = len(output) - MAX_OUTPUT_CHARS
        truncated = dropped > 0
        if truncated:
            output = (
                f"{output[:MAX_OUTPUT_CHARS]}\n\n"
                f"... [输出被截断，省略 {dropped} 字符。请缩小范围后重试]"
            )
        return ExecuteResponse(output=output, exit_code=exit_code, truncated=truncated)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        results: list[FileUploadResponse] = []
        for path, content in files:
            try:
                self._sandbox.files.write(self._relative(path), content)
            except Exception as exc:  # noqa: BLE001 - 单文件失败不拖垮整批
                results.append(
                    FileUploadResponse(path=path, error=self._upload_error(exc))
                )
            else:
                results.append(FileUploadResponse(path=path))
        return results

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        results: list[FileDownloadResponse] = []
        for path in paths:
            try:
                content = self._sandbox.files.read(self._relative(path))
            except Exception as exc:  # noqa: BLE001
                results.append(
                    FileDownloadResponse(path=path, error=self._download_error(exc))
                )
            else:
                results.append(FileDownloadResponse(path=path, content=content))
        return results

    # ------------------------------------------------------------------
    # 路径归一：让 BaseSandbox 的内置实现统一处理 /workspace 绝对路径
    # ------------------------------------------------------------------

    def _absolute(self, path: str | None) -> str:
        if not path:
            return WORKSPACE
        p = path.strip().replace("\\", "/")
        if p == WORKSPACE or p.startswith(WORKSPACE + "/"):
            return p
        if p.startswith("/"):
            return WORKSPACE if p == "/" else WORKSPACE + p
        return f"{WORKSPACE}/{p}"

    def _relative(self, path: str) -> str:
        return to_sandbox_path(self._absolute(path))

    def ls(self, path: str):
        return super().ls(self._absolute(path))

    def read(self, file_path: str, offset: int = 0, limit: int = 2000):
        return super().read(self._absolute(file_path), offset=offset, limit=limit)

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
    ):
        return super().grep(
            pattern,
            path=self._absolute(path) if path else None,
            glob=glob,
            max_count=max_count,
        )

    def glob(self, pattern: str, path: str | None = None):
        return super().glob(pattern, path=self._absolute(path) if path else None)

    def write(self, file_path: str, content: str) -> WriteResult:
        # 不走 BaseSandbox.write：它会先用 execute 跑一遍 mkdir preflight，而沙箱的
        # /upload 服务端本来就会建父目录，这一趟是多余的。
        path = self._absolute(file_path)
        response = self.upload_files([(path, content.encode("utf-8"))])[0]
        if response.error:
            return WriteResult(error=f"写入 {path} 失败：{response.error}")
        return WriteResult(path=path)

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        """读-替换-写回，语义与自研 edit_file 一致。

        BaseSandbox 的内联实现是把路径 base64 编码后交给 execute 里的 Python
        脚本，这里直接用文件 API，少一次 shell 往返，也便于离线测试。
        """
        if not old_string:
            return EditResult(error="old_string 不能为空；要整体覆盖请用 write_file")
        path = self._absolute(file_path)
        try:
            raw = self._sandbox.files.read(self._relative(path))
        except Exception as exc:  # noqa: BLE001
            return EditResult(error=f"读取 {path} 失败：{exc}")

        if b"\x00" in raw[:8192]:
            return EditResult(error=f"{path} 像是二进制文件，无法用字符串替换编辑。")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            return EditResult(error=f"{path} 不是 UTF-8 文本，拒绝编辑以免损坏文件。")

        count = content.count(old_string)
        if count == 0:
            return EditResult(
                error=f"在 {path} 中找不到 old_string；缩进和换行需要完全一致。"
            )
        if count > 1 and not replace_all:
            return EditResult(
                error=(
                    f"old_string 在 {path} 中出现了 {count} 次，无法确定改哪一处。"
                    "请扩大上下文使其唯一，或设置 replace_all=true。"
                )
            )

        updated = content.replace(old_string, new_string)
        response = self.upload_files([(path, updated.encode("utf-8"))])[0]
        if response.error:
            return EditResult(error=f"写回 {path} 失败：{response.error}")
        return EditResult(path=path, occurrences=count if replace_all else 1)

    def delete(self, file_path: str):
        return super().delete(self._absolute(file_path))

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------

    def _resolve_timeout(self, timeout: int | None) -> int:
        if timeout is None or timeout <= 0:
            return self._default_timeout
        return min(int(timeout), MAX_TIMEOUT)

    @staticmethod
    def _upload_error(exc: BaseException) -> str:
        if isinstance(exc, (ValueError, SandboxToolError)):
            return "invalid_path"
        if "permission" in str(exc).lower():
            return "permission_denied"
        return f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _download_error(exc: BaseException) -> str:
        status = getattr(exc, "status_code", None)
        message = str(exc).lower()
        if isinstance(exc, (ValueError, SandboxToolError)):
            return "invalid_path"
        if status == 403 or "permission" in message or "access denied" in message:
            return "permission_denied"
        if "not a directory" in message or "is a directory" in message:
            return "is_directory"
        if (
            status == 404
            or isinstance(exc, FileNotFoundError)
            or "not found" in message
            or "no such file" in message
        ):
            return "file_not_found"
        return f"{type(exc).__name__}: {exc}"
