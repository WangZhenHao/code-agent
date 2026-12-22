/**
 * `GET /chat/message/{id}` 的 `parts` → LangChain 消息。
 *
 * 两轮消息的 parts 形状不一样（见 api/chat/schemas.py 的 `MessageItem`）：
 * - user 消息：请求体里的 ContentBlock，如 `{ type: "text", text }`；
 * - assistant 消息：`message_to_dict()` 的结果，形如
 *   `{ type: "ai", data: { content, tool_calls, id, … } }`，一轮里有多条
 *   （模型回复 + 工具调用 + 最终答复）。
 *
 * 转换目标是 `BaseMessage`，和 SSE 的 `stream.messages` 同形，这样两边
 * 共用同一个渲染组件，也共享 `message.text` / `tool_calls` / `id` 的语义。
 */

import {
  HumanMessage,
  mapStoredMessageToChatMessage,
  type BaseMessage,
  type MessageContent,
  type StoredMessage,
} from "@langchain/core/messages"

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null
}

/** 把一条 MessageItem（的 parts）展开成可渲染的消息。 */
export function toHistoryMessages(item: {
  id: string
  role: string
  parts?: unknown
}): BaseMessage[] {
  const parts = Array.isArray(item.parts) ? item.parts : []
  if (item.role === "user") {
    // parts 本身就是 ContentBlock[]，直接当 content 用；连带 id 一起给出去，
    // 和 assistant 行一样有稳定的消息 id。
    const message = new HumanMessage({
      id: item.id,
      content: parts as MessageContent,
    })
    return message.text ? [message] : []
  }

  const result: BaseMessage[] = []
  // usage 只认 parts 里的 `{type:"usage", data}` 这一项：token 和 duration 都在
  // 它的 data 里（见 message_persistence._round_parts），不读 MessageItem 顶层字段。
  let usagePart: Record<string, unknown> | null = null
  // 计划卡片 `{type:"plan", data}` 同属整轮，挂到最后一条 AI 消息上渲染在消息流里。
  const planParts: Record<string, unknown>[] = []
  let lastAi: BaseMessage | null = null
  for (const part of parts) {
    if (!isRecord(part)) continue
    if (part.type === "usage") {
      if (isRecord(part.data)) usagePart = part.data
      continue
    }
    if (part.type === "plan") {
      if (isRecord(part.data)) planParts.push(part.data)
      continue
    }
    if (!isRecord(part.data)) continue
    // 模型消息和工具结果都保留：工具结果不单独成气泡，而是在对应
    // tool_call 下面展开显示（见 ./system 的 ToolCall）。
    if (part.type !== "ai" && part.type !== "tool") continue
    try {
      // data 原样喂给构造函数：content / tool_calls / id 都在里面，
      // 由 langchain 自己的反序列化负责，不在这里手挑字段。
      const message = mapStoredMessageToChatMessage(
        part as unknown as StoredMessage
      )
      result.push(message)
      if (message.type === "ai") lastAi = message
    } catch {
      // 未知 type 或字段缺失时跳过这一条，不拖垮整轮历史。
    }
  }

  // usage / duration / plans 属于整轮，挂在展开结果里最后一条 AI 消息上。
  if (lastAi) {
    const extra: Record<string, unknown> = { ...lastAi.additional_kwargs }
    if (usagePart && typeof usagePart.total_tokens === "number") {
      extra.token = usagePart
      if (typeof usagePart.duration === "number") {
        extra.duration = usagePart.duration
      }
    }
    if (planParts.length > 0) {
      extra.plans = planParts
    }
    lastAi.additional_kwargs = extra
  }
  return result
}
