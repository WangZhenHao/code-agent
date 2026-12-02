"""流式 usage 归一的单元测试。

网关在每个流式 chunk 上都回传累计 `usage`，LangChain 聚合 chunk 时会对
`usage_metadata` 逐字段相加，单条消息被放大成 O(n²)。这里钉住归一化函数：
无论分块上报的是累计值、重复值还是只在末尾报一次，最终消息上的 usage 都只能是
一份「逐层取 max」的真实值。

跑法：uv run python -m unittest tests.agents.test_llm_usage
"""

from __future__ import annotations

import unittest
from collections.abc import AsyncIterator

from langchain_core.language_models.chat_models import (
    agenerate_from_stream,
    generate_from_stream,
)
from langchain_core.messages import AIMessageChunk
from langchain_core.messages.ai import UsageMetadata
from langchain_core.outputs import ChatGenerationChunk

from app.agents.llm.client import _adedupe_usage, _dedupe_usage


def _chunk(text: str = "", usage: UsageMetadata | None = None) -> ChatGenerationChunk:
    return ChatGenerationChunk(
        message=AIMessageChunk(content=text, usage_metadata=usage)
    )


class DedupeUsageTest(unittest.TestCase):
    def _final(self, *chunks: ChatGenerationChunk):
        result = generate_from_stream(_dedupe_usage(iter(chunks)))
        return result.generations[0].message

    def test_cumulative_usage_is_not_summed(self) -> None:
        msg = self._final(
            _chunk("a", {"input_tokens": 100, "output_tokens": 1, "total_tokens": 101}),
            _chunk("b", {"input_tokens": 100, "output_tokens": 2, "total_tokens": 102}),
            _chunk("c", {"input_tokens": 100, "output_tokens": 3, "total_tokens": 103}),
        )

        self.assertEqual(msg.content, "abc")
        self.assertEqual(
            msg.usage_metadata,
            {"input_tokens": 100, "output_tokens": 3, "total_tokens": 103},
        )

    def test_repeated_identical_usage_counted_once(self) -> None:
        usage: UsageMetadata = {
            "input_tokens": 50,
            "output_tokens": 5,
            "total_tokens": 55,
        }
        msg = self._final(_chunk("x", usage), _chunk("y", usage), _chunk("z", usage))

        self.assertEqual(msg.usage_metadata, usage)

    def test_nested_details_take_max(self) -> None:
        msg = self._final(
            _chunk(
                "a",
                {
                    "input_tokens": 100,
                    "output_tokens": 1,
                    "total_tokens": 101,
                    "input_token_details": {"cache_read": 20},
                },
            ),
            _chunk(
                "b",
                {
                    "input_tokens": 100,
                    "output_tokens": 2,
                    "total_tokens": 102,
                    "input_token_details": {"cache_read": 40},
                },
            ),
        )

        self.assertEqual(msg.usage_metadata["input_token_details"], {"cache_read": 40})

    def test_usage_only_final_chunk(self) -> None:
        msg = self._final(
            _chunk("done"),
            _chunk("", {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}),
        )

        self.assertEqual(
            msg.usage_metadata,
            {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        )

    def test_without_usage(self) -> None:
        msg = self._final(_chunk("a"), _chunk("b"))

        self.assertIsNone(msg.usage_metadata)


class ADedupeUsageTest(unittest.IsolatedAsyncioTestCase):
    def _chunks(self) -> AsyncIterator[ChatGenerationChunk]:
        async def gen() -> AsyncIterator[ChatGenerationChunk]:
            yield _chunk(
                "a", {"input_tokens": 10, "output_tokens": 1, "total_tokens": 11}
            )
            yield _chunk(
                "b", {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
            )

        return gen()

    async def test_async_cumulative_usage_is_not_summed(self) -> None:
        result = await agenerate_from_stream(_adedupe_usage(self._chunks()))
        msg = result.generations[0].message

        self.assertEqual(msg.content, "ab")
        self.assertEqual(
            msg.usage_metadata,
            {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        )


if __name__ == "__main__":
    unittest.main()
