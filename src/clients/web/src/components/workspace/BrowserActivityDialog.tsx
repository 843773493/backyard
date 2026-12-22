import type { WorkspaceRequestSelection } from "../../api/workspaceIdentity";
import { useEffect, useState } from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import { getWorkspaceResource, observeWorkspaceResources, type WorkspaceResourceDTO } from "../../api/workspaceResources";
import { errorMessage } from "../../utils/errorMessage";
import { formatLocalTimestamp } from "../../utils/format";
import ModalDialog from "../overlays/ModalDialog";
import { statusLabel } from "../../state/display/resourceDisplay";
import { TooltipText } from "../overlays/TooltipButton";
import CopyButton from "../feedback/CopyButton";
import PanelFeedback from "../feedback/PanelFeedback";
import ListFeedback from "../feedback/ListFeedback";

const activityLabels = new Map([
  ["read", t("bottom.browser.action.read")],
  ["navigate:url", t("bottom.browser.action.navigate:url")],
  ["command:goto", t("bottom.browser.action.navigate:url")],
  ["page_navigation", t("bottom.browser.action.navigate:url")],
  ["navigate:reload", t("bottom.browser.action.navigate:reload")],
  ["command:reload", t("bottom.browser.action.navigate:reload")],
  ["navigate:back", t("bottom.browser.action.navigate:back")],
  ["command:back", t("bottom.browser.action.navigate:back")],
  ["navigate:forward", t("bottom.browser.action.navigate:forward")],
  ["command:forward", t("bottom.browser.action.navigate:forward")],
  ["navigate:new_tab", t("bottom.browser.action.navigate:new_tab")],
  ["command:newPage", t("bottom.browser.action.navigate:new_tab")],
  ["page_opened", t("bottom.browser.action.navigate:new_tab")],
  ["navigate:activate_tab", t("bottom.browser.action.navigate:activate_tab")],
  ["command:activatePage", t("bottom.browser.action.navigate:activate_tab")],
  ["navigate:close_tab", t("bottom.browser.action.navigate:close_tab")],
  ["command:closePage", t("bottom.browser.action.navigate:close_tab")],
  ["page_closed", t("bottom.browser.action.navigate:close_tab")],
  ["click", t("bottom.browser.action.click")],
  ["hover", t("bottom.browser.action.hover")],
  ["type", t("bottom.browser.action.type")],
  ["drag", t("bottom.browser.action.drag")],
  ["dialog", t("bottom.browser.action.dialog")],
  ["screenshot", t("bottom.browser.action.screenshot")],
  ["capture-screenshot", t("bottom.browser.action.screenshot")],
  ["run", t("bottom.browser.action.run")],
  ["open-html", t("bottom.browser.action.open-html")],
  ["recording", t("bottom.browser.action.recording")],
  ["agent-lock", t("bottom.browser.action.agent-lock")],
  ["start", t("bottom.browser.action.start")],
  ["close", t("bottom.browser.action.close")],
  ["delete", t("bottom.browser.action.delete")],
  ["selectElement", t("bottom.browser.action.selectElement")],
  ["selectFiles", t("bottom.browser.action.selectFiles")],
]);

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
        {" · "}<TooltipText tooltip={action}>{activityLabels.get(action) ?? action}</TooltipText>
        {" · "}<TooltipText tooltip={status}>{status === "observed" ? t("bottom.browser.observed") : statusLabel(status)}</TooltipText>
        {page_id && <> · <TooltipText tooltip={page_id}>{t("bottom.browser.page", page_id.slice(-8))}</TooltipText>
          <CopyButton text={page_id} iconOnly label={t("bottom.browser.copyPage")} /></>}
      </li>)}</ol>
  </>;
}

/** 展开才读取目标 Browser，关闭只撤销本视图；失效观察走原共享入口。 */
export function BrowserActivityDialog({ workspaceId, browserId, onClose }: { workspaceId: WorkspaceRequestSelection; browserId: string; onClose: () => void }) {
  const [resource, setResource] = useState<WorkspaceResourceDTO>();
  const [error, setError] = useState<string>();
  const [attempt, setAttempt] = useState(0);
  const retry = () => { setError(undefined); setAttempt(value => value + 1); };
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
  }, [workspaceId, browserId, attempt]);
  const count = resource?.metadata?.recent_activity;
  const title = Array.isArray(count) ? t("bottom.browser.recentActivity", formatNumber(count.length))
    : t("bottom.browser.activityTitle");
  return <ModalDialog className="workspace-dialog browser-activity-dialog" aria-label={title} initialFocus=".workspace-dialog-icon-button" onClose={onClose}>
    <header className="workspace-dialog-header dialog-heading">
      <strong>{title}</strong>
      {resource && error && <PanelFeedback message={error} retry={retry} />}
      <button type="button" className="workspace-dialog-icon-button" aria-label={t("bottom.browser.closeActivity")} onClick={onClose}>
        <span className="codicon codicon-close" aria-hidden="true" />
      </button>
    </header>
    <div className="dialog-scroll-body">
      {resource ? <BrowserActivityList resource={resource} /> : error
        ? <ListFeedback kind="error" message={error} retry={retry} />
        : <ListFeedback kind="loading" message={t("bottom.browser.activityLoading")} />}
    </div>
  </ModalDialog>;
}
