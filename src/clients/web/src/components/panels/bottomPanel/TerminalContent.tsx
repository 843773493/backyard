import { workspaceRequestKey, workspaceOwnerFromKey, type WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import TooltipButton from "../../overlays/TooltipButton";
import type { PanelToolbarControl, RenderPanelToolbar } from "./PanelToolbar";
import { useRef, useState, type CSSProperties } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import type { WorkspaceResourcesController } from "../../../hooks/workspace/useWorkspaceResources";
import type { ResourceAction, ResourceThreadRef, TerminalAppearanceChange, WorkspaceResourceDTO } from "../../../api/workspaceResources";
import { isStoppedTerminal, terminalIcon, terminalName, terminalRetentionLabel, TerminalViewer, type TerminalConnectionIntent, type TerminalViewerHandle } from "./TerminalViewer";
import { canEditTerminalAppearance, terminalActions, terminalCopyAction, terminalDeleteReason, terminalKeepAction, terminalStopActions } from "./terminalActions";
import { statusLabel } from "../../../state/display/resourceDisplay";

const terminalStatus = (status: string) => status === "completed" ? t("chat.tool.commandCompleted") : statusLabel(status);

interface TerminalContentProps {
  apiPort: number;
  controller: Omit<WorkspaceResourcesController, "openPersistentBrowser" | "isPersistentBrowserPending" | "setBrowserPolicy">;
  currentThread: ResourceThreadRef | null;
  onSource?: (source: ResourceThreadRef) => void;
  threadTargetUnavailable: boolean;
  workspaceId: WorkspaceRequestSelection | null;
  workspaceName: string;
  selectorItems?: WorkspaceResourceDTO[];
  selectedId: string | null;
  onSelect: (resourceId: string | null) => void;
  onReplaceSelection: (expectedId: string, replacementId: string | null) => void;
  onResourceOpened: (resource: WorkspaceResourceDTO) => void;
  showAll: boolean;
  onShowAll: (show: boolean) => void;
  renderToolbar: RenderPanelToolbar;
  showTerminalMenu: (anchor: { x: number; y: number }, actions: readonly Extract<PanelToolbarControl, { kind: "action" }>[]) => void;
  renderNameInput: (name: string, finish: (title?: string) => void) => React.ReactNode;
  pickTerminalIcon: () => Promise<string | undefined>;
  active?: boolean;
  connectionIntent?: TerminalConnectionIntent;
  onDragTerminal?: (entry: WorkspaceResourceDTO, transfer: DataTransfer) => void;
  onMoveToEditor?: (entry: WorkspaceResourceDTO) => Promise<void>;
}

/** 终端产品内容；标签、停靠和关闭由所在工作台提供。 */
export function TerminalContent({
  apiPort, controller, currentThread, onSource, threadTargetUnavailable, workspaceId, workspaceName,
  selectorItems, selectedId, onSelect, onReplaceSelection, onResourceOpened, showAll, onShowAll, renderToolbar, showTerminalMenu,
  renderNameInput, pickTerminalIcon, active = true, connectionIntent, onDragTerminal, onMoveToEditor,
}: TerminalContentProps) {
  const { items: entries, loading, isResourceBusy } = controller;
  const choices = selectorItems ?? entries;
  const emptyLabel = t(choices.length ? "bottom.terminal.editorOnly" : showAll ? "bottom.terminal.empty" : "bottom.terminal.emptyRetained");
  const [outputReloadToken, setOutputReloadToken] = useState(0);
  const onRefresh = () => setOutputReloadToken(token => token + 1);
  const [terminalListWidth, setTerminalListWidth] = useState<number | null>(null);
  const route = workspaceId && typeof workspaceId !== "string" ? workspaceRequestKey(workspaceId) : workspaceId;
  const [rename, setRename] = useState<{ route: string; id: string; revision: number } | null>(null);
  const editing = rename && active && rename.route === route && entries.find(entry =>
    entry.resource_id === rename.id && entry.owner_revision === rename.revision && canEditTerminalAppearance(entry, isResourceBusy(entry)));
  if (rename && !editing) setRename(null);
  const startRename = (entry: WorkspaceResourceDTO) => {
    if (route && canEditTerminalAppearance(entry, isResourceBusy(entry))) {
      setRename({ route, id: entry.resource_id, revision: entry.owner_revision });
    }
  };
  const changeAppearance = async (entry: WorkspaceResourceDTO, change: TerminalAppearanceChange) => {
    try { await controller.changeTerminalAppearance(entry, change); }
    catch { /* 控制器已显示修改错误并重读资源。 */ }
  };
  const resizingRef = useRef(false);
  const viewer = useRef<TerminalViewerHandle>(null);
  const selectedEntry = (selectedId === null ? entries[0] : entries.find(entry => entry.resource_id === selectedId)) ?? null;
  const listRef = useRef({ entries, isResourceBusy });
  listRef.current = { entries, isResourceBusy };
  const canRunTerminalAction = (resource: WorkspaceResourceDTO, action: ResourceAction) =>
    !threadTargetUnavailable && !isResourceBusy(resource) && resource.available_actions.includes(action);
  const deleteLabel = t("bottom.terminal.deleteTitle");
  const deleteBlockedReason = (resource: WorkspaceResourceDTO) =>
    terminalDeleteReason(resource, isResourceBusy(resource), threadTargetUnavailable);
  const selectedDeleteReason = selectedEntry ? deleteBlockedReason(selectedEntry) : undefined;
  const runTerminalAction = async (resource: WorkspaceResourceDTO, action: ResourceAction) => {
    if (action === "delete" ? deleteBlockedReason(resource) : !canRunTerminalAction(resource, action)) return;
    try {
      const result = await controller.runResourceAction(resource, action);
      if (action !== "delete" || result.status !== "deleted") return;
      connectionIntent?.setDisconnected(resource.resource_id, false);
      const index = entries.findIndex(entry => entry.resource_id === resource.resource_id);
      const current = listRef.current;
      const adjacent = [...entries.slice(index + 1), ...entries.slice(0, index).reverse()];
      const next = adjacent.find(entry => !current.isResourceBusy(entry)
        && current.entries.some(item => item.resource_id === entry.resource_id));
      onReplaceSelection(resource.resource_id, next?.resource_id ?? null);
    } catch { /* 控制器已显示 owner 原始错误并重读资源。 */ }
  };
  const keepTerminal = (entry: WorkspaceResourceDTO) =>
    terminalKeepAction(entry, !canRunTerminalAction(entry, "promote"), () => runTerminalAction(entry, "promote"));
  const createTerminal = async (scope: "thread" | "workspace") => {
    if (!workspaceId || threadTargetUnavailable || (scope === "thread" && !currentThread)) return;
    try {
      onResourceOpened(await controller.createResource(scope === "thread" ? currentThread : null, scope));
    }
    catch { /* controller 已显示创建错误并重新读取工作区清单。 */ }
  };

  const openTerminalMenu = (entry: WorkspaceResourceDTO, anchor: { x: number; y: number }) => {
    const actions = terminalActions(entry, {
      workspace: workspaceId,
      viewer: selectedEntry?.resource_id === entry.resource_id ? viewer.current : null,
      runFrame: (id, action) => {
        const target = viewer.current;
        if (!target || target.workspace !== workspaceId) throw new Error(t("workbench.resource.sourceMismatch"));
        target.run(id, action);
      },
      refresh: () => {
        if (!listRef.current.entries.some(item => item.resource_id === entry.resource_id)) throw new Error(t("workbench.resource.referenceTargetMissing"));
        onSelect(entry.resource_id);
        onRefresh();
      }, busy: isResourceBusy(entry), targetUnavailable: threadTargetUnavailable,
      runResource: action => runTerminalAction(entry, action),
      changeAppearance: change => changeAppearance(entry, change),
      rename: () => startRename(entry), pickIcon: pickTerminalIcon,
    });
    const source = entry.source_thread;
    if (source && onSource) actions.push({ id: "source", group: 2, kind: "action", label: t("bottom.browser.source"),
      run: () => onSource(source) });
    if (onMoveToEditor) actions.push({ id: "moveToEditor", group: 2, kind: "action", label: t("bottom.terminal.moveToEditor"),
      run: () => onMoveToEditor(entry) });
    showTerminalMenu(anchor, actions.sort((a, b) => (a.group ?? 0) - (b.group ?? 0)));
  };

  const startListResize = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    resizingRef.current = true;
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const resizeTerminalList = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!resizingRef.current) {
      return;
    }
    const bounds = event.currentTarget.parentElement!.getBoundingClientRect();
    const nextWidth = Math.min(460, bounds.width - 127, Math.max(40, bounds.right - event.clientX));
    setTerminalListWidth(nextWidth);
  };

  const stopListResize = (event: React.PointerEvent<HTMLDivElement>) => {
    resizingRef.current = false;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  return (
    <>
      {renderToolbar([
        { id: 'terminal', kind: 'select', primary: true, label: selectedEntry ? terminalName(selectedEntry) : t("bottom.terminal.list"), value: selectedEntry?.resource_id ?? '',
          search: { label: t("bottom.terminal.searchList") },
          options: choices.map((entry, index) => ({ value: entry.resource_id,
            label: `${index + 1}. ${terminalName(entry)} · ${entries.includes(entry) ? terminalStatus(entry.status) : t("bottom.terminal.editorLocation")}` })),
          disabled: choices.length === 0, onChange: onSelect },
        { id: 'create', kind: 'action', primary: true, label: t("bottom.terminal.create"), icon: 'add',
          tooltip: threadTargetUnavailable ? t("bottom.terminal.attach.threadTargetUnavailable") : undefined,
          disabled: controller.isCreatePending || !workspaceId || threadTargetUnavailable,
          run: () => createTerminal('workspace'),
          alternatives: currentThread && !threadTargetUnavailable
            ? [{ label: t("bottom.terminal.createThread"), run: () => createTerminal('thread') }] : undefined },
        ...(selectedEntry && route ? [terminalCopyAction(workspaceOwnerFromKey(route), selectedEntry)] : []),
        { id: 'refresh', group: 1, kind: 'action', label: t("bottom.terminal.refresh"), icon: 'refresh', disabled: loading, run: () => controller.refresh() },
        { id: 'terminalScope', group: 1, kind: 'action', label: t("bottom.terminal.showAll"), checked: showAll,
          run: () => onShowAll(!showAll) },
        ...(selectedEntry ? [
          ...(selectedEntry.retention_scope === 'thread' ? [keepTerminal(selectedEntry)] : []),
          ...terminalStopActions(selectedEntry, isResourceBusy(selectedEntry) || !!threadTargetUnavailable,
            () => runTerminalAction(selectedEntry, 'stop')),
          { id: 'delete', kind: 'action' as const, primary: true, label: deleteLabel, icon: 'trash',
            tooltip: selectedDeleteReason, disabled: Boolean(selectedDeleteReason), run: () => runTerminalAction(selectedEntry, 'delete') },
        ] : []),
      ])}

      <div className="terminal-panel-content">
        <TerminalViewer ref={viewer} entry={active ? selectedEntry : null} apiPort={apiPort} workspaceId={workspaceId}
          connectionIntent={connectionIntent}
          error={controller.error} threadTargetUnavailable={threadTargetUnavailable} outputReloadToken={outputReloadToken}>
          <div className="terminal-panel-viewer-empty">
            {selectedId && !loading ? <strong className="bkyd-error-notice" role="alert">{t("bottom.terminal.selectedMissing", selectedId)}</strong>
              : <strong>{loading ? t("bottom.terminal.loading") : emptyLabel}</strong>}
          </div>
        </TerminalViewer>

        <div
          className="terminal-panel-sash"
          role="separator"
          aria-label={t("bottom.terminal.resizeList")}
          aria-orientation="vertical"
          tabIndex={0}
          onPointerDown={startListResize}
          onPointerMove={resizeTerminalList}
          onPointerUp={stopListResize}
          onPointerCancel={stopListResize}
          onKeyDown={event => {
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            event.preventDefault();
            const contentWidth = event.currentTarget.parentElement!.clientWidth;
            setTerminalListWidth(width => Math.min(460, contentWidth - 127, Math.max(40, (width ?? 180) + (event.key === 'ArrowLeft' ? 20 : -20))));
          }}
        />

        <aside
          className="terminal-panel-list"
          aria-label={`${t("bottom.terminal.list")} · ${workspaceName} · ${t("bottom.terminal.count", entries.length)}`}
          style={{ flex: `0 1 ${terminalListWidth ?? 180}px` }}
        >
          <div className="terminal-panel-list-scroll">
            {entries.map((entry) => {
              const reason = deleteBlockedReason(entry);
              const icon = terminalIcon(entry);
              const defaultIcon = isStoppedTerminal(entry.status) ? "debug-stop" : "terminal";
              return <div key={entry.resource_id} data-resource-id={entry.resource_id}
                className={`terminal-panel-list-row${entry.resource_id === selectedEntry?.resource_id ? " active" : ""}`}
                onContextMenu={event => { event.preventDefault(); openTerminalMenu(entry, { x: event.clientX, y: event.clientY }); }}>
              <TooltipButton
                type="button"
                className={`terminal-panel-list-item${entry.resource_id === selectedEntry?.resource_id ? " active" : ""}`}
                aria-pressed={entry.resource_id === selectedEntry?.resource_id}
                onClick={() => onSelect(entry.resource_id)}
                draggable={Boolean(onDragTerminal)}
                onDragStart={onDragTerminal && (event => onDragTerminal(entry, event.dataTransfer))}
                onKeyDown={event => {
                  if (event.key === "F2") {
                    event.preventDefault();
                    event.stopPropagation();
                    startRename(entry);
                    return;
                  }
                  if (event.key !== "Delete" || reason) return;
                  event.preventDefault();
                  void runTerminalAction(entry, "delete");
                }}
                tooltip={[terminalName(entry), terminalStatus(entry.status),
                  terminalRetentionLabel(entry.retention_scope),
                  ...(typeof entry.metadata?.exit_code === "number" ? [`${t("resources.metadata.exitCode")} ${entry.metadata.exit_code}`] : []),
                ].join(' · ')}
              >
                <span className={`codicon codicon-${defaultIcon}${icon === defaultIcon ? "" : " terminal-panel-list-custom-icon"}`} data-terminal-icon={icon}
                  style={icon === defaultIcon ? undefined : {
                    "--bkyd-terminal-icon-content": `var(--vscode-icon-${icon}-content, var(--vscode-icon-${defaultIcon}-content))`,
                    "--bkyd-terminal-icon-font": `var(--vscode-icon-${icon}-font-family, codicon)`,
                  } as CSSProperties} aria-hidden="true" />
                <span className="terminal-panel-list-copy">
                  <span className="terminal-panel-list-name">
                    {terminalName(entry)}
                  </span>
                  <span className="terminal-panel-list-status">{terminalStatus(entry.status)}</span>
                </span>
              </TooltipButton>
              {editing === entry ? renderNameInput(terminalName(entry), value => {
                setRename(null);
                const title = value?.trim();
                if (title && title !== terminalName(entry)) void changeAppearance(entry, { title });
              }) : <>
              <TooltipButton type="button" className="terminal-panel-list-action terminal-panel-list-more"
                aria-label={`${t("bottom.terminal.more")} · ${terminalName(entry)}`}
                tooltip={t("bottom.terminal.more")} aria-haspopup="menu" onClick={event => {
                  const bounds = event.currentTarget.getBoundingClientRect();
                  openTerminalMenu(entry, { x: bounds.left, y: bounds.bottom });
                }}>
                <span className="codicon codicon-ellipsis" aria-hidden="true" />
              </TooltipButton>
              </>}
              </div>;
            })}
          </div>
        </aside>
      </div>
    </>
  );
}
