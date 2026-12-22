"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from "react"

import {
  AIMessage as LangchainAIMessage,
  ToolMessage,
} from "@langchain/core/messages"
import type { BaseMessage } from "@langchain/core/messages"
import { useExtension } from "@langchain/react"
import type { useStreamContext } from "@langchain/react"
import type { QueryClient } from "@tanstack/react-query"

import { TypeParmas } from "@/app/(home)/_components/composer"
import { getMessageChatMessageIdGetQueryKey } from "@/api/generated/chat/chat"
import type { MessageListResponse } from "@/api/generated/model/messageListResponse"
import { MessageItem } from "@/api/generated/model/messageItem"
import { MessageMode } from "@/api/generated/model/messageMode"
import type { TokenUsage } from "@/api/generated/model/tokenUsage"
import { toHistoryMessages } from "@/lib/agent-stream/chat-history"
import type { PlanPartData } from "@/app/(detail)/projects/[id]/_components/left/plan-card"

/** finish 节点每轮发出的 `custom:usage` 事件 payload（see agents/node/finish.py）。 */
type UsageExtension = {
  id: string | null
  duration: number | null
  usage: TokenUsage | null
}

/** 落库同形的 usage part：与后端 `message_persistence._round_parts` 的最后一项一致。 */
const toUsagePart = (ext: UsageExtension) => ({
  type: "usage",
  data: {
    ...ext.usage,
    ...(typeof ext.duration === "number" ? { duration: ext.duration } : {}),
  },
})

const isUsagePart = (part: unknown): boolean =>
  typeof part === "object" &&
  part !== null &&
  (part as { type?: unknown }).type === "usage"

type ChatMessageSources = {
  sessionId: string
  stream: ReturnType<typeof useStreamContext>
  queryClient: QueryClient
  // 生成的重载签名套 ReturnType 会退化成 {}，这里只声明用到的形状。
  historyQuery: {
    data?: MessageListResponse
    isLoading: boolean
    isSuccess: boolean
  }
}

/**
 * 纯派生层：数据源（stream / queryClient / historyQuery）由调用方准备好传入，
 * 这里只负责把两条来源整理成可渲染的列表，并在流结束时回写缓存。
 *
 * 历史来自 `GET /chat/message/{id}`，SSE 只负责「这一轮」的增量：
 * - 事件缓冲每轮开始时清空（后端 ThreadSession.start_run），所以重新进入会话时
 *   回放里只有进行中的这一轮，不会把历史再演一遍；
 * - 仍有极小窗口：本轮已落库但回放还在。这里再按 LangChain 消息 id 去一次重，
 *   落库的 assistant 消息 id 与 SSE 的 message id 是同一个。
 *
 * 两条来源各自成列表，只做「按 id 去重」这一处交集，不合并数组。
 */
