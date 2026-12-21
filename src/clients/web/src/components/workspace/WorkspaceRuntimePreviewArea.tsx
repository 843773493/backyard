import TooltipButton from "../overlays/TooltipButton";
import type { WorkspaceRequestSelection } from "../../api/workspaceIdentity";
import { useEffect, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import type { WorkspacePreviewTab } from "./WorkspaceFilePreviewArea";
import type { SessionResourceTab } from "./SessionResourcePanel";
import { useTerminalFrameObservation } from "../../hooks/workspace/useTerminalFrameObservation";
import { useResourceAppearance } from "../../hooks/workspace/useResourceAppearance";
import { BrowserActivityDialog } from "./BrowserActivityDialog";

export type WorkspaceRuntimePreviewTab = Extract<
  WorkspacePreviewTab,
  { previewType: "terminal" | "browser" }
>;

interface WorkspaceRuntimePreviewAreaProps {
  tab: WorkspaceRuntimePreviewTab | null;
  onClose: () => Promise<void>;
  extensionWindow?: boolean;
  browserChrome?: "editor";
  browserWorkspaceTarget?: WorkspaceRequestSelection;
  browserView?: {
    maximized: boolean;
    resourceTabs: ReadonlyArray<{ tab: SessionResourceTab; label: string; icon: string }>;
    onSelectResourceTab: (tab: SessionResourceTab) => void;
    onToggleMaximized: () => void;
  };
  onOpenBrowserEditor?: () => void;
  onBrowseBrowserCaptures?: () => void;
  onChooseBrowserHtml?: () => Promise<string | undefined>;
  onExitExtensionWindow?: () => void;
}

export default function WorkspaceRuntimePreviewArea({
  tab,
  onClose,
  extensionWindow = false,
  browserView,
  browserChrome,
  browserWorkspaceTarget,
  onOpenBrowserEditor,
  onBrowseBrowserCaptures,
  onChooseBrowserHtml,
  onExitExtensionWindow,
}: WorkspaceRuntimePreviewAreaProps) {
  const [expanded, setExpanded] = useState(true);
  const [activityBrowserId, setActivityBrowserId] = useState<string>();
  const frame = useRef<HTMLIFrameElement>(null);
  useTerminalFrameObservation(frame, expanded && tab?.previewType === "terminal" ? tab.attachUrl : null);
  const browserViewRef = useRef(browserView);
  browserViewRef.current = browserView;
  const hostActions = useRef({ onChooseBrowserHtml, onOpenBrowserEditor, onBrowseBrowserCaptures });
  hostActions.current = { onChooseBrowserHtml, onOpenBrowserEditor, onBrowseBrowserCaptures };
  const browserId = tab?.previewType === "browser" ? tab.browserId : undefined;
  const sendPresentation = () => {
    const view = browserViewRef.current;
    if (!browserId || !tab || !frame.current) return;
    const target = new URL(tab.attachUrl, frame.current.ownerDocument.baseURI);
    frame.current.contentWindow?.postMessage({
      type: "backyard.browser.presentation",
      browserId,
      maximized: view?.maximized,
      resourceMenu: view ? { label: t("thread.host.toggleResources"), tabs: view.resourceTabs } : undefined,
      canOpenEditor: Boolean(hostActions.current.onOpenBrowserEditor),
      canOpenHtml: Boolean(hostActions.current.onChooseBrowserHtml),
      canBrowseCaptures: Boolean(hostActions.current.onBrowseBrowserCaptures),
      canViewActivity: Boolean(browserWorkspaceTarget),
    }, target.origin);
  };
  useResourceAppearance(frame, expanded ? tab?.attachUrl ?? null : null, tab?.previewType ?? "terminal", sendPresentation);
  useEffect(sendPresentation, [expanded, browserView?.maximized, browserView?.resourceTabs, browserId, tab?.attachUrl, browserWorkspaceTarget, Boolean(onOpenBrowserEditor), Boolean(onChooseBrowserHtml), Boolean(onBrowseBrowserCaptures)]);
  useEffect(() => {
    const node = frame.current;
    const host = node?.ownerDocument.defaultView;
    if (!expanded || !node || !host || !browserId || !tab) return;
    const origin = new URL(tab.attachUrl, node.ownerDocument.baseURI).origin;
    const receive = (event: MessageEvent) => {
      if (event.source !== node.contentWindow || event.origin !== origin || frame.current !== node) return;
      const { type, browserId: targetId, action, resourceTab } = event.data ?? {};
      if (type !== "backyard.browser.presentation.action" || targetId !== browserId) return;
      if (action === "chooseHtml" && hostActions.current.onChooseBrowserHtml) {
        const reply = (data: { uri?: string; error?: string }) => {
          if (frame.current === node && node.isConnected) node.contentWindow?.postMessage({
            type: "backyard.browser.html.selection", browserId, ...data,
          }, origin);
        };
        void hostActions.current.onChooseBrowserHtml().then(uri => reply({ uri }), (error: unknown) => reply({ error: String(error) }));
        return;
      }
      if (action === "selectResourceTab") {
        const view = browserViewRef.current;
        const option = view?.resourceTabs.find(option => option.tab === resourceTab);
        if (option) view?.onSelectResourceTab(option.tab);
      }
      else if (action === "maximize") browserViewRef.current?.onToggleMaximized();
      else if (action === "openEditor") hostActions.current.onOpenBrowserEditor?.();
      else if (action === "browseCaptures") hostActions.current.onBrowseBrowserCaptures?.();
      else if (action === "viewActivity" && browserWorkspaceTarget) setActivityBrowserId(browserId);
    };
    host.addEventListener("message", receive);
    return () => host.removeEventListener("message", receive);
  }, [expanded, browserId, tab?.attachUrl, browserWorkspaceTarget]);

  useEffect(() => {
    setExpanded(true);
    setActivityBrowserId(undefined);
  }, [tab?.path]);

  if (!tab) {
    return null;
  }

  const isBrowser = tab.previewType === "browser";
  return (
    <section
      className={`workspace-runtime-preview${expanded ? " expanded" : " collapsed"}`}
      style={browserChrome ? { flex: "1 1 0", border: 0 } : undefined}
      aria-label={extensionWindow ? t("workspace.runtime.extensionWindow") : t("workspace.runtime.preview")}
      data-extension-region={extensionWindow ? "primary" : undefined}
    >
      {!extensionWindow && !browserView && !browserChrome ? <header className="panel-toolbar workspace-runtime-preview-header">
        {onExitExtensionWindow ? (
          <TooltipButton
            type="button"
            className="workspace-runtime-preview-close"
            tooltip={t("workspace.runtime.returnToStandardWindow")}
            aria-label={t("workspace.runtime.returnToStandardWindow")}
            onClick={onExitExtensionWindow}
          >
            <span className="codicon codicon-chevron-left" aria-hidden="true" />
          </TooltipButton>
        ) : null}
        <TooltipButton
          type="button"
          className="workspace-runtime-preview-toggle"
          aria-expanded={expanded}
          tooltip={[tab.name, tab.scopeLabel, tab.path].filter(Boolean).join("\n")}
          onClick={() => setExpanded((value) => !value)}
        >
          <span
            className={`codicon codicon-chevron-${expanded ? "down" : "right"}`}
            aria-hidden="true"
          />
          <span className="workspace-runtime-preview-copy">
            <strong>{isBrowser ? t("workspace.runtime.browser") : t("workspace.runtime.terminal")}</strong>
            <span className="resource-label">{tab.name}</span>
            {tab.scopeLabel && <small className="resource-label">{tab.scopeLabel}</small>}
          </span>
        </TooltipButton>
        <TooltipButton
          type="button"
          className="workspace-runtime-preview-close"
          tooltip={t("workspace.runtime.closePreview")}
          aria-label={t("workspace.runtime.closePreview")}
          onClick={() => void onClose()}
        >
          <span className="codicon codicon-close" aria-hidden="true" />
        </TooltipButton>
      </header> : null}
      {expanded ? (
        <iframe
          ref={frame}
          className={`workspace-runtime-preview-frame${isBrowser ? " browser" : " terminal"}`}
          src={tab.attachUrl}
          title={`${isBrowser ? t("workspace.runtime.browser") : t("workspace.runtime.terminal")} ${tab.name}`}
        />
      ) : null}
      {expanded && browserWorkspaceTarget && browserId && activityBrowserId === browserId ? <BrowserActivityDialog
        workspaceId={browserWorkspaceTarget} browserId={browserId} onClose={() => setActivityBrowserId(undefined)} /> : null}
    </section>
  );
}
