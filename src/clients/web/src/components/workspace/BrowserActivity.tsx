import type { WorkspaceRequestSelection } from "../../api/workspaceIdentity";
import { useEffect, useState } from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import { getWorkspaceResource, observeWorkspaceResources, type WorkspaceResourceDTO } from "../../api/workspaceResources";
import { errorMessage } from "../../utils/errorMessage";
import { formatLocalTimestamp } from "../../utils/format";
import ModalDialog from "../overlays/ModalDialog";

export function BrowserActivityList({ resource }: { resource: WorkspaceResourceDTO }) {
  const activity = resource.metadata?.recent_activity;
  if (!Array.isArray(activity)) return <p role="alert">{t("bottom.browser.activityUnavailable")}</p>;
  return <>
    <p>{t("bottom.browser.activityScope")}</p>
    <ol reversed>{[...activity].reverse().map(({ operation_id, action, occurred_at, status, source, page_id }) =>
      <li key={operation_id}>
        <time dateTime={occurred_at}>{formatLocalTimestamp(occurred_at)}</time>
        {" · "}{source.kind === "agent" ? source.agent_id
          : source.kind === "user" ? t("bottom.browser.activityUser") : t("bottom.browser.activityUnknown")}
        {" · "}{action}{" · "}{status}{page_id ? <code> · {page_id.slice(-8)}</code> : null}
      </li>)}</ol>
  </>;
}

/** 展开才读取目标 Browser，关闭只撤销本视图；失效观察走原共享入口。 */
export function BrowserActivityDialog({ workspaceId, browserId, onClose }: { workspaceId: WorkspaceRequestSelection; browserId: string; onClose: () => void }) {
  const [resource, setResource] = useState<WorkspaceResourceDTO>();
  const [error, setError] = useState<string>();
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    let dirty = false;
    const read = async () => {
      dirty = true;
      if (pending) return;
      pending = true;
      try {
        while (dirty && !controller.signal.aborted) {
          dirty = false;
          try {
            const snapshot = await getWorkspaceResource(0, workspaceId, browserId, controller.signal);
            if (!controller.signal.aborted) { setResource(snapshot); setError(undefined); }
          } catch (cause) {
            if (!controller.signal.aborted) setError(errorMessage(cause));
          }
        }
      } finally { pending = false; }
    };
    void observeWorkspaceResources(0, workspaceId, (ids) => {
      if (ids === null || ids.includes(browserId)) void read();
    }, controller.signal, "browser").catch(cause => {
      if (!controller.signal.aborted) setError(errorMessage(cause));
    });
    return () => controller.abort();
  }, [workspaceId, browserId]);
  const count = resource?.metadata?.recent_activity;
  const title = Array.isArray(count) ? t("bottom.browser.recentActivity", formatNumber(count.length))
    : t("bottom.browser.activityTitle");
  return <ModalDialog className="session-name-dialog" aria-label={title} initialFocus="button" onClose={onClose}>
    <header className="workspace-dialog-header">
      <strong>{title}</strong>
      <button type="button" className="workspace-dialog-icon-button" aria-label={t("workspace.runtime.closePreview")} onClick={onClose}>
        <span className="codicon codicon-close" aria-hidden="true" />
      </button>
    </header>
    {error ? <p className="bt-error-notice" role="alert">{error}</p> : resource
      ? <BrowserActivityList resource={resource} /> : <p role="status">{t("bottom.browser.activityLoading")}</p>}
  </ModalDialog>;
}
