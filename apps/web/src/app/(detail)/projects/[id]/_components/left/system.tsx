"use client"

import Markdown from "@/components/custom/markdown"
import {
  AIMessage as LangchainAIMessage,
  type BaseMessage,
} from "@langchain/core/messages"

import type { TokenUsage } from "@/api/generated/model/tokenUsage"

import { PlanCard, type PlanPartData } from "./plan-card"
import { Reasoning } from "./reasoning"
import { TokenFooter } from "./token-footer"
import { ToolCall } from "./tool-call"

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null

const pickToken = (value: unknown): TokenUsage | null =>
  isRecord(value) && typeof value.total_tokens === "number"
    ? (value as unknown as TokenUsage)
    : null

/**
 * 助手消息：思考过程在上，工具调用居中，正文 Markdown 在下，底部是 token 用量。
 *
 * 工具结果不在这里配对了：输出改由 ToolCall 内部按 `tool_call_id` 查接口
 * （`GET /agents/{id}/tools/{tool_call_id}`），SSE 和历史里都不再带工具正文。
 *
 * 思考过程来自 `contentBlocks` 的 reasoning 块：`message.text` 只拼 text 块，
 * 直接用它会把 reasoning 丢掉。历史和 SSE 都是 `output_version: "v1"` 的形状。
 *
 * token / duration 挂在消息的 `additional_kwargs` 上：历史由 `toHistoryMessages`
 * 从落库数据挂，实时由 `useChatMessage` 从 `custom:usage` 事件挂，两条来源同一套读取。
 */
export const System = ({
  message,
  sessionId,
  streaming = false,
}: {
  message: BaseMessage
  sessionId: string
  streaming?: boolean
}) => {
  const toolCalls = LangchainAIMessage.isInstance(message)
    ? (message.tool_calls ?? [])
    : []
  const reasoning = LangchainAIMessage.isInstance(message)
    ? message.contentBlocks
        .flatMap((block) =>
          block.type === "reasoning" ? [block.reasoning] : []
        )
        .join("\n\n")
    : ""
  const token = pickToken(message.additional_kwargs?.token)
  const rawDuration = message.additional_kwargs?.duration
  const duration = typeof rawDuration === "number" ? rawDuration : null
  const rawPlans = message.additional_kwargs?.plans
  const plans = Array.isArray(rawPlans)
    ? rawPlans.filter(
        (item): item is PlanPartData =>
          isRecord(item) && typeof item.id === "string"
      )
    : []

  return (
    <div className="mt-4">
      <Reasoning text={reasoning} streaming={streaming} />
      {toolCalls.length > 0 ? (
        <ul className="mb-1 space-y-1 text-xs text-muted-foreground">
          {toolCalls.map((call, index) => (
            <ToolCall
              key={call.id ?? `${message.id ?? "tool"}-${index}`}
              sessionId={sessionId}
              toolCallId={call.id}
              name={call.name ?? ""}
              args={call.args}
              streaming={streaming}
            />
          ))}
        </ul>
      ) : null}
      {message.text ? <Markdown text={message.text} /> : null}
      {plans.map((plan) => (
        <PlanCard key={plan.id} sessionId={sessionId} plan={plan} />
      ))}
      {token ? <TokenFooter token={token} duration={duration} /> : null}
    </div>
  )
}
