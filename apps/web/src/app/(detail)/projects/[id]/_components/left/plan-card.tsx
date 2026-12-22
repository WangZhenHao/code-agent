"use client"

import { useState } from "react"

import { useQueryClient } from "@tanstack/react-query"
import { ChevronRight } from "lucide-react"

import {
  getThreadPlansAgentsSessionIdPlansGetQueryKey,
  useThreadPlanDecisionAgentsSessionIdPlansPlanIdDecisionPost,
  useThreadPlansAgentsSessionIdPlansGet,
} from "@/api/generated/agent/agent"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import { Input } from "@/components/ui/input"
import Markdown from "@/components/custom/markdown"

/** 落库在 AI 消息 parts 里的计划快照（见 message_persistence._plan_parts）。 */
export type PlanPartData = {
  id: string
  title: string
  path: string
  content: string
  status: string
  parent_id?: string | null
}

const STATUS_LABEL: Record<string, string> = {
  pending: "待决策",
  executed: "已执行",
  discarded: "已丢弃",
}

/**
 * 计划卡片：渲染在对应轮次的 AI 消息里（内容来自消息 parts，刷新后仍在）。
 * 状态以 `GET /agents/{id}/plans` 为准（决策后由 approved 节点更新）。
 *
 * 三个决策都走 `POST /agents/{id}/plans/{plan_id}/decision`，由后端从
 * approved 断点恢复图并路由：执行 → codeAgent、修改意见 → planAgent、丢弃 → END。
 */
export const PlanCard = ({
  sessionId,
  plan,
}: {
  sessionId: string
  plan: PlanPartData
}) => {
  const queryClient = useQueryClient()
  const plansQuery = useThreadPlansAgentsSessionIdPlansGet(sessionId)
  const decisionMutation =
    useThreadPlanDecisionAgentsSessionIdPlansPlanIdDecisionPost()
  const [revising, setRevising] = useState(false)
  const [feedback, setFeedback] = useState("")

  const latest = plansQuery.data?.find((item) => item.id === plan.id)
  const status = latest?.status ?? plan.status
  const queryKey = getThreadPlansAgentsSessionIdPlansGetQueryKey(sessionId)
  // 待决策默认展开，已执行/已丢弃默认折叠；状态变化时同步一次，之后允许用户手动切换。
  const [open, setOpen] = useState(status === "pending")
  const [prevStatus, setPrevStatus] = useState(status)
  if (prevStatus !== status) {
    setPrevStatus(status)
    setOpen(status === "pending")
  }

  const decide = (action: string, text = "") => {
    decisionMutation.mutate(
      {
        sessionId,
        planId: plan.id,
        data: { action, feedback: text },
      },
      {
        onSettled: () => {
          void queryClient.invalidateQueries({ queryKey })
        },
      }
    )
    setRevising(false)
    setFeedback("")
  }

  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      className="mt-3 rounded-lg border bg-card"
    >
      <CollapsibleTrigger asChild>
        <button
          type="button"
          className="flex w-full items-center gap-2 rounded-lg p-3 text-left"
        >
          <ChevronRight
            className={`size-4 shrink-0 text-muted-foreground transition-transform ${open ? "rotate-90" : ""}`}
          />
          <span className="truncate text-sm font-medium">{plan.title}</span>
          <Badge variant="secondary" className="ml-auto shrink-0 font-normal">
            {STATUS_LABEL[status] ?? status}
          </Badge>
        </button>
      </CollapsibleTrigger>
      <CollapsibleContent>
        <div className="px-3 pb-3">
          <p className="font-mono text-xs text-muted-foreground">{plan.path}</p>
          <div className="mt-2 max-h-80 overflow-y-auto text-sm">
            <Markdown text={plan.content} />
          </div>
          {status === "pending" ? (
            <div className="mt-3 space-y-2">
              <div className="flex gap-2">
                <Button
                  size="sm"
                  disabled={decisionMutation.isPending}
                  onClick={() => decide("execute")}
                >
                  执行
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={decisionMutation.isPending}
                  onClick={() => decide("discard")}
                >
                  丢弃
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => setRevising((value) => !value)}
                >
                  修改意见
                </Button>
              </div>
              {revising ? (
                <div className="flex gap-1.5">
                  <Input
                    value={feedback}
                    onChange={(event) => setFeedback(event.target.value)}
                    placeholder="输入修改意见，重新生成计划"
                    className="h-8 text-sm"
                    onKeyDown={(event) => {
                      if (event.key === "Enter" && feedback.trim()) {
                        decide("revise", feedback)
                      }
                    }}
                  />
                  <Button
                    size="sm"
                    disabled={decisionMutation.isPending || !feedback.trim()}
                    onClick={() => decide("revise", feedback)}
                  >
                    重新生成
                  </Button>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      </CollapsibleContent>
    </Collapsible>
  )
}
