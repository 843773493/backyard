import { useEffect, useRef, useState, type DragEvent } from "react";
import { t } from "../../../../shared/core/i18n/index.js";

import type { WorkspaceAuxiliaryTab } from "./WorkspaceAuxiliaryPanel";
import TooltipButton from "../overlays/TooltipButton";

interface WorkspaceEditorHeaderProps {
  auxiliaryTab: WorkspaceAuxiliaryTab;
  tabOrder: ReadonlyArray<WorkspaceAuxiliaryTab>;
  focusSelectedTab?: boolean;
  onSelectAuxiliaryTab: (tab: WorkspaceAuxiliaryTab) => void;
  onReorderAuxiliaryTabs: (tabOrder: WorkspaceAuxiliaryTab[]) => void;
}

const WORKSPACE_COMPONENT_OPTIONS: ReadonlyArray<{
  tab: WorkspaceAuxiliaryTab;
  label: string;
  description: string;
  icon: string;
}> = [
  {
    tab: "files",
    label: t("workspace.editor.files"),
    description: t("workspace.editor.filesDescription"),
    icon: "codicon-file-directory",
  },
  {
    tab: "changes",
    label: t("workspace.editor.changes"),
    description: t("workspace.editor.changesDescription"),
    icon: "codicon-diff",
  },
  {
    // 保持用户已保存的布局标识，展示范围为会话关联任务。
    tab: "goal",
    label: t("workspace.editor.tasks"),
    description: t("workspace.editor.tasksDescription"),
    icon: "codicon-checklist",
  },
  {
    tab: "debug",
    label: t("workspace.editor.debug"),
    description: t("workspace.editor.debugDescription"),
    icon: "codicon-debug-alt",
  },
  {
    tab: "resources",
    label: t("workspace.editor.runtimeAndConnections"),
    description: t("workspace.editor.runtimeAndConnectionsDescription"),
    icon: "codicon-server-process",
  },
  {
    tab: "threads",
    label: t("workspace.editor.threads"),
    description: t("workspace.editor.threadsDescription"),
    icon: "codicon-git-branch",
  },
];

export function orderedWorkspaceTabs(tabOrder: ReadonlyArray<WorkspaceAuxiliaryTab>) {
  return tabOrder.flatMap(tab => {
    const option = WORKSPACE_COMPONENT_OPTIONS.find(candidate => candidate.tab === tab);
    return option ? [option] : [];
  });
}

export default function WorkspaceEditorHeader({
  auxiliaryTab,
  tabOrder,
  focusSelectedTab,
  onSelectAuxiliaryTab,
  onReorderAuxiliaryTabs,
}: WorkspaceEditorHeaderProps) {
  const tabsRef = useRef<HTMLElement>(null);
  const draggedTabRef = useRef<WorkspaceAuxiliaryTab | null>(null);
  const [dropTargetTab, setDropTargetTab] = useState<WorkspaceAuxiliaryTab | null>(null);

  useEffect(() => {
    tabsRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [auxiliaryTab]);

  const handleDragStart = (
    event: DragEvent<HTMLButtonElement>,
    tab: WorkspaceAuxiliaryTab,
  ) => {
    draggedTabRef.current = tab;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", tab);
  };

  const handleDragOver = (
    event: DragEvent<HTMLButtonElement>,
    tab: WorkspaceAuxiliaryTab,
  ) => {
    if (!draggedTabRef.current || draggedTabRef.current === tab) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    setDropTargetTab(tab);
  };

  const handleDrop = (
    event: DragEvent<HTMLButtonElement>,
    targetTab: WorkspaceAuxiliaryTab,
  ) => {
    event.preventDefault();
    const sourceTab = draggedTabRef.current;
    if (!sourceTab || sourceTab === targetTab) return;

    const nextOrder = [...tabOrder];
    const sourceIndex = nextOrder.indexOf(sourceTab);
    const targetIndex = nextOrder.indexOf(targetTab);
    if (sourceIndex < 0 || targetIndex < 0) return;
    nextOrder.splice(sourceIndex, 1);
    nextOrder.splice(nextOrder.indexOf(targetTab), 0, sourceTab);
    onReorderAuxiliaryTabs(nextOrder);
  };

  const handleDragEnd = () => {
    draggedTabRef.current = null;
    setDropTargetTab(null);
  };

  return (
    <header className="workspace-editor-header" aria-label={t("workspace.editor.auxiliaryComponents")}>
      <nav ref={tabsRef} className="workspace-component-tabs" role="tablist" aria-label={t("workspace.editor.auxiliaryComponentTabs")}>
        {orderedWorkspaceTabs(tabOrder).map((option) => (
          <TooltipButton
            type="button"
            role="tab"
            draggable
            autoFocus={focusSelectedTab && auxiliaryTab === option.tab}
            className={`workspace-component-tab button-with-icon${auxiliaryTab === option.tab ? " active" : ""}${dropTargetTab === option.tab ? " drop-target" : ""}`}
            aria-selected={auxiliaryTab === option.tab}
            aria-label={option.label}
            tooltip={option.description}
            key={option.tab}
            onClick={() => onSelectAuxiliaryTab(option.tab)}
            onDragStart={(event) => handleDragStart(event, option.tab)}
            onDragOver={(event) => handleDragOver(event, option.tab)}
            onDrop={(event) => handleDrop(event, option.tab)}
            onDragEnd={handleDragEnd}
          >
            <span className={`codicon ${option.icon}`} aria-hidden="true" />
            <span className="button-label">{option.label}</span>
          </TooltipButton>
        ))}
      </nav>
    </header>
  );
}
