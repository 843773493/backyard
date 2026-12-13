import { forwardRef, useCallback, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import type { WorkspaceResourceDTO } from "../../../api/workspaceResources";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { t } from "../../../../../shared/core/i18n/index.js";
import { buildGatewayAttachUrl } from "../../../utils/attachUrls";
import { errorMessage } from "../../../utils/errorMessage";
import { stripTerminalNamePrefix } from "../../../state/display/resourceDisplay";
import { TerminalOutput } from "./TerminalOutput";
import { mountTerminalDisplay, type TerminalDisplayStatus } from "./terminalDisplay";

type TerminalFrameAction = "connect" | "disconnect" | "search" | "refresh";
export const isStoppedTerminal = (status: string) => ["completed", "exited", "terminated", "deleted"].includes(status);
export const terminalRetentionLabel = (scope: WorkspaceResourceDTO["retention_scope"]) =>
  t(scope === "workspace" ? "resources.retainedInWorkspace" : "resources.releaseWithThread");
export const terminalName = (entry: WorkspaceResourceDTO) => stripTerminalNamePrefix(String(entry.metadata?.title ?? entry.resource_id));
export const terminalIcon = (entry: WorkspaceResourceDTO) => {
  const icon = entry.metadata?.icon;
  return typeof icon === "string" && /^[A-Za-z0-9-]+$/.test(icon)
    ? icon : isStoppedTerminal(entry.status) ? "debug-stop" : "terminal";
};

export interface TerminalViewerHandle {
  workspace: WorkspaceRequestSelection | null;
  hasFrame: boolean;
  ready: boolean;
  run: (resourceId: string, action: TerminalFrameAction) => void;
}

export interface TerminalConnectionIntent {
  isDisconnected(resourceId: string): boolean;
  setDisconnected(resourceId: string, disconnected: boolean): void;
}

interface TerminalViewerProps {
  apiPort: number;
  workspaceId: WorkspaceRequestSelection | null;
  entry: WorkspaceResourceDTO | null;
  error?: string | null;
  threadTargetUnavailable?: boolean;
  outputReloadToken?: number;
  connectionIntent?: TerminalConnectionIntent;
  placement?: "panel" | "editor";
  onFrameReady?: (frame: HTMLIFrameElement) => void;
  children?: ReactNode;
}

/** 面板与编辑器复用同一个连接、只读回放及主题入口。 */
export const TerminalViewer = forwardRef<TerminalViewerHandle, TerminalViewerProps>(function TerminalViewer({
  apiPort, workspaceId, entry, error, threadTargetUnavailable, outputReloadToken = 0,
  connectionIntent, placement = "panel", onFrameReady, children,
}, ref) {
  const mountedRef = useRef<{ frame: HTMLIFrameElement; source: string; release(): void } | null>(null);
  const slotRef = useRef<HTMLDivElement | null>(null);
  const ready = useRef(onFrameReady);
  ready.current = onFrameReady;
  const [frameStatus, setFrameStatus] = useState<TerminalDisplayStatus>("loading");
  const [frameReloadToken, setFrameReloadToken] = useState(0);
  const resourceWarning = entry?.reconciliation_status !== "verified" ? entry?.error : null;
  const terminalErrorMessage = [resourceWarning ? null : entry?.error, error].filter(Boolean).join(" · ");
  const stopped = entry ? isStoppedTerminal(entry.status) : false;
  // 终端服务未就绪时 iframe 只会长时间空白，不会触发 onError；因此必须自行计时，
  // 把「一直转圈」变成明确的「超时 + 重试」。URL 构造失败同样不得在 render 阶段抛出。
  const attach = useMemo((): { url: string } | { error: string } | null => {
    if (!entry || stopped) return null;
    if (threadTargetUnavailable) return { error: t("bottom.terminal.attach.threadTargetUnavailable") };
    if (entry.reconciliation_status !== "verified") return { error: t("bottom.terminal.attach.unverified") };
    if (entry.status !== "running") return { error: t("bottom.terminal.attach.stopped") };
    if (entry.retention_scope === "thread" && entry.thread_associations.length === 0) {
      return { error: t("bottom.terminal.attach.noAssociation") };
    }
    try {
      return {
        url: buildGatewayAttachUrl(
          "terminal",
          workspaceId ?? "",
          entry.resource_id,
          true,
          entry.retention_scope === "thread" ? entry.source_thread : undefined,
        ),
      };
    } catch (error) {
      return { error: errorMessage(error) };
    }
  }, [entry?.resource_id, entry?.owner_revision, entry?.status, entry?.reconciliation_status, entry?.retention_scope, entry?.source_thread, entry?.thread_associations, stopped, threadTargetUnavailable, workspaceId]);

  const targetUrl = attach && "url" in attach ? attach.url : null;
  const resourceId = entry?.resource_id;
  // 连接操作直接交给当前页面，只有换目标或重试才重新生成启动地址。
  const frameUrl = useMemo(() => {
    if (!targetUrl || !resourceId || !connectionIntent?.isDisconnected(resourceId)) return targetUrl;
    const url = new URL(targetUrl);
    url.searchParams.set("autoAttach", "0");
    return url.href;
  }, [targetUrl, resourceId, connectionIntent, frameReloadToken]);
  const frameTitle = entry && `${String(entry.metadata?.title ?? entry.resource_id)} · ${terminalRetentionLabel(entry.retention_scope)}`;
  const attachSlot = useCallback((slot: HTMLDivElement | null) => {
    // React 在移除挂载节点前撤掉 ref。父组件的 effect cleanup 此时可能已经晚于 DOM 移除。
    mountedRef.current?.release();
    mountedRef.current = null;
    slotRef.current = slot;
    if (!slot || !frameUrl) return;
    const display = mountTerminalDisplay(slot, frameUrl, placement, (status, node) => {
      setFrameStatus(status);
      if (status === "ready") ready.current?.(node);
    });
    mountedRef.current = { ...display, source: display.frame.src };
  }, [frameUrl, frameReloadToken, placement]);
  useLayoutEffect(() => {
    if (!frameUrl) setFrameStatus("stalled");
    if (mountedRef.current && frameTitle) mountedRef.current.frame.title = frameTitle;
  }, [frameUrl, frameReloadToken, frameTitle]);

  useImperativeHandle(ref, () => ({
    workspace: workspaceId,
    hasFrame: Boolean(frameUrl),
    ready: frameStatus === "ready",
    run(resourceId, action) {
      const mounted = mountedRef.current;
      const frame = mounted?.frame;
      if (entry?.resource_id !== resourceId || !mounted || !frame?.contentWindow || frame.parentElement !== slotRef.current || frame.src !== mounted.source || !frameUrl) {
        throw new Error(t("workbench.resource.sourceMismatch"));
      }
      frame.contentWindow.postMessage({ type: "boxteam.terminal.action", terminalId: resourceId, action }, new URL(frameUrl).origin);
      if (action === "connect" || action === "disconnect") {
        connectionIntent?.setDisconnected(resourceId, action === "disconnect");
      }
    },
  }), [entry?.resource_id, frameStatus, frameUrl, connectionIntent, workspaceId]);

  return <article className="terminal-panel-viewer" aria-label={t("bottom.terminal.content")}>
    <div className="terminal-panel-error-slot">
      {resourceWarning ? (
        <details key={entry!.resource_id} className="terminal-panel-resource-warning">
          <summary>{t(stopped ? "bottom.terminal.recovery.history" : "bottom.terminal.recovery.unavailable")}</summary>
          <div>{resourceWarning}</div>
        </details>
      ) : null}
      {terminalErrorMessage ? (
        <div className="failure-summary bt-error-notice" role="alert">
          {failureSummary(terminalErrorMessage)}
        </div>
      ) : null}
    </div>
    {entry && stopped && workspaceId ? (
        <TerminalOutput
          key={`${workspaceId}:${entry.resource_id}:${entry.owner_revision}:${outputReloadToken}`}
          apiPort={apiPort} workspaceId={workspaceId} resourceId={entry.resource_id}
        />
    ) : entry ? (
      <div className="terminal-panel-frame-host">
        {frameUrl && <div className="terminal-panel-frame-slot" ref={attachSlot} />}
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
              key={`${workspaceId}:${entry.resource_id}:${entry.owner_revision}:${outputReloadToken}`}
              apiPort={apiPort} workspaceId={workspaceId} resourceId={entry.resource_id}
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
    ) : children}
  </article>;
});
