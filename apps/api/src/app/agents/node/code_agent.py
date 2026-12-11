"""codeAgent 节点：按计划读写沙箱内文件。"""

import asyncio
import logging
import typing

from deepagents import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware
from langchain.messages import HumanMessage, RemoveMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from app.agents.backend import K8sSandboxBackend
from app.agents.helper.abort_agent import abort_update, run_agent_with_abort
from app.agents.helper.agent_prompt import generate_system_prompt
from app.agents.helper.middleware import TrackingSummarization
from app.agents.helper.tool_recorder import ToolRecorder
from app.agents.llm import get_model
from app.agents.node.state import State
from app.agents.tools._common import WORKSPACE
from app.agents.tools.dev_server import build_dev_server_tools
from app.agents.tools.skill import build_read_skill_tool
from app.api.sandbox.client.sandbox import get_sandbox_for_id

logger = logging.getLogger(__name__)

# deepagents 默认额外挂一个 general-purpose 子 agent（task 工具）。子 agent 有
# 自己的中间件栈，不经过 ToolRecorder，它的工具调用在 tool_calls 表 / SSE 里是
# 盲区。当前先按单 agent 运行；将来要开子 agent 时，必须把 ToolRecorder 也注入
# 子 agent 的 middleware。profile 按 provider 注册（get_model 传的是实例，没有
# provider:model 字符串），实测 provider 取值为 anthropic/openai/deepseek/moonshot。
_DISABLE_GENERAL_PURPOSE_SUBAGENT = HarnessProfile(
    general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)
)
for _provider in ("anthropic", "openai", "deepseek", "moonshot"):
    register_harness_profile(_provider, _DISABLE_GENERAL_PURPOSE_SUBAGENT)


