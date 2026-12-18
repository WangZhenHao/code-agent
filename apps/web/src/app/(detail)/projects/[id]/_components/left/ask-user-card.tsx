"use client"

import { useEffect, useState } from "react"

import { useExtension, useStreamContext } from "@langchain/react"
import { useQueryClient } from "@tanstack/react-query"

import {
  getThreadQuestionAgentsSessionIdQuestionGetQueryKey,
  useThreadAnswerAgentsSessionIdAnswerPost,
  useThreadQuestionAgentsSessionIdQuestionGet,
} from "@/api/generated/agent/agent"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"

/** 后端 ask_user 工具发出的 `custom:ask_user` 事件 payload（见 agents/tools/plan.py）。 */
type AskUserExtension = {
  question_id: string
  question: string
  options: string[]
  allow_free_text: boolean
}

/**
 * planAgent 的提问卡片。
 *
 * 提问通过 LangGraph `interrupt()` 挂起在 checkpoint 里，所以卡片状态以
 * `GET /agents/{id}/question` 为准（刷新后也能恢复）；`custom:ask_user` 事件
 * 只用来触发一次 refetch。用户选择后调 `/agents/{id}/answer`，后端以
 * `Command(resume=answer)` 恢复被中断的图，同一轮继续输出。
 */
export const AskUserCard = ({ sessionId }: { sessionId: string }) => {
  const stream = useStreamContext()
  const queryClient = useQueryClient()
  const askEvent = useExtension<AskUserExtension>(stream, "ask_user")
  const questionQuery = useThreadQuestionAgentsSessionIdQuestionGet(sessionId, {
    query: { staleTime: 0, refetchOnMount: "always" },
  })
  const answerMutation = useThreadAnswerAgentsSessionIdAnswerPost()
  const [answered, setAnswered] = useState<Record<string, string>>({})
  const [freeText, setFreeText] = useState("")

  const queryKey =
    getThreadQuestionAgentsSessionIdQuestionGetQueryKey(sessionId)

  // 新问题到达 / 图恢复后都可能改变挂起状态，事件到了就拉一次最新问题。
  useEffect(() => {
    if (!askEvent?.question_id) return
    void queryClient.invalidateQueries({ queryKey })
  }, [askEvent?.question_id, queryClient, queryKey])

  const pending = questionQuery.data?.question ?? null
  if (!pending || answered[pending.question_id]) return null

  const submitAnswer = (answer: string) => {
    const text = answer.trim()
    if (!text) return
    setAnswered((prev) => ({ ...prev, [pending.question_id]: text }))
    answerMutation.mutate(
      {
        sessionId,
        data: { question_id: pending.question_id, answer: text },
      },
      {
        onSettled: () => {
          void queryClient.invalidateQueries({ queryKey })
        },
      }
    )
  }

  return (
    <div className="mt-3 rounded-lg border bg-card p-3">
      <p className="text-sm font-medium">{pending.question}</p>
      <div className="mt-2 flex flex-col gap-1.5">
        {(pending.options ?? []).map((option) => (
          <Button
            key={option}
            variant="outline"
            size="sm"
            className="h-auto justify-start py-1.5 text-left whitespace-normal"
            disabled={answerMutation.isPending}
            onClick={() => submitAnswer(option)}
          >
            {option}
          </Button>
        ))}
      </div>
      {pending.allow_free_text ? (
        <div className="mt-2 flex gap-1.5">
          <Input
            value={freeText}
            onChange={(event) => setFreeText(event.target.value)}
            placeholder="或输入你的选择"
            className="h-8 text-sm"
            onKeyDown={(event) => {
              if (event.key === "Enter") submitAnswer(freeText)
            }}
          />
          <Button
            size="sm"
            disabled={answerMutation.isPending || !freeText.trim()}
            onClick={() => submitAnswer(freeText)}
          >
            确定
          </Button>
        </div>
      ) : null}
    </div>
  )
}
