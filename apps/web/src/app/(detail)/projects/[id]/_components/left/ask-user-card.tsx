"use client"

import { useEffect, useMemo, useRef, useState } from "react"

import { useExtension, useStreamContext } from "@langchain/react"
import { useQueryClient } from "@tanstack/react-query"

import {
  getThreadQuestionAgentsSessionIdQuestionGetQueryKey,
  useThreadAnswerAgentsSessionIdAnswerPost,
  useThreadQuestionAgentsSessionIdQuestionGet,
} from "@/api/generated/agent/agent"
import type { AskUserQuestion } from "@/api/generated/model/askUserQuestion"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"

/** 后端 ask_user 工具发出的 `custom:ask_user` 事件 payload（见 agents/tools/plan.py）。 */
type AskUserExtension = {
  kind: "ask_user"
  question_id: string
  questions: AskUserQuestion[]
}

/**
 * planAgent 的提问卡片：按 tab 逐个展示 ask_user 带来的问题，答完一题切到下一题，
 * 最后一题显示提交按钮，统一提交全部答案。
 *
 * 提问通过 LangGraph `interrupt()` 挂起在 checkpoint 里，所以卡片状态以
 * `GET /agents/{id}/question` 为准（刷新后也能恢复）；`custom:ask_user` 事件
 * 只用来触发一次 refetch。提交后调 `/agents/{id}/answer`，后端以
 * `Command(resume={question_id, answers})` 恢复被中断的图。
 */
export const AskUserCard = ({ sessionId }: { sessionId: string }) => {
  const stream = useStreamContext()
  const queryClient = useQueryClient()
  const askEvent = useExtension<AskUserExtension>(stream, "ask_user")
  const questionQuery = useThreadQuestionAgentsSessionIdQuestionGet(sessionId, {
    query: { staleTime: 0, refetchOnMount: "always" },
  })
  const answerMutation = useThreadAnswerAgentsSessionIdAnswerPost()
  const [answers, setAnswers] = useState<Record<string, string>>({})
  const [submittedFor, setSubmittedFor] = useState<string | null>(null)
  const [activeId, setActiveId] = useState<string | null>(null)

  // queryKey 必须稳定：每次渲染新建数组会让下面的 effect 跟着每条 SSE 事件重跑，
  // 变成 invalidate → refetch → 重渲染 → 再 invalidate 的无限请求循环。
  const queryKey = useMemo(
    () => getThreadQuestionAgentsSessionIdQuestionGetQueryKey(sessionId),
    [sessionId]
  )
  // 同一个 question_id 只触发一次拉取；新问题（id 变化）才再拉。
  const handledQuestionIdRef = useRef<string | null>(null)

  // 新问题到达 / 图恢复后都可能改变挂起状态，事件到了就拉一次最新问题。
  useEffect(() => {
    const questionId = askEvent?.question_id
    if (!questionId || handledQuestionIdRef.current === questionId) return
    handledQuestionIdRef.current = questionId
    void queryClient.invalidateQueries({ queryKey })
  }, [askEvent?.question_id, queryClient, queryKey])

  const pending = questionQuery.data?.pending
  if (
    !pending ||
    pending.kind !== "ask_user" ||
    !pending.question_id ||
    submittedFor === pending.question_id
  ) {
    return null
  }

  const questions = pending.questions ?? []
  if (questions.length === 0) return null

  const firstId = questions[0].id
  const currentId =
    activeId && questions.some((q) => q.id === activeId) ? activeId : firstId
  const currentIndex = Math.max(
    0,
    questions.findIndex((q) => q.id === currentId)
  )
  const isLast = currentIndex === questions.length - 1
  const currentAnswer = answers[currentId] ?? ""
  const allAnswered = questions.every((q) => (answers[q.id] ?? "").trim())
  const setAnswer = (id: string, value: string) =>
    setAnswers((prev) => ({ ...prev, [id]: value }))

  const submit = () => {
    if (!allAnswered || !pending.question_id) return
    const questionId = pending.question_id
    setSubmittedFor(questionId)
    setActiveId(null)
    setAnswers({})
    answerMutation.mutate(
      { sessionId, data: { question_id: questionId, answers } },
      {
        onSettled: () => {
          void queryClient.invalidateQueries({ queryKey })
        },
      }
    )
  }

  return (
    <div className="mt-3 rounded-lg border bg-card p-3">
      <Tabs value={currentId} onValueChange={setActiveId} className="gap-3">
        <TabsList className="w-full">
          {questions.map((q, index) => (
            <TabsTrigger key={q.id} value={q.id}>
              问题 {index + 1}
            </TabsTrigger>
          ))}
        </TabsList>
        {questions.map((q) => {
          const current = answers[q.id] ?? ""
          const options = q.options ?? []
          return (
            <TabsContent key={q.id} value={q.id}>
              <p className="text-sm font-medium">{q.question}</p>
              <div className="mt-1.5 flex flex-col gap-1.5">
                {options.map((option) => (
                  <Button
                    key={option}
                    variant={current === option ? "default" : "outline"}
                    size="sm"
                    className="h-auto justify-start py-1.5 text-left whitespace-normal"
                    disabled={answerMutation.isPending}
                    onClick={() => setAnswer(q.id, option)}
                  >
                    {option}
                  </Button>
                ))}
                {q.allow_free_text !== false ? (
                  <Input
                    value={options.includes(current) ? "" : current}
                    onChange={(event) => setAnswer(q.id, event.target.value)}
                    placeholder="或输入你的选择"
                    className="h-8 text-sm"
                  />
                ) : null}
              </div>
            </TabsContent>
          )
        })}
      </Tabs>
      <div className="mt-3 flex justify-end gap-2">
        {currentIndex > 0 ? (
          <Button
            size="sm"
            variant="outline"
            disabled={answerMutation.isPending}
            onClick={() => setActiveId(questions[currentIndex - 1].id)}
          >
            上一题
          </Button>
        ) : null}
        {isLast ? (
          <Button
            size="sm"
            disabled={!allAnswered || answerMutation.isPending}
            onClick={submit}
          >
            提交
          </Button>
        ) : (
          <Button
            size="sm"
            disabled={!currentAnswer.trim() || answerMutation.isPending}
            onClick={() => setActiveId(questions[currentIndex + 1].id)}
          >
            下一题
          </Button>
        )}
      </div>
    </div>
  )
}
