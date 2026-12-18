"use client"

import { useState } from "react"

import { useExtension, useStreamContext } from "@langchain/react"

import { useThreadAnswerAgentsSessionIdAnswerPost } from "@/api/generated/agent/agent"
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
 * planAgent 的提问卡片：本轮 run 在 ask_user 工具里挂起，用户点选项或输入答案后
 * 调 `/agents/{id}/answer` 恢复同一轮。只在有 run 在跑时显示，run 结束后自动消失。
 */
export const AskUserCard = ({ sessionId }: { sessionId: string }) => {
  const stream = useStreamContext()
  const ask = useExtension<AskUserExtension>(stream, "ask_user")
  const answerMutation = useThreadAnswerAgentsSessionIdAnswerPost()
  const [answered, setAnswered] = useState<Record<string, string>>({})
  const [freeText, setFreeText] = useState("")

  if (!ask || answered[ask.question_id] || !stream.isLoading) return null

  const submitAnswer = (answer: string) => {
    const text = answer.trim()
    if (!text) return
    setAnswered((prev) => ({ ...prev, [ask.question_id]: text }))
    answerMutation.mutate({
      sessionId,
      data: { question_id: ask.question_id, answer: text },
    })
  }

  return (
    <div className="mt-3 rounded-lg border bg-card p-3">
      <p className="text-sm font-medium">{ask.question}</p>
      <div className="mt-2 flex flex-col gap-1.5">
        {ask.options.map((option) => (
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
      {ask.allow_free_text ? (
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
