import type { WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import type { PanelToolbarControl, RenderPanelToolbar } from "./PanelToolbar";
import { useRef, useState, type CSSProperties } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import type { WorkspaceResourcesController } from "../../../hooks/workspace/useWorkspaceResources";
import type { ResourceAction, ResourceThreadRef, WorkspaceResourceDTO } from "../../../api/workspaceResources";
import { isStoppedTerminal, terminalIcon, terminalName, terminalRetentionLabel, TerminalViewer, type TerminalConnectionIntent, type TerminalViewerHandle } from "./TerminalViewer";
import { terminalActions, terminalDeleteReason, terminalKeepAction } from "./terminalActions";
import { statusLabel } from "../../../state/display/resourceDisplay";
import { currentThreadAttachOption } from "../../../state/display/workspaceResourceDisplay";
import { formatLocalTime } from "../../../utils/format";

const terminalStatus = (status: string) => status === "completed" ? t("chat.tool.commandCompleted") : statusLabel(status);

interface TerminalContentProps {
  apiPort: number;
  controller: Omit<WorkspaceResourcesController, "openPersistentBrowser" | "isPersistentBrowserPending" | "setBrowserPolicy">;
  currentThread: ResourceThreadRef | null;
  threadTargetUnavailable: boolean;
  workspaceId: WorkspaceRequestSelection | null;
  workspaceName: string;
  selectedId: string | null;
  onSelect: (resourceId: string | null) => void;
  onReplaceSelection: (expectedId: string, replacementId: string | null) => void;
  onResourceOpened: (resource: WorkspaceResourceDTO) => void;
  showAll: boolean;
  onShowAll: (show: boolean) => void;
  renderToolbar: RenderPanelToolbar;
  showTerminalMenu: (anchor: { x: number; y: number }, actions: readonly Extract<PanelToolbarControl, { kind: "action" }>[]) => void;
  inputTerminalName: (name: string) => Promise<string | undefined>;
  pickTerminalIcon: () => Promise<string | undefined>;
  active?: boolean;
  connectionIntent?: TerminalConnectionIntent;
  onDragTerminal?: (entry: WorkspaceResourceDTO, transfer: DataTransfer) => void;
  onMoveToEditor?: (entry: WorkspaceResourceDTO) => Promise<void>;
}

/** 终端产品内容；标签、停靠和关闭由所在工作台提供。 */
export function TerminalContent({
  apiPort, controller, currentThread, threadTargetUnavailable, workspaceId, workspaceName,
  selectedId, onSelect, onReplaceSelection, onResourceOpened, showAll, onShowAll, renderToolbar, showTerminalMenu,
  inputTerminalName, pickTerminalIcon, active = true, connectionIntent, onDragTerminal, onMoveToEditor,
}: TerminalContentProps) {
  const { items: entries, loading, isResourceBusy } = controller;
  const emptyLabel = t(showAll ? "bottom.terminal.empty" : "bottom.terminal.emptyRetained");
  const [outputReloadToken, setOutputReloadToken] = useState(0);
  const onRefresh = () => {
    setOutputReloadToken((token) => token + 1);
    void controller.refresh();
  };
  const [terminalListWidth, setTerminalListWidth] = useState<number | null>(null);
  const resizingRef = useRef(false);
  const viewer = useRef<TerminalViewerHandle>(null);
  const selectedEntry = (selectedId === null ? entries[0] : entries.find(entry => entry.resource_id === selectedId)) ?? null;
  const listRef = useRef({ entries, isResourceBusy });
  listRef.current = { entries, isResourceBusy };
  const attachOption = selectedEntry && currentThreadAttachOption(selectedEntry, currentThread);
  const canRunTerminalAction = (resource: WorkspaceResourceDTO, action: ResourceAction) =>
    !threadTargetUnavailable && !isResourceBusy(resource) && resource.available_actions.includes(action);
  const deleteLabel = t("bottom.terminal.deleteTitle");
  const deleteBlockedReason = (resource: WorkspaceResourceDTO) =>
    terminalDeleteReason(resource, isResourceBusy(resource), threadTargetUnavailable);
  const selectedDeleteReason = selectedEntry ? deleteBlockedReason(selectedEntry) : undefined;
  const runTerminalAction = async (resource: WorkspaceResourceDTO, action: ResourceAction, thread?: ResourceThreadRef) => {
    if (action === "delete" ? deleteBlockedReason(resource) : !canRunTerminalAction(resource, action)) return;
    try {
      const result = await controller.runResourceAction(resource, action, thread);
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
      onResourceOpened(await controller.createResource(currentThread, scope));
    }
    catch { /* controller 已显示创建错误并重新读取工作区清单。 */ }
  };

  const openTerminalMenu = (entry: WorkspaceResourceDTO, anchor: { x: number; y: number }) => {
    const actions = terminalActions(entry, {
      viewer: selectedEntry?.resource_id === entry.resource_id ? viewer.current : null,
      runFrame: (id, action) => {
        const target = viewer.current;
        if (!target || target.workspace !== workspaceId) throw new Error(t("workbench.resource.sourceMismatch"));
        target.run(id, action);
      },
      refresh: onRefresh, busy: isResourceBusy(entry), targetUnavailable: threadTargetUnavailable,
      runResource: action => runTerminalAction(entry, action),
      changeAppearance: async change => {
        try { await controller.changeTerminalAppearance(entry, change); }
        catch { /* 控制器已显示修改错误并重读资源。 */ }
      },
      inputName: inputTerminalName, pickIcon: pickTerminalIcon,
    });
    if (onMoveToEditor) actions.push({ id: "moveToEditor", kind: "action", label: t("bottom.terminal.moveToEditor"),
      run: () => onMoveToEditor(entry) });
    showTerminalMenu(anchor, actions);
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
        { id: 'terminal', kind: 'select', primary: true, label: t("bottom.terminal.list"), value: selectedEntry?.resource_id ?? '',
          search: { label: t("bottom.terminal.searchList") },
          options: entries.map(entry => ({ value: entry.resource_id, label: `${terminalName(entry)} · ${terminalStatus(entry.status)}` })),
          disabled: entries.length === 0, onChange: onSelect },
        { id: 'create', kind: 'action', primary: true, label: t("bottom.terminal.create"), icon: 'add',
          tooltip: threadTargetUnavailable ? t("bottom.terminal.attach.threadTargetUnavailable") : undefined,
          disabled: controller.isCreatePending || !workspaceId || threadTargetUnavailable,
          run: () => createTerminal('workspace'),
          alternatives: currentThread && !threadTargetUnavailable
            ? [{ label: t("bottom.terminal.createThread"), run: () => createTerminal('thread') }] : undefined },
        { id: 'refresh', kind: 'action', label: t("bottom.terminal.refresh"), icon: 'refresh', disabled: loading, run: onRefresh },
        { id: 'terminalScope', kind: 'action', label: t(showAll ? "bottom.terminal.showRetained" : "bottom.terminal.showAll"),
          run: () => onShowAll(!showAll) },
        ...(selectedEntry ? [
          ...(selectedEntry.retention_scope === 'thread' ? [keepTerminal(selectedEntry)] : []),
          { id: 'attach', kind: 'action' as const, label: attachOption === "associated" ? t("bottom.terminal.alreadyAssociated") : t("bottom.terminal.associate"), icon: 'link',
            disabled: attachOption !== "available" || threadTargetUnavailable || isResourceBusy(selectedEntry),
            run: () => currentThread ? runTerminalAction(selectedEntry, 'attach', currentThread) : undefined },
          { id: 'stop', kind: 'action' as const, label: t("bottom.terminal.stop"), icon: 'debug-stop',
            disabled: !canRunTerminalAction(selectedEntry, 'stop'), run: () => runTerminalAction(selectedEntry, 'stop') },
          { id: 'delete', kind: 'action' as const, primary: true, label: deleteLabel, icon: 'trash',
            tooltip: selectedDeleteReason, disabled: Boolean(selectedDeleteReason), run: () => runTerminalAction(selectedEntry, 'delete') },
          ...selectedEntry.thread_associations.map(ref => ({ id: `detach-${ref.session_id}-${ref.thread_id}`, kind: 'action' as const,
            label: `${t("bottom.terminal.detach")} · ${ref.session_id} / ${ref.thread_id}`, icon: 'unlink',
            disabled: !canRunTerminalAction(selectedEntry, 'detach'), run: () => runTerminalAction(selectedEntry, 'detach', ref) })),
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
              <button
                type="button"
                className={`terminal-panel-list-item${entry.resource_id === selectedEntry?.resource_id ? " active" : ""}`}
                aria-pressed={entry.resource_id === selectedEntry?.resource_id}
                onClick={() => onSelect(entry.resource_id)}
                draggable={Boolean(onDragTerminal)}
                onDragStart={onDragTerminal && (event => onDragTerminal(entry, event.dataTransfer))}
                onKeyDown={event => {
                  if (event.key !== "Delete" || reason) return;
                  event.preventDefault();
                  void runTerminalAction(entry, "delete");
                }}
                title={[String(entry.metadata?.title ?? entry.resource_id), terminalStatus(entry.status),
                  terminalRetentionLabel(entry.retention_scope),
                  ...(typeof entry.metadata?.exit_code === "number" ? [`${t("resources.metadata.exitCode")} ${entry.metadata.exit_code}`] : []),
                  ...entry.thread_associations.map(ref => `${ref.session_id} / ${ref.thread_id}`),
                  ...(entry.reclaim_at ? [t("bottom.terminal.reclaimAt", formatLocalTime(entry.reclaim_at))] : []),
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
              </button>
              <button type="button" className="terminal-panel-list-action terminal-panel-list-more"
                aria-label={`${t("bottom.terminal.more")} · ${terminalName(entry)}`}
                title={t("bottom.terminal.more")} aria-haspopup="menu" onClick={event => {
                  const bounds = event.currentTarget.getBoundingClientRect();
                  openTerminalMenu(entry, { x: bounds.left, y: bounds.bottom });
                }}>
                <span className="codicon codicon-ellipsis" aria-hidden="true" />
              </button>
              <button type="button" className="terminal-panel-list-action"
                aria-label={`${deleteLabel} · ${terminalName(entry)}`}
                title={reason ?? deleteLabel} disabled={Boolean(reason)} onClick={() => void runTerminalAction(entry, "delete")}>
                <span className="codicon codicon-trash" aria-hidden="true" />
              </button>
              </div>;
            })}
            {entries.length === 0 ? (
              <div className="terminal-panel-empty-list">
              {emptyLabel}
              </div>
            ) : null}
          </div>
        </aside>
      </div>
    </>
  );
}
