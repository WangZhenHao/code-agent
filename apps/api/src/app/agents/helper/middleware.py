"""自定义 agent 中间件。

带记账的 SummarizationMiddleware：除了原样转发压缩行为，还留下「本次调用到底发生了
什么」——这些信息在类外拿不到，只能在这里顺手记（压缩发生的那一刻，被压掉的消息就
不可逆了，事后再也恢复不出来）。

放在 helper/ 而不是节点里：它是可复用的中间件能力，与具体节点无关；code_agent 只是
它的第一个使用者。
"""

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRequest,
    SummarizationMiddleware,
)
from langchain.messages import HumanMessage, trim_messages

# 裁剪结果为空时的兜底条数：宁可给摘要模型一段没有开头边界的原始消息，也不能
# 让它两手空空。
_TRIM_FALLBACK_COUNT = 15

# 用户消息末尾追加的语言提醒：只有这一条，不按语言拆分。实测 deepseek-v4.1-flash
# 绑上工具后，单靠 system prompt 里的语言要求会随机输出英文过渡语（中文提示词 +
# 绑定工具时约一半概率）；把“与用户提问同语言”的要求贴到用户消息末尾后，中文、
# 日文、法文等提问下都稳定跟随用户语言。提醒本身只说“与用户提问相同的语言”，
# 因此不需要为每种语言写一份文案。
_LANGUAGE_REMINDER = (
    "\n\n（回复规则：请全程使用与用户提问相同的语言书写所有面向用户的文字，"
    "包括每次工具调用前的说明文字；不要切换到其他语言。）"
)


class LanguageReminder(AgentMiddleware):
    """在调用模型前给最后一条用户消息追加语言提醒。

    只改本次请求中的消息副本（`request.override(messages=...)`），不动 graph
    state——state 里的用户消息原样落库/展示，前端看不到这段提醒。
    """

    @staticmethod
    def _inject(request: ModelRequest[Any]) -> ModelRequest[Any]:
        messages = request.messages
        for i in range(len(messages) - 1, -1, -1):
            message = messages[i]
            if not isinstance(message, HumanMessage):
                continue
            reminder = _LANGUAGE_REMINDER
            content = message.content
            if isinstance(content, str):
                if reminder.strip() in content:
                    return request
                new_content: Any = content + reminder
            elif isinstance(content, list):
                if any(
                    isinstance(b, dict) and reminder.strip() in str(b.get("text"))
                    for b in content
                ):
                    return request
                new_content = [*content, {"type": "text", "text": reminder}]
            else:
                return request
            updated = message.model_copy(update={"content": new_content})
            new_messages = [*messages]
            new_messages[i] = updated
            return request.override(messages=new_messages)
        return request

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Any],
    ) -> Any:
        return handler(self._inject(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[Any]],
    ) -> Any:
        return await handler(self._inject(request))


