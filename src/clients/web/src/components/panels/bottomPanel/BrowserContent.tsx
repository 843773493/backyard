import TooltipButton from "../../overlays/TooltipButton";
import PanelFeedback from '../../feedback/PanelFeedback.js';
import type { WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import type { RenderPanelToolbar } from "./PanelToolbar";
import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import { useMemo, useState } from "react";
import type { ResourceAction, ResourceThreadRef, WorkspaceResourceDTO } from "../../../api/workspaceResources";
import type { WorkspaceResourcesController } from "../../../hooks/workspace/useWorkspaceResources";
import { currentThreadAttachOption, workspaceResourceDisplay } from "../../../state/display/workspaceResourceDisplay";
import { buildGatewayAttachUrl } from "../../../utils/attachUrls";
import { copyTextToClipboard } from "../../../utils/clipboard";
import { errorMessage } from "../../../utils/errorMessage";
import ResourceTreeRow from "../resourceTree/ResourceTreeRow";
import WorkspaceRuntimePreviewArea from "../../workspace/WorkspaceRuntimePreviewArea";
import { BrowserActivityList } from "../../workspace/BrowserActivityDialog";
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
export function BrowserContent({ controller, workspaceId, currentThread, active, selectedId, onSelect, onReplaceSelection, onResourceOpened, renderToolbar,
  onOpenEditor, onChooseHtml, onBrowseCaptures }: {
  controller: WorkspaceResourcesController;
  workspaceId: WorkspaceRequestSelection;
  currentThread: ResourceThreadRef | null;
  active: boolean;
  selectedId: string | null;
  onSelect: (resourceId: string | null) => void;
  onReplaceSelection: (expectedId: string, replacementId: string | null) => void;
  onResourceOpened: (resource: WorkspaceResourceDTO) => void;
  renderToolbar: RenderPanelToolbar;
  onOpenEditor: (resourceId: string, thread?: ResourceThreadRef) => void;
  onChooseHtml: () => Promise<string | undefined>;
  onBrowseCaptures: () => void;
}) {
  const confirm = useWarmConfirm();
  const [copyError, setCopyError] = useState<string | null>(null);
  const [retention, setRetention] = useState<"thread" | "workspace">("workspace");
  const needsThread = retention === "thread" && !currentThread;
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

  const runBrowserAction = async (resource: WorkspaceResourceDTO, action: ResourceAction, thread?: ResourceThreadRef) => {
    if (action === "delete" && !await confirm({
      title: t("bottom.browser.deleteTitle"),
      message: t(resource.metadata?.persistent === true ? "bottom.browser.deleteProfile" : "bottom.browser.deleteMessage", String(resource.metadata?.title ?? resource.resource_id)),
      confirmText: t("bottom.browser.deleteConfirm"),
      danger: true,
    })) return;
    setCopyError(null);
    try {
      const result = await controller.runResourceAction(resource, action, thread);
      if (action === "delete" && result.status === "deleted") onReplaceSelection(result.resource_id, null);
    } catch { /* 控制器已显示原始错误并重读资源，保留确认前的 revision 以检测并发。 */ }
  };

  const selectOpenedBrowser = async (request: Promise<WorkspaceResourceDTO>) => {
    setCopyError(null);
    try { onResourceOpened(await request); }
    catch { /* 控制器已显示操作错误并重读清单。 */ }
  };
  const createBrowser = () => needsThread || controller.isCreatePending ? undefined
    : selectOpenedBrowser(controller.createResource(currentThread, retention));
  const openPersistentBrowser = () => controller.isPersistentBrowserPending ? undefined
    : selectOpenedBrowser(controller.openPersistentBrowser());

  const problem = [controller.error, copyError, selectedId && !selected && !controller.loading && t("bottom.browser.selectedMissing", selectedId)]
    .filter(Boolean).join("\n");
  const threadOnly = selected?.retention_scope === "thread" && selected.status === "running" && selected.reconciliation_status === "verified" && !preview;
  return <section className="workspace-browser-panel native-workspace-panel-product panel-feedback-host" aria-busy={controller.loading} aria-label={t("bottom.browser.region")}>
    {renderToolbar([
      { id: 'create', kind: 'action', primary: true, label: t("bottom.browser.create"), icon: 'add',
        tooltip: needsThread ? t("bottom.browser.createNeedsThread") : undefined,
        disabled: needsThread || controller.isCreatePending, run: createBrowser },
      { id: 'persistent', kind: 'action', primary: true, label: t("bottom.browser.openPersistent"), icon: 'browser',
        disabled: controller.isPersistentBrowserPending, run: openPersistentBrowser },
      { id: 'refresh', kind: 'action', primary: true, label: t("bottom.browser.refreshWorkspace"), icon: 'refresh',
        disabled: controller.loading, run: () => controller.refresh() },
      { id: 'captures', kind: 'action', label: t("bottom.browser.captures"), icon: 'folder-opened', run: onBrowseCaptures },
      { id: 'retention', kind: 'select', label: t("bottom.browser.retentionScope"), icon: 'pin', value: retention,
        options: [{ value: 'workspace', label: t("bottom.common.keepForWorkspace") }, { value: 'thread', label: t("bottom.common.temporaryBrowser") }],
        onChange: value => setRetention(value as 'thread' | 'workspace') },
    ])}
    {(problem || threadOnly) && <div className="panel-corner-feedback">
      <PanelFeedback kind={problem ? "error" : "info"}
        message={[problem, threadOnly && t("bottom.browser.threadOnlyNotice")].filter(Boolean).join("\n")} />
    </div>}
    <div className="workspace-browser-content">
      {active && preview && <TooltipButton className="browser-return-to-list" type="button"
        tooltip={t("bottom.browser.list")} aria-label={t("bottom.browser.list")} onClick={() => onSelect(null)}>
        <span className="codicon codicon-list-unordered" aria-hidden="true" />
      </TooltipButton>}
      <div className="resource-tree workspace-browser-list" role="tree" aria-label={t("bottom.browser.list")}>
        {controller.items.map(resource => <ResourceTreeRow key={resource.resource_id} resource={workspaceResourceDisplay(resource)}
          selected={resource.resource_id === selectedId} busy={controller.isResourceBusy(resource)} previewContext="workspace"
          lifecycleControl={resource.metadata?.persistent !== true ? <>
            <span>{browserRuntimeLabel(resource)}</span>
            {resource.available_actions.includes("resource-policy") ? <>
              <TooltipButton type="button" tooltip={t("bottom.browser.keepRunningHint")} disabled={controller.isResourceBusy(resource)} aria-pressed={resource.metadata?.resource_policy === "keep_alive"}
                onClick={() => { void controller.setBrowserPolicy(resource,
                  resource.metadata?.resource_policy === "keep_alive" ? "automatic" : "keep_alive").catch(() => {
                    // 控制器保留错误并补读，不能在此把按钮当作成功回执。
                  }); }}>
                {t("bottom.browser.keepRunning")}
              </TooltipButton>
            </> : resource.retention_scope === "thread" && resource.status === "running" && resource.reconciliation_status === "verified"
              ? <span>{t("bottom.browser.keepRunningPromote")}</span> : null}
          </> : null}
          onControl={action => { void runBrowserAction(resource, action); }}
          onOwnerControl={(_, action, ref) => { void runBrowserAction(resource, action, action === "attach" ? currentThread ?? undefined : ref); }}
          canAttachCurrent={currentThreadAttachOption(resource, currentThread) === "available"}
          onCopy={id => { void copyTextToClipboard(id).catch(cause => setCopyError(errorMessage(cause))); }}
          onOpenBrowser={onSelect} onOpenTerminal={() => { throw new Error(t("bottom.browser.cannotOpenTerminal")); }}
          onReplaceBrowser={resource.metadata?.persistent === true
            ? resource.status === "running" ? undefined : openPersistentBrowser
            : !needsThread && !controller.isCreatePending ? createBrowser : undefined} />)}
        {selected && !preview && Array.isArray(activity) ? <details className="resource-details" key={selectedId}>
          <summary>{t("bottom.browser.recentActivity", formatNumber(activity.length))}</summary>
          <BrowserActivityList resource={selected} />
        </details> : null}
        {!controller.loading && !controller.items.length ? <p>{t("bottom.browser.empty")}</p> : null}
      </div>
      {active && preview ? <WorkspaceRuntimePreviewArea tab={preview} onClose={async () => onSelect(null)}
        browserWorkspaceTarget={workspaceId} onBrowseBrowserCaptures={onBrowseCaptures}
        onChooseBrowserHtml={onChooseHtml} onOpenBrowserEditor={() => onOpenEditor(preview.browserId, thread)} /> : null}
    </div>
  </section>;
}
