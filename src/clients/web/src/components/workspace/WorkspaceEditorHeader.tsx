import { useLayoutEffect, useRef, useState, type DragEvent } from "react";
import { t } from "../../../../shared/core/i18n/index.js";

import type { WorkspaceAuxiliaryTab } from "./WorkspaceAuxiliaryPanel";
import AnchoredOverlay from "../overlays/AnchoredOverlay";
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

type WorkspaceTabOption = (typeof WORKSPACE_COMPONENT_OPTIONS)[number];

function tabContents(option: WorkspaceTabOption) {
  return <>
    <span className={`codicon ${option.icon}`} aria-hidden="true" />
    <span className="button-label">{option.label}</span>
  </>;
}

function WorkspaceTabOverflow({ options, auxiliaryTab, focusSelectedTab, onSelectAuxiliaryTab }: {
  options: WorkspaceTabOption[];
} & Pick<WorkspaceEditorHeaderProps, "auxiliaryTab" | "focusSelectedTab" | "onSelectAuxiliaryTab">) {
  const anchorRef = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const selectedIndex = options.findIndex(option => option.tab === auxiliaryTab);
  const label = t("workspace.editor.moreTabs", options[selectedIndex].label);

  return <>
    <TooltipButton ref={anchorRef} type="button" className="workspace-component-tab button-with-icon active"
      autoFocus={focusSelectedTab} aria-label={label} tooltip={open ? undefined : label}
      aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(value => !value)}>
      <span className="codicon codicon-ellipsis" aria-hidden="true" />
    </TooltipButton>
    <AnchoredOverlay open={open} anchorRef={anchorRef} placement="bottom-start" manageFocus
      initialFocus={selectedIndex} onClose={() => setOpen(false)}>
      <div className="agent-sessions-session-menu" role="menu" aria-label={t("workspace.editor.auxiliaryComponentTabs")}
        onKeyDown={event => {
          const { key } = event;
          if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(key)) return;
          event.preventDefault();
          const items = Array.from(event.currentTarget.querySelectorAll("button"));
          const index = items.findIndex(item => item === event.target);
          const next = key === "Home" ? 0 : key === "End" ? items.length - 1
            : (index + (key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
          items[next]?.focus();
        }}>
        {options.map(option => (
          <button key={option.tab} type="button" role="menuitemradio" aria-checked={auxiliaryTab === option.tab}
            onClick={() => { setOpen(false); onSelectAuxiliaryTab(option.tab); }}>
            <span className={`codicon ${auxiliaryTab === option.tab ? "codicon-check" : option.icon} agent-sessions-menu-item-icon`} aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{option.label}</span>
          </button>
        ))}
      </div>
    </AnchoredOverlay>
  </>;
}

export default function WorkspaceEditorHeader({
  auxiliaryTab,
  tabOrder,
  focusSelectedTab,
  onSelectAuxiliaryTab,
  onReorderAuxiliaryTabs,
}: WorkspaceEditorHeaderProps) {
  const headerRef = useRef<HTMLElement>(null);
  const fullMeasureRef = useRef<HTMLDivElement>(null);
  const iconMeasureRef = useRef<HTMLDivElement>(null);
  const draggedTabRef = useRef<WorkspaceAuxiliaryTab | null>(null);
  const [dropTargetTab, setDropTargetTab] = useState<WorkspaceAuxiliaryTab | null>(null);
  const [layout, setLayout] = useState<"full" | "icons" | "menu">("icons");
  const options = orderedWorkspaceTabs(tabOrder);

  useLayoutEffect(() => {
    const header = headerRef.current!;
    const full = fullMeasureRef.current!;
    const icons = iconMeasureRef.current!;
    // 测量行不占布局且不随展示模式变化，避免字体加载或拖动分栏时来回切换。
    const update = () => {
      const width = header.getBoundingClientRect().width;
      if (width === 0) return; // 隐藏的侧栏等实际展开后再测量。
      setLayout(width >= full.getBoundingClientRect().width ? "full"
        : width >= icons.getBoundingClientRect().width ? "icons" : "menu");
    };
    update();
    const observer = new ResizeObserver(update);
    [header, full, icons].forEach(element => observer.observe(element));
    return () => observer.disconnect();
  }, []);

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
    <header ref={headerRef} className="workspace-editor-header" aria-label={t("workspace.editor.auxiliaryComponents")}>
      <div className="workspace-component-tab-measures" aria-hidden="true">
        {(["full", "icons"] as const).map(mode => (
          <div key={mode} ref={mode === "full" ? fullMeasureRef : iconMeasureRef}
            className={`workspace-component-tabs ${mode}`}>
            {options.map(option => (
              <button key={option.tab} type="button" tabIndex={-1} className="workspace-component-tab button-with-icon">
                {tabContents(option)}
              </button>
            ))}
          </div>
        ))}
      </div>
      <nav className={`workspace-component-tabs ${layout}`} role={layout === "menu" ? undefined : "tablist"}
        aria-label={t("workspace.editor.auxiliaryComponentTabs")}>
        {layout === "menu" ? <WorkspaceTabOverflow options={options} auxiliaryTab={auxiliaryTab}
          focusSelectedTab={focusSelectedTab} onSelectAuxiliaryTab={onSelectAuxiliaryTab} /> : options.map((option) => (
          <TooltipButton
            type="button"
            role="tab"
            draggable
            autoFocus={focusSelectedTab && auxiliaryTab === option.tab}
            className={`workspace-component-tab button-with-icon${auxiliaryTab === option.tab ? " active" : ""}${dropTargetTab === option.tab ? " drop-target" : ""}`}
            aria-selected={auxiliaryTab === option.tab}
            aria-label={option.label}
            tooltip={layout === "icons" ? `${option.label} · ${option.description}` : option.description}
            key={option.tab}
            onClick={() => onSelectAuxiliaryTab(option.tab)}
            onDragStart={(event) => handleDragStart(event, option.tab)}
            onDragOver={(event) => handleDragOver(event, option.tab)}
            onDrop={(event) => handleDrop(event, option.tab)}
            onDragEnd={handleDragEnd}
          >
            {tabContents(option)}
          </TooltipButton>
        ))}
      </nav>
    </header>
  );
}
