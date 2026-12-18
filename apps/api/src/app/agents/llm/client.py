"""模型客户端。

集中在这里创建，便于统一控制超时、重试和用量统计。
"""

from collections.abc import AsyncIterator, Iterator
from functools import lru_cache
from typing import Any, cast

from langchain_anthropic import ChatAnthropic
from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.messages.ai import UsageMetadata
from langchain_core.outputs import ChatGenerationChunk
from langchain_deepseek import ChatDeepSeek
from langchain_moonshot import ChatMoonshot
from langchain_openai import ChatOpenAI

from app.settings import settings

TIMEOUT_OUT = 120  # 秒，客户端请求超时阈值。

# lru_cache 是 Python 标准库 functools 里的装饰器，作用是把函数的返回值按参数缓存起来——同样的参数再调一次，直接把上次的结果返回，不再执行函数体。

# 这个单独的 * 是参数分隔符，它本身不是参数，作用是把后面的参数标记成"只能按关键字传，不能按位置传"。
# get_model("claude-sonnet-5", 0.5)              # ❌ TypeError
# get_model("claude-sonnet-5", temperature=0.5)  # ✅
# get_model(temperature=0.5)                     # ✅


# 模型名前缀 → 官方 LangChain 集成包，决定 get_model 走哪个分支构造客户端。
# glm/qwen 走 openai 协议没错，但关闭 thinking 用的字段形状跟纯 openai（gpt/o1/o3）
# 不一样，所以单独分出 provider 名字，不能跟 openai 混在一起处理。
# 认不出的统一按 openai 协议处理。
_PROVIDER_PREFIXES: tuple[tuple[str, str], ...] = (
    ("claude", "anthropic"),
    ("anthropic", "anthropic"),
    ("gpt", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("deepseek", "deepseek"),
    ("kimi", "moonshot"),
    ("moonshot", "moonshot"),
    ("glm", "glm"),
    ("qwen", "qwen"),
)


def _provider_for(name: str) -> str:
    lowered = name.lower()
    for prefix, provider in _PROVIDER_PREFIXES:
        if lowered.startswith(prefix):
            return provider
    return "openai"


def _max_usage(
    left: UsageMetadata | None, right: UsageMetadata | None
) -> UsageMetadata | None:
    """递归取两个 UsageMetadata 的逐字段最大值（含嵌套 details）。"""
    if left is None or right is None:
        return left or right
    left_dict = cast("dict[str, Any]", left)
    right_dict = cast("dict[str, Any]", right)
    merged: dict[str, Any] = {}
    for key in set(left_dict) | set(right_dict):
        a = left_dict.get(key)
        b = right_dict.get(key)
        if isinstance(a, dict) or isinstance(b, dict):
            merged[key] = _max_usage(a or None, b or None)
        else:
            merged[key] = max(a or 0, b or 0)
    return cast(UsageMetadata, merged)


def _take_usage(
    chunk: ChatGenerationChunk, latest: UsageMetadata | None
) -> UsageMetadata | None:
    """把 chunk 上的 usage 摘下来并入 latest，避免聚合时被相加。"""
    message = chunk.message
    if not isinstance(message, AIMessageChunk) or not message.usage_metadata:
        return latest
    latest = _max_usage(latest, message.usage_metadata)
    message.usage_metadata = None
    return latest


def _drop_empty_tool_call_fields(chunk: ChatGenerationChunk) -> None:
    """把 tool_call_chunk 上的空字符串 name/id 归一成 None。

    网关给 deepseek-v4.1-flash 的流式分块在**每一帧**都显式回传
    `"name": ""` / `"id": ""`（deepseek-v4-pro 是省略这两个字段），而
    LangChain 的 v3 内容块合并（`_merge_block_delta_into_store`）只跳过
    None，空串会把首帧读到的真实 name/id 覆盖掉：消息落到 state 里就成了
    「没有名字的工具调用」，ToolNode 报 `xxx is not a valid tool`。

    空 name/id 本来就没有语义（名字在首帧给全），统一置 None 后，v1 与 v3
    两条合并路径都退回「缺省即不改」的正确行为。对所有 provider 无害。
    """
    message = chunk.message
    if not isinstance(message, AIMessageChunk) or not message.tool_call_chunks:
        return
    for tool_call in message.tool_call_chunks:
        if tool_call.get("name") == "":
            tool_call["name"] = None
        if tool_call.get("id") == "":
            tool_call["id"] = None


def _dedupe_usage(
    chunks: Iterator[ChatGenerationChunk],
) -> Iterator[ChatGenerationChunk]:
    """把流式分块的 usage 收敛成一份，挂到最后一个 chunk 上。

    缓冲一个 chunk 而不是额外补一个空 chunk：SSE 消费方（v3 协议事件）不需要
    见到纯 usage 的额外事件，内容流也不会被多推一帧。
    """
    latest: UsageMetadata | None = None
    pending: ChatGenerationChunk | None = None
    for chunk in chunks:
        _drop_empty_tool_call_fields(chunk)
        latest = _take_usage(chunk, latest)
        if pending is not None:
            yield pending
        pending = chunk
    if pending is None:
        return
    if latest is not None and isinstance(pending.message, AIMessageChunk):
        pending.message.usage_metadata = latest
    yield pending


async def _adedupe_usage(
    chunks: AsyncIterator[ChatGenerationChunk],
) -> AsyncIterator[ChatGenerationChunk]:
    """`_dedupe_usage` 的异步版本。"""
    latest: UsageMetadata | None = None
    pending: ChatGenerationChunk | None = None
    async for chunk in chunks:
        _drop_empty_tool_call_fields(chunk)
        latest = _take_usage(chunk, latest)
        if pending is not None:
            yield pending
        pending = chunk
    if pending is None:
        return
    if latest is not None and isinstance(pending.message, AIMessageChunk):
        pending.message.usage_metadata = latest
    yield pending


class _StreamUsageDedupMixin(BaseChatModel):
    """修正流式 usage 被逐 chunk 累加的问题。

    网关（settings.api_url）在每个流式 chunk 上都回传**累计** usage，而 LangChain
    聚合 chunk 时会对 usage_metadata 逐字段相加，于是单条消息被放大成 O(n²)
    （真实几万 token 的一轮，存量数据里是几千万）。这里把分块的 usage 全部摘掉，
    只保留逐层 max 的那一份挂到末尾——聚合后就是最终真实值。

    对「每 chunk 重复上报相同值」「只在末尾报一次」的实现同样正确；将来网关修好也
    不会回归。非流式 `_generate` 没有聚合过程，不受影响。
    """

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        return _dedupe_usage(
            super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
        )

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        async for chunk in _adedupe_usage(
            super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
        ):
            yield chunk


class _UsageDedupChatDeepSeek(_StreamUsageDedupMixin, ChatDeepSeek):
    pass


class _UsageDedupChatOpenAI(_StreamUsageDedupMixin, ChatOpenAI):
    pass


class _UsageDedupChatMoonshot(_StreamUsageDedupMixin, ChatMoonshot):
    pass


@lru_cache(maxsize=8)
def get_model(name: str = "claude-sonnet-5") -> BaseChatModel:
    """按名字取一个 chat model，结果缓存复用。

    提供商只由模型名决定，对应各自的官方包：
    claude-* → langchain-anthropic，deepseek-* → langchain-deepseek，
    kimi/moonshot-* → langchain-moonshot，其余 → langchain-openai。
    连接参数统一取 settings（api_key / api_url）。
    """
    provider = _provider_for(name)
    if provider == "moonshot":
        return _UsageDedupChatMoonshot(
            model_name=name,
            api_key=settings.api_key,
            base_url=settings.api_url,
            timeout=TIMEOUT_OUT,
            thinking=False,
        )
    if provider == "deepseek":
        # ChatDeepSeek（继承 ChatOpenAI）没有专门的 thinking 字段，裸传
        # thinking kwarg 会被 build_extra 收进 model_kwargs、再整体展开成
        # kwargs 丢给 OpenAI SDK 的 create()，对方不认识直接报 TypeError。
        # 非 OpenAI 原生参数必须走 extra_body，才会被原样塞进请求体、不经过
        # SDK 签名校验。直接用 ChatDeepSeek 构造而不走 init_chat_model，
        # 这条分支的参数形状才看得明白。
        return _UsageDedupChatDeepSeek(
            model_name=name,
            api_key=settings.api_key,
            base_url=settings.api_url,
            timeout=TIMEOUT_OUT,
            extra_body={"thinking": {"type": "disabled"}},
        )
    if provider == "anthropic":
        # ChatAnthropic 有专门的 thinking 字段，直接传即可关闭。
        return ChatAnthropic(
            model=name,
            api_key=settings.api_key,
            base_url=settings.api_url,
            timeout=TIMEOUT_OUT,
            thinking={"type": "disabled"},
        )
    if provider == "glm":
        # 智谱 GLM（4.6 及以上）跟 deepseek 一样用 thinking 请求参数，形状也
        # 一样是 {"type": "disabled"}，走 extra_body 透传。注意 GLM-5.3 及以上
        # 的某些型号强制开思考，传 disabled 会报错，目前仓库没配到那些型号。
        return _UsageDedupChatOpenAI(
            model=name,
            api_key=settings.api_key,
            base_url=settings.api_url,
            timeout=TIMEOUT_OUT,
            extra_body={"thinking": {"type": "disabled"}},
        )
    if provider == "qwen":
        # 通义千问（DashScope OpenAI 兼容模式）关思考用的是顶层 enable_thinking
        # 布尔值，字段名和形状跟 anthropic/deepseek/glm 都不一样，同样走
        # extra_body 透传。注意带 -thinking 后缀的纯推理型号这个参数不生效，
        # 目前仓库没配到那些型号。
        return _UsageDedupChatOpenAI(
            model=name,
            api_key=settings.api_key,
            base_url=settings.api_url,
            timeout=TIMEOUT_OUT,
            extra_body={"enable_thinking": False},
        )
    # 兜底的纯 openai 协议（gpt-*/o1-*/o3-* 以及认不出的模型名）：gpt-* 本来就
    # 不会思考，o1-*/o3-* 这类推理模型没有能完全关掉 thinking 的开关（只能调
    # reasoning_effort），所以这里不传任何 thinking 相关参数。
    return _UsageDedupChatOpenAI(
        model=name,
        api_key=settings.api_key,
        base_url=settings.api_url,
        timeout=TIMEOUT_OUT,
    )
