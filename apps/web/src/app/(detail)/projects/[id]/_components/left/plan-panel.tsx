"use client"

import { useEffect, useState } from "react"

import { useExtension, useStreamContext } from "@langchain/react"
import { useQueryClient } from "@tanstack/react-query"

import { TypeParmas } from "@/app/(home)/_components/composer"
import {
  getThreadPlansAgentsSessionIdPlansGetQueryKey,
  useThreadPlanStatusAgentsSessionIdPlansPlanIdStatusPost,
  useThreadPlansAgentsSessionIdPlansGet,
} from "@/api/generated/agent/agent"
import type { PlanResponse } from "@/api/generated/model/planResponse"
import { MessageMode } from "@/api/generated/model/messageMode"
import Markdown from "@/components/custom/markdown"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { useAgentChatStore } from "@/store/agent-chat"

/** 后端 write_plan 工具发出的 `custom:plan` 事件 payload。 */
type PlanExtension = PlanResponse

const STATUS_LABEL: Record<string, string> = {
  pending: "待决策",
  executed: "已执行",
  discarded: "已丢弃",
}

/**
 * 计划卡片列表：内容来自 `GET /agents/{id}/plans`（刷新后仍在），
 * 流式期间靠 `custom:plan` 事件触发 refetch 实时出现。
 *
 * 三个决策：
 * - 执行：先标记 executed，再以 agent 模式提交一轮「执行计划 <path>」；
 * - 丢弃：只标记 discarded，计划文件保留在工作区；
 * - 修改意见：以 plan 模式提交「针对 <path> 的修改意见：...」，重新生成计划。
 */
export const PlanPanel = ({
  sessionId,
  onSubmit,
}: {
  sessionId: string
  onSubmit: (prompt: TypeParmas) => void
}) => {
  const stream = useStreamContext()
  const queryClient = useQueryClient()
  const plansQuery = useThreadPlansAgentsSessionIdPlansGet(sessionId)
  const statusMutation =
    useThreadPlanStatusAgentsSessionIdPlansPlanIdStatusPost()
  const planEvent = useExtension<PlanExtension>(stream, "plan")
  const [revisingId, setRevisingId] = useState<string | null>(null)
  const [feedback, setFeedback] = useState("")

  useEffect(() => {
    if (!planEvent?.id) return
    void queryClient.invalidateQueries({
      queryKey: getThreadPlansAgentsSessionIdPlansGetQueryKey(sessionId),
    })
  }, [planEvent, queryClient, sessionId])

  const plans = plansQuery.data ?? []
  if (plans.length === 0) return null

  const basePrompt = (): Pick<TypeParmas, "model"> => ({
    model: useAgentChatStore.getState().model,
  })

  const handleExecute = async (plan: PlanResponse) => {
    await statusMutation.mutateAsync({
      sessionId,
      planId: plan.id,
      data: { status: "executed" },
    })
    void queryClient.invalidateQueries({
      queryKey: getThreadPlansAgentsSessionIdPlansGetQueryKey(sessionId),
    })
    onSubmit({
      ...basePrompt(),
      mode: MessageMode.agent,
      parts: [{ type: "text", text: `执行计划 ${plan.path}` }],
    })
  }

  const handleDiscard = async (plan: PlanResponse) => {
    await statusMutation.mutateAsync({
      sessionId,
      planId: plan.id,
      data: { status: "discarded" },
    })
    void queryClient.invalidateQueries({
      queryKey: getThreadPlansAgentsSessionIdPlansGetQueryKey(sessionId),
    })
  }

  const handleRevise = (plan: PlanResponse) => {
    const text = feedback.trim()
    if (!text) return
    onSubmit({
      ...basePrompt(),
      mode: MessageMode.plan,
      parts: [
        {
          type: "text",
          text: `针对计划 ${plan.path} 的修改意见：${text}`,
        },
      ],
    })
    setRevisingId(null)
    setFeedback("")
  }

  return (
    <div className="mt-4 space-y-3">
      {plans.map((plan) => (
        <div key={plan.id} className="rounded-lg border bg-card p-3">
          <div className="flex items-center gap-2">
            <span className="truncate text-sm font-medium">{plan.title}</span>
            <Badge variant="secondary" className="ml-auto shrink-0 font-normal">
              {STATUS_LABEL[plan.status] ?? plan.status}
            </Badge>
          </div>
          <p className="mt-1 font-mono text-xs text-muted-foreground">
            {plan.path}
          </p>
          <div className="mt-2 max-h-80 overflow-y-auto text-sm">
            <Markdown text={plan.content} />
          </div>
          {plan.status === "pending" ? (
            <div className="mt-3 space-y-2">
              <div className="flex gap-2">
                <Button
                  size="sm"
                  disabled={statusMutation.isPending}
                  onClick={() => void handleExecute(plan)}
                >
                  执行
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={statusMutation.isPending}
                  onClick={() => void handleDiscard(plan)}
                >
                  丢弃
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    setRevisingId(revisingId === plan.id ? null : plan.id)
                  }
                >
                  修改意见
                </Button>
              </div>
              {revisingId === plan.id ? (
                <div className="flex gap-1.5">
                  <Input
                    value={feedback}
                    onChange={(event) => setFeedback(event.target.value)}
                    placeholder="输入修改意见，重新生成计划"
                    className="h-8 text-sm"
                    onKeyDown={(event) => {
                      if (event.key === "Enter") handleRevise(plan)
                    }}
                  />
                  <Button
                    size="sm"
                    disabled={!feedback.trim()}
                    onClick={() => handleRevise(plan)}
                  >
                    重新生成
                  </Button>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      ))}
    </div>
  )
}
