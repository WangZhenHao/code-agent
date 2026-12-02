"use client"

import type { TokenUsage } from "@/api/generated/model/tokenUsage"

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

  return (
    <div className="group relative mt-1 inline-flex items-center gap-2 font-mono text-xs text-muted-foreground">
      <span>{fmt(token.total_tokens)} tokens</span>
      {typeof duration === "number" && duration > 0 ? (
        <>
          <span className="text-muted-foreground/40">·</span>
          <span>{(duration / 60000).toFixed(1)}m</span>
        </>
      ) : null}

      <div className="pointer-events-none absolute bottom-full left-0 z-10 mb-1 hidden w-44 flex-col gap-1 rounded-md border bg-popover px-3 py-2 text-popover-foreground shadow-md group-hover:flex">
        <div className="flex justify-between gap-4">
          <span className="text-muted-foreground">输入</span>
          <span>{fmt(token.input_tokens)}</span>
        </div>
        <div className="flex justify-between gap-4">
          <span className="text-muted-foreground">输出</span>
          <span>{fmt(token.output_tokens)}</span>
        </div>
        <div className="flex justify-between gap-4">
          <span className="text-muted-foreground">缓存读取</span>
          <span>{fmt(token.cache_read_tokens)}</span>
        </div>
        <div className="flex justify-between gap-4">
          <span className="text-muted-foreground">调用次数</span>
          <span>{fmt(token.llm_calls)}</span>
        </div>
      </div>
    </div>
  )
}
