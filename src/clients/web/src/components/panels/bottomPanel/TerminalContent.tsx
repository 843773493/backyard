import type { WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import type { PanelToolbarControl, RenderPanelToolbar } from "./PanelToolbar";
import { useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import type { WorkspaceResourcesController } from "../../../hooks/workspace/useWorkspaceResources";
import type { ResourceAction, ResourceThreadRef, WorkspaceResourceDTO } from "../../../api/workspaceResources";
import { TerminalOutput } from "./TerminalOutput";
import { buildGatewayAttachUrl } from "../../../utils/attachUrls";
import { errorMessage } from "../../../utils/errorMessage";
import { statusLabel, stripTerminalNamePrefix } from "../../../state/display/resourceDisplay";
import { currentThreadAttachOption } from "../../../state/display/workspaceResourceDisplay";
import { formatLocalTime } from "../../../utils/format";
import { useTerminalFrameObservation } from "../../../hooks/workspace/useTerminalFrameObservation";
import { useResourceAppearance } from "../../../hooks/workspace/useResourceAppearance";

/** 终端 iframe 等待就绪的上限；超过即视为无响应，必须给用户明确的兜底说明与重试入口。 */
export const TERMINAL_FRAME_READY_TIMEOUT_MS = 15_000;

type TerminalFrameStatus = "loading" | "ready" | "stalled";
const isStoppedTerminal = (status: string) => ["completed", "exited", "terminated", "deleted"].includes(status);
const terminalStatus = (status: string) => status === "completed" ? t("chat.tool.commandCompleted") : statusLabel(status);
const retentionLabel = (scope: WorkspaceResourceDTO["retention_scope"]) =>
  t(scope === "workspace" ? "resources.retainedInWorkspace" : "resources.releaseWithThread");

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
}

/** 终端产品内容；标签、停靠和关闭由所在工作台提供。 */
export function TerminalContent({
  apiPort, controller, currentThread, threadTargetUnavailable, workspaceId, workspaceName,
  selectedId, onSelect, onReplaceSelection, onResourceOpened, showAll, onShowAll, renderToolbar, showTerminalMenu,
}: TerminalContentProps) {
  const { items: entries, loading, isResourceBusy } = controller;
  const emptyLabel = t(showAll ? "bottom.terminal.empty" : "bottom.terminal.emptyRetained");
  const [outputReloadToken, setOutputReloadToken] = useState(0);
  const onRefresh = () => {
    setOutputReloadToken((token) => token + 1);
    void controller.refresh();
  };
  const [terminalListWidth, setTerminalListWidth] = useState<number | null>(null);
  const [frameStatus, setFrameStatus] = useState<TerminalFrameStatus>("loading");
  const [frameReloadToken, setFrameReloadToken] = useState(0);
  const resizingRef = useRef(false);
  const frameRef = useRef<HTMLIFrameElement>(null);
  const frameTimer = useRef<number>();
  const selectedEntry = (selectedId === null ? entries[0] : entries.find(entry => entry.resource_id === selectedId)) ?? null;
  const listRef = useRef({ entries, isResourceBusy });
  listRef.current = { entries, isResourceBusy };
  const resourceWarning = selectedEntry?.reconciliation_status !== "verified" ? selectedEntry?.error : null;
  const terminalErrorMessage = [resourceWarning ? null : selectedEntry?.error, controller.error]
    .filter((message): message is string => typeof message === "string" && message.length > 0)
    .join(" · ");
  const selectedIsStopped = selectedEntry ? isStoppedTerminal(selectedEntry.status) : false;
  const attachOption = selectedEntry && currentThreadAttachOption(selectedEntry, currentThread);
  const canRunTerminalAction = (resource: WorkspaceResourceDTO, action: ResourceAction) =>
    !threadTargetUnavailable && !isResourceBusy(resource) && resource.available_actions.includes(action);
  const deleteLabel = t("bottom.terminal.deleteTitle");
  const deleteBlockedReason = (resource: WorkspaceResourceDTO) =>
    resource.thread_associations.length ? t("bottom.terminal.detachBeforeDelete")
      : isResourceBusy(resource) ? t("resources.errors.operationInProgress")
      : threadTargetUnavailable ? t("bottom.terminal.attach.threadTargetUnavailable")
      : !resource.available_actions.includes("delete") ? resource.error || t("workbench.resource.actionUnavailable", deleteLabel)
      : undefined;
  const selectedDeleteReason = selectedEntry ? deleteBlockedReason(selectedEntry) : undefined;
  // 终端服务未就绪时 iframe 只会长时间空白，不会触发 onError；因此必须自行计时，
  // 把「一直转圈」变成明确的「超时 + 重试」。URL 构造失败同样不得在 render 阶段抛出。
  const attach = useMemo((): { url: string } | { error: string } | null => {
    if (!selectedEntry) return null;
    if (threadTargetUnavailable) return { error: t("bottom.terminal.attach.threadTargetUnavailable") };
    if (isStoppedTerminal(selectedEntry.status)) return { error: t("bottom.terminal.attach.stopped") };
    if (selectedEntry.reconciliation_status !== "verified") return { error: t("bottom.terminal.attach.unverified") };
    if (selectedEntry.status !== "running") return { error: t("bottom.terminal.attach.stopped") };
    if (selectedEntry.retention_scope === "thread" && selectedEntry.thread_associations.length === 0) {
      return { error: t("bottom.terminal.attach.noAssociation") };
    }
    try {
      return {
        url: buildGatewayAttachUrl(
          "terminal",
          workspaceId ?? "",
          selectedEntry.resource_id,
          true,
          selectedEntry.retention_scope === "thread" ? selectedEntry.source_thread : undefined,
        ),
      };
    } catch (error) {
      return { error: errorMessage(error) };
    }
  }, [selectedEntry?.resource_id, selectedEntry?.owner_revision, selectedEntry?.status, selectedEntry?.reconciliation_status, selectedEntry?.retention_scope, selectedEntry?.source_thread, selectedEntry?.thread_associations, threadTargetUnavailable, workspaceId]);

  const frameUrl = attach && "url" in attach ? attach.url : null;
  useTerminalFrameObservation(frameRef, frameUrl);
  // 观察补读会替换完整资源对象；就绪期限只随实际 iframe 地址或显式重试重新开始。
  useEffect(() => {
    if (!frameUrl) {
      setFrameStatus("stalled");
      return;
    }
    setFrameStatus("loading");
    const timerId = frameTimer.current = window.setTimeout(() => {
      setFrameStatus((current) => (current === "loading" ? "stalled" : current));
    }, TERMINAL_FRAME_READY_TIMEOUT_MS);
    return () => window.clearTimeout(timerId);
  }, [frameUrl, frameReloadToken]);
  useResourceAppearance(frameRef, frameUrl, "terminal", () => {
    window.clearTimeout(frameTimer.current);
    setFrameStatus("ready");
  }, frameReloadToken);

  const runTerminalAction = async (resource: WorkspaceResourceDTO, action: ResourceAction, thread?: ResourceThreadRef) => {
    if (action === "delete" ? deleteBlockedReason(resource) : !canRunTerminalAction(resource, action)) return;
    try {
      const result = await controller.runResourceAction(resource, action, thread);
      if (action !== "delete" || result.status !== "deleted") return;
      const index = entries.findIndex(entry => entry.resource_id === resource.resource_id);
      const current = listRef.current;
      const adjacent = [...entries.slice(index + 1), ...entries.slice(0, index).reverse()];
      const next = adjacent.find(entry => !current.isResourceBusy(entry)
        && current.entries.some(item => item.resource_id === entry.resource_id));
      onReplaceSelection(resource.resource_id, next?.resource_id ?? null);
    } catch { /* 控制器已显示 owner 原始错误并重读资源。 */ }
  };
  const keepTerminal = (entry: WorkspaceResourceDTO): Extract<PanelToolbarControl, { kind: "action" }> => {
    const singleCommand = typeof entry.metadata?.last_command === "string";
    return {
      id: "keep", kind: "action", icon: "pinned",
      label: t(singleCommand ? "resources.keepTerminalExecution" : "resources.keep"),
      tooltip: t(singleCommand ? "resources.keepTerminalExecutionHint" : "resources.keepInteractiveTerminalHint"),
      disabled: !canRunTerminalAction(entry, "promote"), run: () => runTerminalAction(entry, "promote"),
    };
  };
  const createTerminal = async (scope: "thread" | "workspace") => {
    if (!workspaceId || threadTargetUnavailable || (scope === "thread" && !currentThread)) return;
    try {
      onResourceOpened(await controller.createResource(currentThread, scope));
    }
    catch { /* controller 已显示创建错误并重新读取工作区清单。 */ }
  };

  const openTerminalMenu = (entry: WorkspaceResourceDTO, anchor: { x: number; y: number }) => {
    const actions: Extract<PanelToolbarControl, { kind: "action" }>[] = [];
    // 传输动作只操作当前显示的 iframe；后台终端的管理始终交原 owner。
    if (selectedEntry?.resource_id === entry.resource_id && frameUrl) {
      for (const command of ["connect", "disconnect", "search", "refresh"] as const) {
        actions.push({ id: command, kind: "action", label: t(command === "refresh" ? "bottom.terminal.refreshSnapshot" : `bottom.terminal.${command}`),
          disabled: frameStatus !== "ready", run: () => {
            const frame = frameRef.current;
            if (!frame?.contentWindow || new URL(frame.src).searchParams.get("terminalId") !== entry.resource_id) {
              throw new Error(t("workbench.resource.sourceMismatch"));
            }
            frame.contentWindow.postMessage({ type: "boxteam.terminal.action", terminalId: entry.resource_id, action: command }, window.location.origin);
          } });
      }
    } else actions.push({ id: "refresh", kind: "action", label: t("bottom.terminal.refresh"), run: onRefresh });
    if (entry.retention_scope === "thread") actions.push(keepTerminal(entry));
    actions.push({ id: "attach", kind: "action", label: t("resources.attachThread"),
      disabled: !canRunTerminalAction(entry, "attach"), run: () => runTerminalAction(entry, "attach") });
    actions.push({ id: "detach", kind: "action", label: t("bottom.terminal.detach"),
      disabled: !canRunTerminalAction(entry, "detach") || entry.thread_associations.length === 0,
      run: () => runTerminalAction(entry, "detach") });
    const deleteReason = deleteBlockedReason(entry);
    actions.push({ id: "stop", kind: "action", label: t("bottom.terminal.stop"),
      disabled: !canRunTerminalAction(entry, "stop"), run: () => runTerminalAction(entry, "stop") },
    { id: "delete", kind: "action", label: t("bottom.terminal.delete"),
      tooltip: deleteReason, disabled: Boolean(deleteReason), run: () => runTerminalAction(entry, "delete") });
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
          options: entries.map(entry => ({ value: entry.resource_id, label: `${stripTerminalNamePrefix(String(entry.metadata?.title ?? entry.resource_id))} · ${terminalStatus(entry.status)}` })),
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
        <article className="terminal-panel-viewer" aria-label={t("bottom.terminal.content")}>
          <div className="terminal-panel-error-slot">
            {resourceWarning ? (
              <details key={selectedEntry!.resource_id} className="terminal-panel-resource-warning">
                <summary>{t(selectedIsStopped ? "bottom.terminal.recovery.history" : "bottom.terminal.recovery.unavailable")}</summary>
                <div>{resourceWarning}</div>
              </details>
            ) : null}
            {terminalErrorMessage ? (
              <div className="failure-summary bt-error-notice" role="alert">
                {failureSummary(terminalErrorMessage)}
              </div>
            ) : null}
          </div>
          {selectedEntry && selectedIsStopped && workspaceId ? (
              <TerminalOutput
                key={`${workspaceId}:${selectedEntry.resource_id}:${selectedEntry.owner_revision}:${outputReloadToken}`}
                apiPort={apiPort} workspaceId={workspaceId} resourceId={selectedEntry.resource_id}
              />
          ) : selectedEntry ? (
            <div className="terminal-panel-frame-host">
              {attach && "url" in attach ? (
                <iframe
                  ref={frameRef}
                  key={`${attach.url}#${frameReloadToken}`}
                  src={attach.url}
                  className="terminal-panel-frame"
                  title={`${String(selectedEntry.metadata?.title ?? selectedEntry.resource_id)} · ${retentionLabel(selectedEntry.retention_scope)}`}
                  onError={() => setFrameStatus("stalled")}
                />
              ) : null}
              {frameStatus === "stalled" ? (
                <div className="terminal-panel-frame-fallback" role="alert">
                  <strong>
                    {attach && "error" in attach
                      ? t("bottom.terminal.attach.unavailable")
                      : t("bottom.terminal.attach.timeout")}
                  </strong>
                  <span>
                    {attach && "error" in attach
                      ? attach.error
                      : t("bottom.terminal.attach.timeoutDetail")}
                  </span>
                  {attach && "error" in attach && workspaceId ? <TerminalOutput
                    key={`${workspaceId}:${selectedEntry.resource_id}:${selectedEntry.owner_revision}:${outputReloadToken}`}
                    apiPort={apiPort} workspaceId={workspaceId} resourceId={selectedEntry.resource_id}
                  /> : null}
                  {attach && "error" in attach ? null : (
                    <button
                      type="button"
                      className="bt-error-action"
                      onClick={() => setFrameReloadToken((token) => token + 1)}
                    >
                      {t("bottom.terminal.retryConnection")}
                    </button>
                  )}
                </div>
              ) : null}
            </div>
          ) : (
            <div className="terminal-panel-viewer-empty">
              {selectedId && !loading ? <strong className="bt-error-notice" role="alert">{t("bottom.terminal.selectedMissing", selectedId)}</strong>
                : <strong>{loading ? t("bottom.terminal.loading") : emptyLabel}</strong>}
            </div>
          )}
        </article>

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
              return <div key={entry.resource_id} data-resource-id={entry.resource_id}
                className={`terminal-panel-list-row${entry.resource_id === selectedEntry?.resource_id ? " active" : ""}`}
                onContextMenu={event => { event.preventDefault(); openTerminalMenu(entry, { x: event.clientX, y: event.clientY }); }}>
              <button
                type="button"
                className={`terminal-panel-list-item${entry.resource_id === selectedEntry?.resource_id ? " active" : ""}`}
                aria-pressed={entry.resource_id === selectedEntry?.resource_id}
                onClick={() => onSelect(entry.resource_id)}
                onKeyDown={event => {
                  if (event.key !== "Delete" || reason) return;
                  event.preventDefault();
                  void runTerminalAction(entry, "delete");
                }}
                title={[String(entry.metadata?.title ?? entry.resource_id), terminalStatus(entry.status),
                  retentionLabel(entry.retention_scope),
                  ...(typeof entry.metadata?.exit_code === "number" ? [`${t("resources.metadata.exitCode")} ${entry.metadata.exit_code}`] : []),
                  ...entry.thread_associations.map(ref => `${ref.session_id} / ${ref.thread_id}`),
                  ...(entry.reclaim_at ? [t("bottom.terminal.reclaimAt", formatLocalTime(entry.reclaim_at))] : []),
                ].join(' · ')}
              >
                <span className={`codicon codicon-${isStoppedTerminal(entry.status) ? "debug-stop" : "terminal"}`} aria-hidden="true" />
                <span className="terminal-panel-list-copy">
                  <span className="terminal-panel-list-name">
                    {stripTerminalNamePrefix(String(entry.metadata?.title ?? entry.resource_id))}
                  </span>
                  <span className="terminal-panel-list-status">{terminalStatus(entry.status)}</span>
                </span>
              </button>
              <button type="button" className="terminal-panel-list-action terminal-panel-list-more"
                aria-label={`${t("bottom.terminal.more")} · ${stripTerminalNamePrefix(String(entry.metadata?.title ?? entry.resource_id))}`}
                title={t("bottom.terminal.more")} aria-haspopup="menu" onClick={event => {
                  const bounds = event.currentTarget.getBoundingClientRect();
                  openTerminalMenu(entry, { x: bounds.left, y: bounds.bottom });
                }}>
                <span className="codicon codicon-ellipsis" aria-hidden="true" />
              </button>
              <button type="button" className="terminal-panel-list-action"
                aria-label={`${deleteLabel} · ${stripTerminalNamePrefix(String(entry.metadata?.title ?? entry.resource_id))}`}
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
