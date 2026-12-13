import type { WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import type { RenderPanelToolbar } from "./PanelToolbar";
import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import { useMemo, useState } from "react";
import type { ResourceAction, ResourceThreadRef, WorkspaceResourceDTO } from "../../../api/workspaceResources";
import type { WorkspaceResourcesController } from "../../../hooks/workspace/useWorkspaceResources";
import { workspaceResourceDisplay } from "../../../state/display/workspaceResourceDisplay";
import { buildGatewayAttachUrl } from "../../../utils/attachUrls";
import { copyTextToClipboard } from "../../../utils/clipboard";
import { errorMessage } from "../../../utils/errorMessage";
import ResourceTreeRow from "../resourceTree/ResourceTreeRow";
import WorkspaceRuntimePreviewArea from "../../workspace/WorkspaceRuntimePreviewArea";
import { BrowserActivityList } from "../../workspace/BrowserActivity";
import { useWarmConfirm } from "../../shell/WarmConfirmProvider";

function browserRuntimeLabel(resource: WorkspaceResourceDTO) {
  if (resource.reconciliation_status !== "verified") return t("bottom.browser.runtimeUnknown");
  if (resource.status === "creating") return t("bottom.browser.runtimeCreating");
  if (resource.status === "stopping" || resource.status === "deleting") return t("bottom.browser.runtimeStopping");
  if (resource.status !== "running") return t("bottom.browser.runtimeStopped");
  switch (resource.metadata?.resource_state) {
    case "frozen": return t("bottom.browser.runtimeFrozen");
    case "discarded": return t("bottom.browser.runtimeDiscarded");
    case "freezing":
    case "discarding":
    case "restoring": return t("bottom.browser.runtimeChanging");
    case "active":
    case "background": return t("bottom.browser.runtimeRunning");
    default: return t("bottom.browser.runtimeUnknown");
  }
}

/** 工作区 Browser 入口；资源行、预览与权威控制器均和现有产品共用。 */
export function BrowserContent({ controller, workspaceId, currentThread, active, selectedId, onSelect, renderToolbar,
  onOpenEditor, onChooseHtml, onBrowseCaptures }: {
  controller: WorkspaceResourcesController;
  workspaceId: WorkspaceRequestSelection;
  currentThread: ResourceThreadRef | null;
  active: boolean;
  selectedId: string | null;
  onSelect: (resourceId: string | null) => void;
  renderToolbar: RenderPanelToolbar;
  onOpenEditor: (resourceId: string, thread?: ResourceThreadRef) => void;
  onChooseHtml: () => Promise<string | undefined>;
  onBrowseCaptures: () => void;
}) {
  const confirm = useWarmConfirm();
  const [notice, setNotice] = useState<string | null>(null);
  const [retention, setRetention] = useState<"thread" | "workspace">("workspace");
  const createUnavailable = retention === "thread" && !currentThread;
  const selected = controller.items.find(item => item.resource_id === selectedId);
  const activity = selected?.metadata?.recent_activity;
  const thread = selected?.retention_scope === "thread"
    ? selected.thread_associations.find(ref => ref.session_id === currentThread?.session_id && ref.thread_id === currentThread.thread_id)
    : undefined;
  const preview = useMemo(() => {
    if (!selected || selected.status !== "running" || selected.reconciliation_status !== "verified") return null;
    if (selected.retention_scope === "thread" && !thread) return null;
    return { previewType: "browser" as const, browserId: selected.resource_id, path: `browser://${selected.resource_id}`,
      name: String(selected.metadata?.title ?? selected.resource_id),
      attachUrl: buildGatewayAttachUrl("browser", workspaceId, selected.resource_id, true, thread) };
  }, [selected, workspaceId, thread]);

  const control = async (resource: WorkspaceResourceDTO, action: ResourceAction, thread?: ResourceThreadRef) => {
    if (action === "delete" && !await confirm({
      title: t("bottom.browser.deleteTitle"),
      message: t(resource.metadata?.persistent === true ? "bottom.browser.deleteProfile" : "bottom.browser.deleteMessage", String(resource.metadata?.title ?? resource.resource_id)),
      confirmText: t("bottom.browser.deleteConfirm"),
      danger: true,
    })) return;
    setNotice(null);
    try { await controller.control(resource, action, thread); }
    catch { /* 控制器已显示原始错误并重读完整资源，保留确认前的 revision 以检测并发。 */ }
  };
  const create = async () => {
    if (createUnavailable) return;
    setNotice(null);
    try { onSelect((await controller.create(currentThread, retention)).resource_id); }
    catch { /* 控制器已显示创建错误并重读清单。 */ }
  };

  const openPersistent = async () => {
    setNotice(null);
    try { onSelect((await controller.openPersistentBrowser()).resource_id); }
    catch { /* 控制器已显示操作错误并重读清单。 */ }
  };

  return <section className="workspace-browser-panel native-workspace-panel-product panel-feedback-host" aria-busy={controller.loading} aria-label={t("bottom.browser.region")}>
    {renderToolbar([
      { id: 'create', kind: 'action', primary: true, label: t("bottom.browser.create"), icon: 'add',
        tooltip: createUnavailable ? t("bottom.browser.createNeedsThread") : undefined,
        disabled: createUnavailable || controller.mutating, run: create },
      { id: 'persistent', kind: 'action', primary: true, label: t("bottom.browser.openPersistent"), icon: 'browser',
        disabled: controller.mutating, run: openPersistent },
      { id: 'refresh', kind: 'action', primary: true, label: t("bottom.browser.refreshWorkspace"), icon: 'refresh',
        disabled: controller.loading, run: () => controller.refresh() },
      { id: 'captures', kind: 'action', label: '截图与录制…', icon: 'folder-opened', run: onBrowseCaptures },
      { id: 'retention', kind: 'select', label: t("bottom.browser.retentionScope"), icon: 'pin', value: retention,
        options: [{ value: 'workspace', label: t("bottom.common.keepForWorkspace") }, { value: 'thread', label: t("bottom.common.temporaryBrowser") }],
        onChange: value => setRetention(value as 'thread' | 'workspace') },
    ])}
    <div className="panel-feedback">
      {controller.error || notice ? <p className="bt-error-notice" role="alert">{[controller.error, notice].filter(Boolean).join("\n")}</p> : null}
      {selectedId && !selected && !controller.loading ? <p className="bt-error-notice" role="alert">{t("bottom.browser.selectedMissing", selectedId)}</p> : null}
      {selected?.retention_scope === "thread" && selected.status === "running" && selected.reconciliation_status === "verified" && !preview
        ? <p role="status">{t("bottom.browser.threadOnlyNotice")}</p> : null}
    </div>
    <div className="workspace-browser-content">
      <div className="resource-tree workspace-browser-list" role="tree" aria-label={t("bottom.browser.list")}>
        {controller.items.map(resource => <ResourceTreeRow key={resource.resource_id} resource={workspaceResourceDisplay(resource)}
          selected={resource.resource_id === selectedId} busy={controller.mutating} previewContext="workspace"
          lifecycleControl={resource.metadata?.persistent !== true ? <>
            <span>{browserRuntimeLabel(resource)}</span>
            {resource.available_actions.includes("resource-policy") ? <>
              <button type="button" disabled={controller.mutating} aria-pressed={resource.metadata?.resource_policy === "keep_alive"}
                onClick={() => { void controller.setBrowserPolicy(resource,
                  resource.metadata?.resource_policy === "keep_alive" ? "automatic" : "keep_alive").catch(() => {
                    // 控制器保留错误并补读，不能在此把按钮当作成功回执。
                  }); }}>
                {t("bottom.browser.keepRunning")}
              </button>
              <span>{t("bottom.browser.keepRunningHint")}</span>
            </> : resource.retention_scope === "thread" && resource.status === "running" && resource.reconciliation_status === "verified"
              ? <span>{t("bottom.browser.keepRunningPromote")}</span> : null}
          </> : null}
          onControl={(_, id, action) => {
            if (id !== resource.resource_id || (action !== "cancel" && action !== "delete")) throw new Error(t("bottom.browser.actionMismatch"));
            void control(resource, action === "cancel" ? "stop" : "delete");
          }}
          onOwnerControl={(_, action, ref) => { void control(resource, action, action === "attach" ? currentThread ?? undefined : ref); }}
          canAttachCurrent={Boolean(currentThread && resource.available_actions.includes("attach")
            && !resource.thread_associations.some(ref => ref.session_id === currentThread.session_id && ref.thread_id === currentThread.thread_id)
            && (resource.retention_scope === "workspace" || (resource.source_thread?.session_id === currentThread.session_id && resource.source_thread.thread_id === currentThread.thread_id)))}
          onCopy={id => { void copyTextToClipboard(id).catch(cause => setNotice(errorMessage(cause))); }}
          onOpenBrowser={onSelect} onOpenTerminal={() => { throw new Error(t("bottom.browser.cannotOpenTerminal")); }}
          onReplaceBrowser={resource.metadata?.persistent === true
            ? resource.status === "running" ? undefined : openPersistent
            : !createUnavailable ? create : undefined} />)}
        {selected && !preview && Array.isArray(activity) ? <details className="resource-details" key={selectedId}>
          <summary>{t("bottom.browser.recentActivity", formatNumber(activity.length))}</summary>
          <BrowserActivityList resource={selected} />
        </details> : null}
        {!controller.loading && !controller.items.length ? <p>{t("bottom.browser.empty")}</p> : null}
      </div>
      {active && preview ? <WorkspaceRuntimePreviewArea tab={preview} onClose={async () => onSelect(null)}
        browserWorkspaceId={workspaceId} onBrowseBrowserCaptures={onBrowseCaptures}
        onChooseBrowserHtml={onChooseHtml} onOpenBrowserEditor={() => onOpenEditor(preview.browserId, thread)} /> : null}
    </div>
  </section>;
}
