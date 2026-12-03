"use client"

import { useMemo } from "react"
import { useParams } from "next/navigation"
import { useShallow } from "zustand/react/shallow"

import Header, { type TabItem } from "./header"
import Preview from "./preview"
import CodeEditor from "./code-editor"
import Filetree from "./file-tree"
import {
  PREVIEW_TAB,
  isCodeEditorTab,
  useProjectOperateHydrated,
  useProjectOperateStore,
} from "@/store/project-operate"

const Right = () => {
  const { id: projectId } = useParams<{ id: string }>()
  const isHydrated = useProjectOperateHydrated()
  const storeProjectId = useProjectOperateStore((state) => state.projectId)
  const { currentTab, tabList, showCodeFileTree, updateField, closeFile } =
    useProjectOperateStore(
      useShallow((state) => ({
        currentTab: state.operation.currentTab,
        tabList: state.operation.tabList,
        showCodeFileTree: state.operation.showCodeFileTree,
        updateField: state.updateField,
        closeFile: state.closeFile,
      }))
    )

  // 固定「预览」+ operation.tabList 里追加的文件 tab
  const tabs = useMemo<TabItem[]>(() => [PREVIEW_TAB, ...tabList], [tabList])

  const setTabHandle = (tab: string) => {
    updateField({ currentTab: tab })
  }

  const renderPanel = () => {
    if (!isHydrated) return null
    if (currentTab === "preview") return <Preview />
    if (isCodeEditorTab(currentTab)) {
      // 文件 tab 的 label 就是路径，内容挂在 item 上
      const tab = tabList.find((item) => item.value === currentTab)
      if (!tab) return null
      return <CodeEditor path={tab.label} content={tab.content ?? ""} />
    }
    return null
  }

  // store 里的数据还属于上一个项目（syncProject 尚未生效）：先不渲染，
  // 避免切换项目时闪一帧旧项目的 tab 和文件内容。
  if (storeProjectId !== projectId) return null

  return (
    <div className="flex flex-1 py-2 pr-2">
      {isHydrated && showCodeFileTree && <Filetree />}
      <div className="flex flex-1 flex-col">
        <Header
          tabList={tabs}
          tab={currentTab}
          setTab={setTabHandle}
          closeTab={closeFile}
        />
        {renderPanel()}
      </div>
    </div>
  )
}

export default Right
