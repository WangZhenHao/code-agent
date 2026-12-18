"use client"

import { Bot, PanelBottom, PanelLeft, PanelTop, Search } from "lucide-react"
import type { LucideIcon } from "lucide-react"

import {
  Empty,
  EmptyContent,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Kbd, KbdGroup } from "@/components/ui/kbd"
import { Spinner } from "@/components/ui/spinner"
import type { WsPushParams } from "@/lib/ws/generated/contract"

interface Shortcut {
  icon: LucideIcon
  label: string
  mac: [string, string]
  win: [string, string]
}

const SHORTCUTS: Shortcut[] = [
  {
    icon: Search,
    label: "快速检索代码内容",
    mac: ["⌘", "K"],
    win: ["Ctrl", "K"],
  },
  {
    icon: PanelLeft,
    label: "切换文件目录可见性",
    mac: ["⌘", "B"],
    win: ["Alt", "B"],
  },
  {
    icon: PanelBottom,
    label: "切换底部面板可见性",
    mac: ["⌘", "J"],
    win: ["Alt", "J"],
  },
  {
    icon: PanelTop,
    label: "打开新的默认标签页",
    mac: ["⌘", "N"],
    win: ["Alt", "N"],
  },
]

type SetupSnapshot = WsPushParams["web.setup_status_changed"]

/** 安装依赖 / 启动服务阶段的标题。按阶段和状态给出用户能看懂的一句话。 */
const setupTitle = (setup: SetupSnapshot) => {
  if (setup.stage === "dependencies") {
    if (setup.status === "running") return "正在安装依赖…"
    if (setup.status === "success") return "依赖安装完成，等待启动服务"
    return "依赖安装失败"
  }
  if (setup.status === "running") return "正在启动预览服务…"
  if (setup.status === "success") return "预览服务已启动"
  return "预览服务启动失败"
}

/**
 * 预览未就绪时的占位：点阵背景 + 空态（快捷键提示）。
 * `ready` 为 true 表示服务已起但地址还没拿到，文案从「准备中」换成「已就绪」。
 * `setup` 是 agent 装依赖/起服务的即时进度（WS 推送，不落库）；有它时优先展示，
 * 失败原因额外占一行。
 */
const PreviewLoading = ({
  ready,
  setup,
}: {
  ready: boolean
  setup?: SetupSnapshot | null
}) => {
  const title = setup ? setupTitle(setup) : ready ? "预览已就绪" : "预览准备中"
  const busy = !setup || setup.status === "running"
  return (
    <div className="relative min-h-0 flex-1 overflow-hidden bg-background">
      {/* 点阵背景 */}
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0 bg-[radial-gradient(var(--border)_1px,transparent_1px)] mask-[radial-gradient(ellipse_at_center,black_35%,transparent_78%)] bg-size-[16px_16px]"
      />
      <div className="relative flex size-full items-center justify-center px-6">
        <Empty className="border-0">
          <EmptyHeader>
            <EmptyMedia>
              <Bot className="size-7 stroke-[1.5] text-foreground" />
            </EmptyMedia>
            <EmptyTitle className="flex items-center gap-1.5 text-muted-foreground">
              {title}
              {busy ? <Spinner className="size-3.5" /> : null}
            </EmptyTitle>
            {setup?.status === "failed" && setup.message ? (
              <p className="line-clamp-3 max-w-xs text-center text-xs break-all text-muted-foreground/80">
                {setup.message}
              </p>
            ) : null}
          </EmptyHeader>

          <EmptyContent className="max-w-xs gap-3">
            {SHORTCUTS.map(({ icon: Icon, label, mac, win }) => (
              <div key={label} className="flex w-full items-center gap-3">
                <Icon className="size-4 shrink-0 text-muted-foreground" />
                <KbdGroup className="min-w-16 flex-col items-stretch">
                  <div className="flex items-center gap-1">
                    <Kbd>{mac[0]}</Kbd>
                    <Kbd>{mac[1]}</Kbd>
                  </div>
                  <div className="flex items-center gap-1">
                    <Kbd>{win[0]}</Kbd>
                    <Kbd>{win[1]}</Kbd>
                  </div>
                </KbdGroup>
                <span className="ml-auto text-xs text-muted-foreground">
                  {label}
                </span>
              </div>
            ))}
          </EmptyContent>
        </Empty>
      </div>
    </div>
  )
}

export default PreviewLoading
