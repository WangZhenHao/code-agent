"""对话接口的请求/响应模型。

注意：流式返回的事件模型不在这里，归 packages/protocol，api 层只做转译。
"""

from datetime import datetime
from typing import Any

from langchain.messages import ContentBlock
from pydantic import BaseModel, ConfigDict, Field

from app.db.models.session import MessageMode


class ChatCreateRequest(BaseModel):
    model: str = Field(
        default="deepseek-v4-flash",
        description="模型名称",
        examples=["deepseek-v4-flash", "deepseek-v4-pro"],
    )

    mode: MessageMode = Field(
        default=MessageMode.agent,
        description="用哪个 agent，见 /agents",
        examples=["agent", "plan"],
    )
    parts: list[ContentBlock] = Field(
        default_factory=list,
        description="附加内容，按顺序跟在 message 后面",
        examples=[[{"type": "text", "text": "帮我写个快排"}]],
    )


class ChatCreateResponse(BaseModel):
    id: str = Field(examples=["e9394c054c9641e8981ca78b99b70dde"])
    title: str = Field(examples=["帮我写个快排"])
    # 会话状态码，见 app.db.models.session.SessionStatus：0=已删除，1=进行中
    status: int = Field(examples=[1])
    created_at: datetime
    # sessions.description 可空（建会话时还没填），这里必须跟着可空，
    # 否则新建出来的会话（description 为 None）直接过不了序列化。
    description: str | None = Field(default=None, examples=["这个一个网站"])


type MessageDict = dict[str, Any]


class TokenUsage(BaseModel):
    """一轮对话的 token 用量汇总，对应 `messages.token`（JSONB）。

    口径见 `agents/message_persistence.py` 的 `_sum_usage`：本轮**每次模型调用**的
    input + output 相加。每轮都会把完整上下文重新发一遍，所以不是「最后一条消息的
    usage」，而是几次调用之和，也是计费口径。

    `cache_read_tokens` 是 `input_tokens` 的子集（命中 prompt cache 的部分），
    单独记一份便于算缓存命中率，但**不**再计入 `total_tokens`。
    """

    input_tokens: int = Field(description="所有模型调用的输入 token 之和")
    output_tokens: int = Field(description="所有模型调用的输出 token 之和")
    total_tokens: int = Field(description="input_tokens + output_tokens")
    cache_read_tokens: int = Field(
        description="命中缓存的输入 token（input_tokens 的子集），不计入 total"
    )
    llm_calls: int = Field(description="本轮调用模型的次数，用来解释 total 为什么偏大")


class MessageItem(BaseModel):
    """一条消息。对应 Messages 表的字段，parts 原样透出。"""

    model_config = ConfigDict(from_attributes=True)

    id: str = Field(examples=["an1hhebbsm8n"])
    role: str = Field(description="user / assistant / error", examples=["user"])
    status: str = Field(description="complete / interrupted", examples=["complete"])
    model: str = Field(examples=["deepseek-v4-flash"])
    mode: MessageMode = Field(examples=["agent"])
    parts: list[ContentBlock] | list[MessageDict] | None = Field(
        default=None,
        description="消息内容片段",
        examples=[[{"type": "text", "text": "帮我写个快排"}]],
    )
    duration: int | None = Field(default=None, description="这一轮耗时，毫秒")
    token: TokenUsage | None = Field(
        default=None,
        description="本轮 token 用量；中止在第一次模型调用之前时为 null",
    )
    created_at: datetime


class MessageListResponse(BaseModel):
    data: list[MessageItem]
    total: int = Field(description="消息总数", examples=[2])


class ChatDetailResponse(BaseModel):
    """一个会话的详情。对应 Session 表的列，id 即 LangGraph thread_id。

    不复用 ChatCreateResponse：那个是"刚建出来的会话"的摘要（id/title/agent/
    status/created_at），故意窄；详情要带预览、git 这些会话全貌，字段集不一样。
    """

    model_config = ConfigDict(from_attributes=True)

    id: str = Field(examples=["e9394c054c9641e8981ca78b99b70dde"])
    title: str = Field(examples=["帮我写个快排"])
    title_image: str | None = Field(default=None, description="封面图 URL")
    description: str | None = Field(default=None, description="会话描述")

    # 会话状态码，见 app.db.models.session.SessionStatus：0=已删除，1=进行中
    status: int = Field(examples=[1])
    publish: int = Field(default=0, description="是否已发布")
    views: int = Field(default=0, description="浏览量")

    preview_port: int | None = Field(default=None)
    preview_status: str = Field(default="idle", examples=["idle"])
    preview_url: str | None = Field(default=None)

    git_repo_name: str | None = Field(default=None)
    git_repo_url: str | None = Field(default=None)

    created_at: datetime
    updated_at: datetime


class LangchainMessageItem(BaseModel):
    """LangGraph 状态里的一条消息。

    与 MessageItem 不是一回事：那个读的是 messages 表（业务落库的，只有 role/
    parts/status 这些列），这个读的是 checkpointer 里的图状态——同一轮对话，
    粒度更细（含工具调用、中间推理），而且**可能比 messages 表多**：模型跑完但
    落库那步失败的轮次，库里没有、checkpointer 里有。

    message 原样透出消息对象 model_dump() 的结果，不在这里挑字段：langchain 的
    消息类型（HumanMessage / AIMessage / ToolMessage 等）字段集各不相同，按类型
    写死 schema 只会漏字段、且跟着上游版本变，前端按 type 判分支更稳。
    """

    type: str = Field(description="消息类型，如 human / ai / tool", examples=["ai"])
    message: dict[str, Any] = Field(
        description="消息对象 model_dump() 的结果，原样透出"
    )


class LangchainHistoryResponse(BaseModel):
    """会话的对话历史（从 checkpointer 的当前状态读出）。

    **按时间正序**返回，一轮一条（用户一条、AI 一条）。取的是最新的图状态——
    currentRoundMessages 走 add_messages 收敛，所以它本身就已经是全部历史的累积，
    不是某一轮或某个快照的增量。

    total 是消息条数。
    """

    data: list[LangchainMessageItem]
    total: int = Field(description="消息条数", examples=[6])