export const useChatMessage = ({
  sessionId,
  stream,
  queryClient,
  historyQuery,
}: ChatMessageSources) => {
  const wasLoading = useRef(false)
  const syncedRef = useRef<string | null>(null)
  // stream.messages 在同一 thread 内是跨轮累积的（SDK 只在换 thread 时重置），
  // 回写「本轮」的 parts 时必须先减掉这一轮开始前就存在的消息，否则每轮都会把
  // 前几轮的 id 再写一遍，缓存里同一个消息 id 出现多次，撞 React key。
  const roundBaselineRef = useRef<Set<string>>(new Set())
  // 本轮提交时选的模型 / 模式：流完成时回写 MessageItem 要用，但 stream 的
  // 事件里不带这两项，只能记在提交那一刻。
  const lastPromptRef = useRef<TypeParmas | null>(null)
  // 回写时 usage 还没到，就把这条消息 id 记成待补位；事件走独立订阅（根通道
  // 不含 custom），可能晚于 isLoading 翻转才到达，到了再往 parts 里追加。
  const pendingUsageRef = useRef<string | null>(null)
  // 本轮 submit 时记录 plan 事件基线，只有相对基线变化的那份才算本轮新计划。
  const [planBaseline, setPlanBaseline] = useState<PlanPartData | null>(null)

  // finish 节点推一条 custom:usage，带回本轮的真实 message.id / duration / usage。
  // useExtension 会保留上一轮的值直到新事件到达，所以用「基线」判断：submit 时把
  // 当前事件记为基线，只有相对基线变化的那一份才算本轮。回写缓存时用它，避免本轮
  // 事件还没到时把上一轮的数字错写到本轮（写错比不显示更糟）。
  const usageEvent = useExtension<UsageExtension>(stream, "usage")
  const planEvent = useExtension<PlanPartData>(stream, "plan")
  const livePlanEvent =
    planEvent !== undefined && planEvent !== planBaseline ? planEvent : null
  const [usageBaseline, setUsageBaseline] = useState<UsageExtension | null>(
    null
  )
  const liveUsageEvent =
    usageEvent !== undefined && usageEvent !== usageBaseline ? usageEvent : null

  // 摊平后按消息 id 去重：缓存里可能同时有「服务端落库行」和「流结束时本地
  // append 的行」，两边的 parts 是同一批 lc_run--* id，不去重会撞 React key。
  const historyMessage = useMemo<BaseMessage[]>(() => {
    const seen = new Set<string>()
    const result: BaseMessage[] = []
    for (const item of historyQuery.data?.data ?? []) {
      for (const message of toHistoryMessages(item)) {
        if (message.id) {
          if (seen.has(message.id)) continue
          seen.add(message.id)
        }
        result.push(message)
      }
    }
    return result
  }, [historyQuery.data])

  // 历史消息里已经带上的计划 id：流式侧不再重复挂同一份。
  // 计划轮结束回写缓存后、以及点击「执行/修改」恢复新一轮时，plan 事件还是上
  // 一轮那个对象（没有重新 submit，不会重置基线），不拦住就会在历史卡片之外
  // 再渲染一张流式卡片（用户看到两张，刷新后又只剩一张）。
  const historyPlanIds = useMemo(() => {
    const ids = new Set<string>()
    for (const message of historyMessage) {
      const raw = message.additional_kwargs?.plans
      if (!Array.isArray(raw)) continue
      for (const plan of raw) {
        if (
          typeof plan === "object" &&
          plan !== null &&
          typeof (plan as { id?: unknown }).id === "string"
        ) {
          ids.add((plan as { id: string }).id)
        }
      }
    }
    return ids
  }, [historyMessage])

  const streamLiveMessage = useMemo<BaseMessage[]>(() => {
    const messages = stream.messages.filter((message) => message != null)
    if (!livePlanEvent || historyPlanIds.has(livePlanEvent.id)) return messages
    // 计划统一挂在最后一条 AI 消息上；clone 不改 stream 原对象。
    let targetIndex = -1
    for (let i = messages.length - 1; i >= 0; i--) {
      if (LangchainAIMessage.isInstance(messages[i])) {
        targetIndex = i
        break
      }
    }
    if (targetIndex === -1) return messages

    const plansOf = (message: BaseMessage): PlanPartData[] => {
      const raw = message.additional_kwargs?.plans
      return Array.isArray(raw) ? (raw as PlanPartData[]) : []
    }
    const target = messages[targetIndex] as LangchainAIMessage
    const targetHas = plansOf(target).some(
      (plan) => plan.id === livePlanEvent.id
    )
    const othersHave = messages.some(
      (message, index) =>
        index !== targetIndex &&
        LangchainAIMessage.isInstance(message) &&
        plansOf(message).some((plan) => plan.id === livePlanEvent.id)
    )
    if (targetHas && !othersHave) return messages

    return messages.map((message, index) => {
      if (!LangchainAIMessage.isInstance(message)) return message
      const plans = plansOf(message).filter(
        (plan) => plan.id !== livePlanEvent.id
      )
      if (index === targetIndex && !targetHas) plans.push(livePlanEvent)
      if (plans.length === plansOf(message).length && index !== targetIndex) {
        return message
      }
      const nextKwargs: Record<string, unknown> = {
        ...message.additional_kwargs,
      }
      if (plans.length > 0) nextKwargs.plans = plans
      else delete nextKwargs.plans
      return Object.assign(
        Object.create(
          Object.getPrototypeOf(message) as object
        ) as LangchainAIMessage,
        message,
        { additional_kwargs: nextKwargs }
      )
    })
  }, [stream.messages, livePlanEvent, historyPlanIds])

  // 引用要稳定：下面的回写 effect 依赖它，否则每次渲染都会重跑。
  const appendChatMessage = useCallback(
    (message: MessageItem) => {
      queryClient.setQueryData(
        getMessageChatMessageIdGetQueryKey(sessionId),
        (prev: MessageListResponse | undefined) =>
          prev
            ? {
                ...prev,
                data: [...prev.data, message],
                total: prev.total + 1,
              }
            : prev
      )
    },
    [queryClient, sessionId]
  )

  // usage 事件晚于流结束到达时，把它追加到刚回写的缓存消息的 parts 里。
  const patchRoundUsage = useCallback(
    (roundId: string, ext: UsageExtension) => {
      if (!ext.usage) return
      const usagePart = toUsagePart(ext)
      queryClient.setQueryData(
        getMessageChatMessageIdGetQueryKey(sessionId),
        (prev: MessageListResponse | undefined) =>
          prev
            ? {
                ...prev,
                data: prev.data.map((item) => {
                  if (item.id !== roundId) return item
                  // parts 是联合数组，先摊平成 unknown[] 再追加。
                  const parts = (item.parts ?? []) as unknown[]
                  if (parts.some(isUsagePart)) return item
                  return {
                    ...item,
                    // 事件带回落库后的真实 id（点赞要用），顺手修正。
                    ...(ext.id ? { id: ext.id } : {}),
                    parts: [...parts, usagePart] as MessageItem["parts"],
                  }
                }),
              }
            : prev
      )
    },
    [queryClient, sessionId]
  )

  // 流结束时把这一轮写回历史缓存，刷新后仍能看到。
  useEffect(() => {
    const finished = wasLoading.current && !stream.isLoading
    wasLoading.current = stream.isLoading
    if (!finished) return

    const last = stream.messages.at(-1)
    if (!last || !LangchainAIMessage.isInstance(last) || !last.text) return
    // 同一个 id 只写一次，防止 effect 因其他依赖重跑时重复插入
    const key = last.id ?? last.text
    if (syncedRef.current === key) return
    syncedRef.current = key

    // parts 要的是后端 message_to_dict() 的形状（{ type: "ai", data: {...} }），
    // 和 toHistoryMessages 反解析的是同一套；直接塞 BaseMessage 实例会被它
    // 的 `isRecord(part.data)` 判空跳过，刷新后消息就没了。
    const roundMessages = streamLiveMessage.filter(
      (message) => !message.id || !roundBaselineRef.current.has(message.id)
    )
    const lastPrompt = lastPromptRef.current
    const ext = liveUsageEvent
    const parts = roundMessages
      // 工具结果也要写进去，否则刷新后展开 tool_call 是空的。
      .filter(
        (message) =>
          LangchainAIMessage.isInstance(message) ||
          ToolMessage.isInstance(message)
      )
      // StoredMessage 是 interface，没有索引签名，直接赋给
      // `{ [key: string]: unknown }[]` 那一支过不了 TS；运行时形状就是普通对象。
      .map((message) => message.toDict() as unknown as Record<string, unknown>)
    // 与后端落库同形：usage（连同 duration）作为 parts 最后一项，历史回显只认这一项。
    if (ext?.usage) {
      parts.push(toUsagePart(ext))
    }
    const roundId = ext?.id ?? last.id ?? crypto.randomUUID()
    appendChatMessage({
      // 事件带回落库后的真实 id（点赞要用），缺失时退回 LangChain id。
      id: roundId,
      role: "assistant",
      status: "complete",
      model: lastPrompt?.model ?? "",
      mode: lastPrompt?.mode ?? MessageMode.agent,
      parts,
      created_at: new Date().toISOString(),
    })
    // usage 没赶上这次回写：留个待补位的 id，事件到了再追加。
    pendingUsageRef.current = ext?.usage ? null : roundId
  }, [
    stream.isLoading,
    stream.messages,
    streamLiveMessage,
    liveUsageEvent,
    appendChatMessage,
  ])

  // 回写时 usage 还没到（事件在另一条订阅上，可能晚于 isLoading 翻转）：
  // 到达后追加到那条消息的 parts，不必等刷新。
  useEffect(() => {
    const roundId = pendingUsageRef.current
    if (!roundId || !liveUsageEvent?.usage) return
    pendingUsageRef.current = null
    patchRoundUsage(roundId, liveUsageEvent)
  }, [liveUsageEvent, patchRoundUsage])

  const submit = (prompt: TypeParmas) => {
    if (stream.isLoading) return false

    // 新一轮开始：完成回写用的是这一轮的 model / mode，上一轮的不能留。
    lastPromptRef.current = prompt
    syncedRef.current = null
    pendingUsageRef.current = null
    // 清掉上一轮的 usage：把当前事件记为基线，本轮新事件到达前 liveUsage 为 null；
    // 本轮若在首次模型调用前就中断，后端会发 usage=null，也不会沿用上一轮数字。
    setUsageBaseline(usageEvent ?? null)
    setPlanBaseline(planEvent ?? null)
    // 记下当前已存在的消息 id，回写时据此只取本轮新增的部分。
    roundBaselineRef.current = new Set(
      stream.messages.flatMap((message) => (message.id ? [message.id] : []))
    )
    void stream.submit({ ...prompt })

    // 后端不把 user 消息回显进 SSE，历史又只在进入会话时拉一次，
    // 所以先在缓存里补一条，等下一轮刷新时再被服务端的同内容消息替换掉。
    const userMessage: MessageItem = {
      id: crypto.randomUUID(),
      role: "user",
      status: "complete",
      model: prompt.model!,
      mode: prompt.mode!,
      parts: prompt.parts,
      created_at: new Date().toISOString(),
    }
    appendChatMessage(userMessage)
    return true
  }

  return {
    historyMessage,
    streamLiveMessage,
    isLoading: stream.isLoading,
    // 首次拉历史才有 loading；后台 refetch 时 isLoading 为 false，不应该让列表闪骨架。
    isHistoryLoading: historyQuery.isLoading,
    // 由 false 变 true 的那一刻就是「历史到手」，用它触发一次置底；
    // 换用 historyMessage.length 会在上一轮回写缓存时重复触发。
    isHistoryLoaded: historyQuery.isSuccess,
    error: stream.error,
    submit,
  }
}
