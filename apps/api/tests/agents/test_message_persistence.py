"""落库前的瘦身：`messages.parts` 不该再存工具正文。

正文统一在 `tool_calls` 表里，前端按 `tool_call_id` 查。这里要钉住的是两个容易漏的副本：
ai 消息的 `tool_calls[]` 和 `content[]` 里的 tool_call 块是同一份 args 的两处存法，
只剥一处，另一处仍会把几十 KB 的源码写进 messages 表。

跑法：uv run python -m unittest tests.agents.test_message_persistence
"""

from __future__ import annotations

import unittest

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agents.message_persistence import (
    _part_for_storage,
    _round_parts,
    _sum_usage,
)

_CODE = "export default function RootLayout() { return null }\n" * 10


class PartForStorageTest(unittest.TestCase):
    def test_ai_message_tool_call_args_dropped_in_both_copies(self) -> None:
        msg = AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "call_1",
                    "name": "write_file",
                    "args": {
                        "content": _CODE,
                        "file_path": "/workspace/app/layout.tsx",
                    },
                },
                {
                    "id": "call_2",
                    "name": "edit_file",
                    "args": {
                        "old_string": _CODE,
                        "new_string": _CODE + "x",
                        "file_path": "/workspace/app/page.tsx",
                    },
                },
            ],
        )
        msg.content = [dict(call, type="tool_call") for call in msg.tool_calls]

        part = _part_for_storage(msg)
        data = part["data"]

        for call in data["tool_calls"]:
            self.assertNotIn("content", call["args"])
            self.assertNotIn("old_string", call["args"])
            self.assertNotIn("new_string", call["args"])
            self.assertIn("file_path", call["args"])
        for block in data["content"]:
            self.assertNotIn("content", block["args"])
            self.assertNotIn("old_string", block["args"])
            self.assertNotIn("new_string", block["args"])
        self.assertNotIn(_CODE, str(part))

    def test_tool_message_keeps_only_ids(self) -> None:
        msg = ToolMessage(content=_CODE, tool_call_id="call_1", id="tool_1")

        data = _part_for_storage(msg)["data"]

        self.assertEqual(
            data, {"type": "tool", "id": "tool_1", "tool_call_id": "call_1"}
        )


class RoundPartsTest(unittest.TestCase):
    def test_usage_part_carries_token_and_duration(self) -> None:
        parts, token = _round_parts(
            [
                AIMessage(
                    content="done",
                    usage_metadata={
                        "input_tokens": 1000,
                        "output_tokens": 100,
                        "total_tokens": 1100,
                        "input_token_details": {"cache_read": 800},
                    },
                )
            ],
            1234,
        )
        assert token is not None
        # usage 作为最后一项落库，带上本轮 duration，前端只认这一项。
        self.assertEqual(parts[-1]["type"], "usage")
        self.assertEqual(parts[-1]["data"], {**token, "duration": 1234})
        self.assertEqual(token["total_tokens"], 1100)

    def test_no_usage_part_when_no_usage(self) -> None:
        parts, token = _round_parts([HumanMessage(content="hi")], 500)
        self.assertIsNone(token)
        self.assertFalse(any(part.get("type") == "usage" for part in parts))


class SumUsageTest(unittest.TestCase):
    def test_sums_ai_usage_and_ignores_other_roles(self) -> None:
        round_messages = [
            HumanMessage(content="hi"),
            AIMessage(
                content="",
                usage_metadata={
                    "input_tokens": 1000,
                    "output_tokens": 100,
                    "total_tokens": 1100,
                    "input_token_details": {"cache_read": 800},
                },
            ),
            ToolMessage(content="ok", tool_call_id="call_1"),
            AIMessage(
                content="done",
                usage_metadata={
                    "input_tokens": 2000,
                    "output_tokens": 200,
                    "total_tokens": 2200,
                    "input_token_details": {"cache_read": 1500},
                },
            ),
            AIMessage(content="no usage"),
        ]

        self.assertEqual(
            _sum_usage(round_messages),
            {
                "input_tokens": 3000,
                "output_tokens": 300,
                "total_tokens": 3300,
                "cache_read_tokens": 2300,
                "llm_calls": 2,
            },
        )

    def test_none_when_no_usage(self) -> None:
        self.assertIsNone(_sum_usage([]))
        self.assertIsNone(_sum_usage([HumanMessage(content="hi")]))


if __name__ == "__main__":
    unittest.main()
