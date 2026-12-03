"""K8sSandboxBackend 的离线测试：假沙箱 + 临时目录，不需要集群。

FakeSandbox 来自 tools 测试，它复刻官方 python-runtime 的 `/execute` 行为
（shlex.split 后直接 exec）。deepagents 的 `BaseSandbox` 会把路径 base64 后嵌进
`python3 -c` 脚本，所以这里包一层命令改写：把脚本里 base64 的 `/workspace`
换成临时目录，再把输出里的临时目录换回 `/workspace`，模拟生产里的真实路径。
"""

from __future__ import annotations

import base64
import re
import shlex
import subprocess
import tempfile
import unittest

from app.agents.backend import K8sSandboxBackend
from app.agents.tools._common import MAX_OUTPUT_CHARS
from tests.agents.tools.test_tools import ExecResult, FakeSandbox

_B64 = re.compile(r"[A-Za-z0-9+/]{8,}={0,2}")


class WorkspaceCommands:
    """把 /workspace 重定向到临时目录，并在输出里伪装回 /workspace。"""

    def __init__(self, base: str) -> None:
        self.base = base

    def _rewrite_b64(self, match: re.Match[str]) -> str:
        try:
            decoded = base64.b64decode(match.group(0), validate=True).decode("utf-8")
        except Exception:  # noqa: BLE001 - 不是 base64 文本就原样保留
            return match.group(0)
        if not decoded.startswith("/workspace"):
            return match.group(0)
        rewritten = decoded.replace("/workspace", self.base, 1)
        return base64.b64encode(rewritten.encode("utf-8")).decode("ascii")

    def run(self, command: str, timeout: int = 60) -> ExecResult:
        command = _B64.sub(self._rewrite_b64, command)
        command = command.replace("/workspace", self.base)
        try:
            done = subprocess.run(
                shlex.split(command), capture_output=True, text=True, timeout=timeout
            )
        except subprocess.TimeoutExpired:
            return ExecResult("", "timeout", 124)
        except FileNotFoundError as exc:
            return ExecResult("", str(exc), 127)
        return ExecResult(
            done.stdout.replace(self.base, "/workspace"),
            done.stderr.replace(self.base, "/workspace"),
            done.returncode,
        )


class SandboxBackendTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name
        sandbox = FakeSandbox(self.base)
        sandbox.commands = WorkspaceCommands(self.base)
        self.backend = K8sSandboxBackend(sandbox, "session-test")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_id(self) -> None:
        self.assertEqual(self.backend.id, "session-test")

    def test_execute(self) -> None:
        response = self.backend.execute("echo hi && pwd")
        self.assertEqual(response.exit_code, 0)
        self.assertIn("hi", response.output)
        self.assertFalse(response.truncated)

    def test_execute_truncates_long_output(self) -> None:
        response = self.backend.execute(
            f"python3 -c \"print('x' * {MAX_OUTPUT_CHARS + 100})\""
        )
        self.assertEqual(response.exit_code, 0)
        self.assertTrue(response.truncated)
        self.assertIn("输出被截断", response.output)

    def test_write_read_roundtrip_across_path_views(self) -> None:
        write = self.backend.write("/src/a.py", "print('hello')\n")
        self.assertIsNone(write.error)

        by_short = self.backend.read("/src/a.py")
        by_workspace = self.backend.read("/workspace/src/a.py")
        self.assertEqual(by_short.file_data["content"], "print('hello')")
        self.assertEqual(by_workspace.file_data["content"], "print('hello')")

    def test_ls_and_glob(self) -> None:
        self.backend.write("/src/a.py", "x\n")
        self.backend.write("/src/nested/b.py", "y\n")

        listing = self.backend.ls("/src")
        self.assertIsNone(listing.error)
        self.assertEqual(
            [entry["path"].rsplit("/", 1)[-1] for entry in listing.entries],
            ["a.py", "nested"],
        )

        matches = self.backend.glob("**/*.py", path="/")
        self.assertIsNone(matches.error)
        self.assertEqual(
            sorted(m["path"] for m in matches.matches),
            ["/workspace/src/a.py", "/workspace/src/nested/b.py"],
        )

    def test_edit(self) -> None:
        self.backend.write("/src/a.py", "alpha\nbeta\n")
        result = self.backend.edit("/src/a.py", "beta", "gamma")
        self.assertIsNone(result.error)
        self.assertEqual(result.occurrences, 1)
        self.assertEqual(
            self.backend.read("/src/a.py").file_data["content"], "alpha\ngamma"
        )

    def test_edit_rejects_ambiguous_match(self) -> None:
        self.backend.write("/src/a.py", "x\nx\n")
        result = self.backend.edit("/src/a.py", "x", "y")
        self.assertIsNotNone(result.error)
        self.assertIn("出现了 2 次", result.error)

    def test_download_missing_file_returns_error(self) -> None:
        responses = self.backend.download_files(["/missing.py"])
        self.assertIsNone(responses[0].content)
        self.assertEqual(responses[0].error, "file_not_found")

    def test_upload_rejects_path_traversal(self) -> None:
        responses = self.backend.upload_files([("../evil", b"x")])
        self.assertEqual(responses[0].error, "invalid_path")


if __name__ == "__main__":
    unittest.main()