class TrackingSummarization(SummarizationMiddleware):
    """带记账的 SummarizationMiddleware。

    除了原样转发压缩行为，它还把「本次调用到底发生了什么」留下来——这些信息在
    类外拿不到，只能在这里顺手记：

    - triggered：本次调用是否触发过压缩。
    - seen / input_ids：累积的消息快照，用来还原一份**完整的本轮对话**。

    用法：agent 跑完后，current_round_messages(final_messages) 就是本轮新增的全部
    消息，供落库与前端展示；agent 内部喂给模型的仍是压缩后的 messages，两者职责分开。
    """

    triggered: bool = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 不能写成类属性：那样所有实例会共享同一个 dict。
        # 用 dict 而非 set/list：既要按 id 去重，又要保留首次出现的顺序。
        self._seen: dict = {}
        # 输入侧的 id 集合（历史 + 本轮用户输入）。第一次 before_model 见到的
        # state["messages"] 就是节点喂进来的 input_messages，据此记下即可，不必从外面传。
        self._input_ids: set = set()

    def _remember(self, messages):
        """在压缩**之前**把当前完整消息集记下来。

        为什么非记不可：result["messages"] 是子 agent 循环结束后的快照，而压缩是
        循环**中途**发生的。被压掉的消息在 result 里已不存在（原文被摘要模型吃进
        一段自然语言里，不可逆），事后无论怎么过滤都恢复不出来——本轮靠前的步骤
        会整段消失。before_model 每次都在压缩前进来，是唯一能看见它们的时刻。

        为什么要累积而不是每次覆盖：压缩会让 state["messages"] 变短（老历史换成
        一条 summary），只留最后一次快照等于又回到「丢消息」。累积则只增不减。

        反复 setdefault 是幂等的：同一批消息对象会在多次 before_model 里重复出现。
        """
        if not self._input_ids:
            # 首见即为输入侧全量，先记下来再往 _seen 里放。
            self._input_ids = {m.id for m in messages}
        for m in messages:
            self._seen.setdefault(m.id, m)

    def current_round_messages(self, final_messages):
        """还原本轮新增的全部消息（排除输入侧与压缩产生的合成摘要）。

        要**两个来源合并**，单独任何一个都会缺：

        - final_messages（result["messages"]）：循环结束时的快照。收尾消息（不再调
          工具的最终答复）在这里，但中途被压缩吃掉的本轮步骤已经不在里面了。
        - self._seen：每次 before_model 在压缩前累积的快照。中途步骤在这里，但它停在
          最后一次 before_model，收尾那几条还没产生。

        两边各自漏掉的正是对方有的，按 id 去重合并即是完整的本轮。顺序取 _seen 的首次
        出现序（即真实发生序），再把 final_messages 里 _seen 还没有的尾部补上。
        """

        def _is_round_message(m):
            return (
                m.id not in self._input_ids
                # 压缩产生的合成摘要不是本轮真实对话，不该落库或推给前端。
                and (m.additional_kwargs or {}).get("lc_source") != "summarization"
            )

        merged: dict = {}
        for m in self._seen.values():
            if _is_round_message(m):
                merged[m.id] = m
        for m in final_messages:
            if _is_round_message(m):
                merged.setdefault(m.id, m)  # 已有则不覆盖，保持首次出现顺序
        return list(merged.values())

    def _trim_messages_for_summary(self, messages):
        """为摘要模型准备输入窗口，**不要** `start_on="human"`。

        父类实现固定传 `start_on="human"`：裁剪后窗口必须以 HumanMessage 开头。
        code-agent 的一轮全是 AI tool_call + ToolMessage，被压缩段落的尾部常有
        几千 token 没有 HumanMessage，`start_on` 会把整个窗口裁空；父类随后
        `_create_summary` 见到空列表，不调模型，直接写死
        "Previous conversation was too long to summarize."——老历史就是这样被
        换成一句废话的（见 2026-11 的 rhvnobd77int 事故）。

        去掉 `start_on` 后窗口可能从半轮中间开始，摘要开头少一个「用户要什么」的
        锚点，但至少材料是真的；空结果兜底取最后若干条，保证永远不空手。
        """
        try:
            if self.trim_tokens_to_summarize is None:
                return messages
            trimmed = trim_messages(
                messages,
                max_tokens=self.trim_tokens_to_summarize,
                token_counter=self.token_counter,
                strategy="last",
                allow_partial=True,
                include_system=True,
            )
        except Exception:
            return messages[-_TRIM_FALLBACK_COUNT:]
        return trimmed or messages[-_TRIM_FALLBACK_COUNT:]

    def before_model(self, state, runtime):
        self._remember(state["messages"])
        result = super().before_model(state, runtime)
        if result is not None:
            self.triggered = True
        return result

    async def abefore_model(self, state, runtime):
        # 节点走的是 ainvoke，实际生效的是这个；同步版本一并覆写，免得将来
        # 换回 invoke 时标志永远为 False —— 那种静默失效比报错难查得多。
        self._remember(state["messages"])
        result = await super().abefore_model(state, runtime)
        if result is not None:
            self.triggered = True
        return result