async def code_agent(state: State, config: RunnableConfig):
    """agent 节点的核心逻辑：按计划读写沙箱内文件。

    签名带 config：LangGraph 会把父运行配置（含回调管理器）注入进来。透传它、
    并且用 ainvoke 而不是 invoke，子 agent 产出的 token 和工具结果才会流到外层
    的 messages 流里——本来它们全被 invoke 憋在节点内部，外层只剩一个最终结果。
    """
    session_id = state["session"]["id"]
    # 沙箱查找是同步 k8s/SDK 调用，别卡住事件循环（其余沙箱调用点也都走 to_thread）。
    sandbox = await asyncio.to_thread(get_sandbox_for_id, session_id)
    backend = K8sSandboxBackend(sandbox, session_id)
    model = get_model(state["model"])
    system_prompt = generate_system_prompt(
        cwd=WORKSPACE, mode=state["mode"], project_context=""
    )

    # 上下文编辑必须先于摘要：它把旧工具输出换成占位符，日常靠它把上下文压在
    # 几万 token 以内，摘要只在真的长对话里兜底。编辑走 wrap_model_call、摘要走
    # before_model，摘要永远先执行——所以摘要的 trigger 必须远高于编辑的 trigger，
    # 否则摘要会把整段历史直接压掉，编辑根本没机会跑（曾配 30000，就是这个错）。
    #
    # 清掉的是**旧**工具输出（保留最近 3 条）：完整内容在 tool_calls 表里，前端按
    # tool_call_id 查，落库也只存 id（见 message_persistence._part_for_storage），
    # 清空不影响任何展示。AI tool_call 与 ToolMessage 的配对不动，避免 provider
    # 报孤立 tool_call 的 400。
    context_editing = ContextEditingMiddleware(
        edits=[ClearToolUsesEdit(trigger=12_000, keep=3)],
    )

    summarization = TrackingSummarization(
        model=model,
        # 日常由 context_editing 控住体积，摘要退居兜底，所以门槛拉高。
        trigger=("tokens", 50_000),
        # 压缩后按 token 保留最近 20000 token，不用消息条数：code-agent 一轮就有
        # 几十上百条 tool_call/ToolMessage，按条数保留（曾用 15 条）会让压缩在
        # 同一轮里反复触发，每次都在截短的窗口上再摘要，信息越压越少。
        keep=("tokens", 20_000),
    )

    agent = create_deep_agent(
        model=model,
        # deepagents 的 ls / read_file / write_file / edit_file / delete / glob /
        # grep / execute 由 backend 提供，是**追加**到内置工具集上的，不在这里重复；
        # read_skill 读主机上的技能包，与沙箱无关，仍作为额外工具挂进来。
        # install_dependencies / start_web_server 是专用工具：装依赖与起 dev server
        # 都要往前端推 WS 进度事件，用 execute 跑的话后端无法可靠归因（见
        # tools/dev_server.py 的模块注释）。
        tools=[
            build_read_skill_tool(),
            *build_dev_server_tools(session_id, sandbox),
        ],
        system_prompt=system_prompt,
        backend=backend,
        # ToolRecorder 必须在工具执行链上：结果落 tool_calls 表，SSE 只推
        # tool_call_id，前端按 id 查询（见 helper/tool_recorder.py）。
        middleware=[context_editing, summarization, ToolRecorder(session_id)],
    )

    input = state["input"]
    messages = state.get("messages", [])
    inputMessage = HumanMessage(content=typing.cast(str, input))

    # 本轮发出去的全部消息（历史 + 本轮用户输入），进 agent 的同时留作后面提取基准。
    input_messages = messages + [inputMessage]

    # 透传父 config（不要自造只带 thread_id 的 config——那样会丢掉回调，子 agent 的
    # 流式事件就回不到外层）。create_deep_agent 不挂 checkpointer，复用父 thread_id 无副作用。
    # 赛跑与中止判定都在 run_agent_with_abort 里。
    #
    # 异常（最典型是模型请求超时）**必须在这里吞掉、转成正常状态更新**，不能让节点
    # 带异常退出：LangGraph 遇到节点异常会丢弃本超步的全部写入，checkpoint 停在
    # codeAgent 之前，finish 也永远到不了——这一轮既落不了库，state 里的消息也丢。
    # 走 abort_update 是因为它已经做了「已完成的本轮消息 + aborted 标记 +
    # currentRoundMessages」，finish 据此落 interrupted，语义正好是「被打断的轮次」。
    # 代价是被掐断的那条流式消息丢失（它还没提交进 state，别处也没有）。
    try:
        result, aborted = await run_agent_with_abort(
            agent, {"messages": input_messages}, config
        )
    except Exception:
        logger.exception("codeAgent 执行失败 session_id=%s", session_id)
        return abort_update(state, summarization)

    if aborted:
        return abort_update(state, summarization)

    # 本轮消息（落库 + 前端展示用）从中间件取：它记下了压缩前的完整快照，
    # 详见 TrackingSummarization.current_round_messages。
    currentRoundMessages = summarization.current_round_messages(result["messages"])

    # 外层 messages 走「替换」而不是「追加」。
    #
    # 子 agent 触发压缩时，中间件在**它自己的** add_messages 里把老历史换成
    # [summary, ...最近20条]，那个 RemoveMessage(REMOVE_ALL_MESSAGES) 当次就被消费掉了
    # （reducer 见到它直接 return right[标记之后:]）。所以这里拿到的 result["messages"]
    # 已经不含删除标记，直接返回的话外层会走按 id 合并：老历史 id 都在、一条不删，
    # summary 是新 id 被追加——压缩等于白做，状态反而越滚越大。
    #
    # 这里把删除标记重新带上，让外层的 reducer 也走短路分支，老历史才真正被摘要替换。
    if summarization.triggered:
        messages_update = [RemoveMessage(id=REMOVE_ALL_MESSAGES), *result["messages"]]
    else:
        messages_update = result["messages"]

    return {
        "messages": messages_update,
        "currentRoundMessages": currentRoundMessages,
    }
