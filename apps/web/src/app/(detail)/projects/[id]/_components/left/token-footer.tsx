"use client"

import { Clock, Zap } from "lucide-react"
import type { TokenUsage } from "@/api/generated/model/tokenUsage"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"

const fmt = (value: number) => value.toLocaleString("zh-CN")

/**
 * 助手回复底部的用量摘要：一行总数，hover 展开明细。
 *
 * 数据来自两路、形状一致：历史是 `MessageItem.token`，实时是 `custom:usage`
 * 事件里的 `usage`。`duration` 是后端算的本轮耗时（毫秒），可选展示。
 */
export const TokenFooter = ({
  token,
  duration,
}: {
  token: TokenUsage
  duration?: number | null
}) => {
  if (!token || token.total_tokens <= 0) return null

  const durationMinutes =
    typeof duration === "number" && duration > 0
      ? (duration / 60000).toFixed(1)
      : null

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <div
          tabIndex={0}
          className="mt-1 inline-flex cursor-default items-center gap-2 rounded-sm font-mono text-xs text-muted-foreground outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <span className="inline-flex items-center gap-1">
            {fmt(token.total_tokens)}
            <Zap className="size-3" aria-hidden />
            <span className="sr-only">tokens</span>
          </span>
          {durationMinutes ? (
            <>
              <span className="text-muted-foreground/40">·</span>
              <span className="inline-flex items-center gap-1">
                <Clock className="size-3" aria-hidden />
                {durationMinutes}m
              </span>
            </>
          ) : null}
        </div>
      </TooltipTrigger>
      <TooltipContent
        side="top"
        align="start"
        sideOffset={6}
        className="w-44 flex-col items-stretch gap-1 px-3 py-2"
      >
        <div className="flex justify-between gap-4">
          <span className="opacity-70">输入</span>
          <span>{fmt(token.input_tokens)}</span>
        </div>
        <div className="flex justify-between gap-4">
          <span className="opacity-70">输出</span>
          <span>{fmt(token.output_tokens)}</span>
        </div>
        <div className="flex justify-between gap-4">
          <span className="opacity-70">缓存读取</span>
          <span>{fmt(token.cache_read_tokens)}</span>
        </div>
        <div className="flex justify-between gap-4">
          <span className="opacity-70">调用次数</span>
          <span>{fmt(token.llm_calls)}</span>
        </div>
        {durationMinutes ? (
          <div className="flex justify-between gap-4">
            <span className="opacity-70">耗时</span>
            <span>{durationMinutes} 分钟</span>
          </div>
        ) : null}
      </TooltipContent>
    </Tooltip>
  )
}
