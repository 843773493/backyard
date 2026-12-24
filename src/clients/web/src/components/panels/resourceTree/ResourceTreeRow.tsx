import { t } from "../../../../../shared/core/i18n/index.js";
import PanelFeedback from "../../feedback/PanelFeedback";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import { useState, type ReactNode } from "react";
import { formatDateTime } from "../../../utils/format";
import type { ResourceThreadRef } from "../../../api/workspaceResources";
import { resourceThreadAssociations } from "../../../state/display/workspaceResourceDisplay";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import {
  actionLabelForKind,
  type ResourceDisplay,
  type ResourceDisplayAction,
  kindLabel,
  resourceMetadataRows,
  resourceTreeDescription,
  resourceKindIcon,
  resourceTreeStatus,
  resourceTreeTitle,
} from "../../../state/display/resourceDisplay";

function resourceActionIcon(action: ResourceDisplayAction): string {
  if (action === "delete") return "codicon-trash";
  if (action === "cancel" || action === "stop") return "codicon-debug-stop";
  if (action === "pause") return "codicon-debug-pause";
  if (action === "resume") return "codicon-debug-continue";
  return "codicon-settings-gear";
}

export default function ResourceTreeRow<Action extends ResourceDisplayAction>({
  resource,
  selected,
  busy,
  onControl,
  onOwnerControl,
  onCopy,
  onOpenTerminal,
  onOpenTerminalExtension,
  onOpenBrowser,
  onReplaceBrowser,
  extensionWindow = false,
  previewContext,
  canAttachCurrent = false,
  lifecycleControl,
}: {
  resource: ResourceDisplay<Action>;
  selected: boolean;
  busy: boolean;
  onControl: (action: Action) => void;
  onOwnerControl?: (resourceId: string, action: "promote" | "detach" | "attach", thread?: ResourceThreadRef) => void;
  onCopy: (resourceId: string) => void;
  onOpenTerminal: (resourceId: string) => void;
  onOpenTerminalExtension?: (resourceId: string) => void;
  onOpenBrowser: (resourceId: string) => void;
  onReplaceBrowser?: () => void;
  extensionWindow?: boolean;
  previewContext?: "thread" | "workspace";
  canAttachCurrent?: boolean;
  lifecycleControl?: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const metadataRows = expanded ? resourceMetadataRows(resource) : [];
  const canOpen = resource.status === "running" && resource.metadata.reconciliation_status === "verified"
    && (resource.metadata.retention_scope === "workspace" || resourceThreadAssociations(resource).length > 0);
  const title = resourceTreeTitle(resource);
  const description = resourceTreeDescription(resource);
  const openLabel = previewContext === "thread" ? t("resources.open.thread", kindLabel(resource.kind))
    : previewContext === "workspace" ? t("resources.open.workspaceBrowser")
      : resource.kind === "terminal" ? extensionWindow ? t("resources.open.extensionTerminalView") : t("resources.open.bottomTerminal")
        : extensionWindow ? t("resources.open.previewBrowser") : t("resources.open.extensionBrowser");

  const handleOpen = () => {
    if (resource.kind === "terminal" && canOpen) {
      onOpenTerminal(resource.resource_id);
      return;
    }
    if (resource.kind === "browser" && canOpen) {
      onOpenBrowser(resource.resource_id);
      return;
    }
    const resume = resource.kind === "browser" && resource.available_actions.find(action => action === "resume");
    if (resume) {
      onControl(resume);
      return;
    }
    setExpanded((open) => !open);
  };

  return (
    <article
      className={`resource-tree-item${selected ? " is-selected" : ""}${expanded ? " is-expanded" : ""}`}
      data-resource-kind={resource.kind}
      data-resource-status={resource.status}
      aria-busy={busy}
    >
      <div className="resource-tree-row">
        <button
          type="button"
          className="resource-tree-chevron"
          aria-label={expanded ? t("resources.collapse", title) : t("resources.expand", title)}
          aria-expanded={expanded}
          onClick={() => setExpanded((open) => !open)}
        >
          <span
            className={`codicon codicon-chevron-${expanded ? "down" : "right"}`}
            aria-hidden="true"
          />
        </button>
        <TooltipButton
          type="button"
          className="resource-tree-main"
          disabled={busy}
          onClick={handleOpen}
          tooltip={`${title} · ${description}`}
        >
          <span
            className={`resource-tree-kind codicon ${resourceKindIcon(resource.kind)}`}
            aria-hidden="true"
          />
          <span className="resource-tree-copy">
            <strong>{title}</strong>
            <small>{description}</small>
          </span>
          <span className={`resource-tree-status resource-status-${resource.status}`}>
            {selected ? t("resources.current") : resourceTreeStatus(resource)}
          </span>
        </TooltipButton>
      </div>

      {expanded ? (
        <div className="resource-tree-detail">
          <div className="resource-tree-actions" aria-label={t("resources.actions", title)}>
            {canOpen && resource.kind === "terminal" ? (
              <TooltipButton
                type="button"
                className="resource-action-open"
                disabled={busy}
                onClick={handleOpen}
                tooltip={openLabel}
                aria-label={openLabel}
              >
                <span className={`codicon ${extensionWindow ? "codicon-open-preview" : "codicon-terminal"}`} aria-hidden="true" />
              </TooltipButton>
            ) : null}
            {canOpen && resource.kind === "terminal" && onOpenTerminalExtension ? (
              <TooltipButton
                type="button"
                className="resource-action-extension"
                disabled={busy}
                onClick={() => onOpenTerminalExtension(resource.resource_id)}
                tooltip={t("resources.open.extensionTerminal")}
                aria-label={t("resources.open.extensionTerminal")}
              >
                <span className="codicon codicon-open-preview" aria-hidden="true" />
              </TooltipButton>
            ) : null}
            {canOpen && resource.kind === "browser" ? (
              <TooltipButton
                type="button"
                className="resource-action-open"
                disabled={busy}
                onClick={handleOpen}
                tooltip={openLabel}
                aria-label={openLabel}
              >
                <span className="codicon codicon-open-preview" aria-hidden="true" />
              </TooltipButton>
            ) : null}
          {resource.available_actions.map((action) => {
            const label = busy ? t("resources.busy") : actionLabelForKind(resource.kind, action);
            return (
              <TooltipButton
                key={action}
                type="button"
                className={`resource-action-${action}`}
                disabled={busy}
                onClick={() => onControl(action)}
                tooltip={label}
                aria-label={label}
              >
                <span className={`codicon ${resourceActionIcon(action)}`} aria-hidden="true" />
              </TooltipButton>
            );
          })}
            {resource.kind === "browser" && onReplaceBrowser &&
            (resource.status === "lost" || resource.available_actions.some(action => action === "resume")) ? (
              <TooltipButton
                type="button"
                className="resource-action-replace"
                disabled={busy}
                onClick={onReplaceBrowser}
                tooltip={t("resources.replaceBrowser")}
                aria-label={t("resources.replaceBrowser")}
              >
                <span className="codicon codicon-add" aria-hidden="true" />
              </TooltipButton>
            ) : null}
          </div>
          {["terminal", "browser"].includes(resource.kind) ? <div className="resource-tree-lifecycle">
            <span>{t(resource.metadata.retention_scope === "workspace" ? "resources.retainedInWorkspace" : "resources.releaseWithThread")}</span>
            {resource.metadata.retention_scope === "thread" && onOwnerControl ? <button type="button" className="resource-lifecycle-button" disabled={busy || resource.metadata.reconciliation_status !== "verified"} onClick={() => onOwnerControl(resource.resource_id, "promote")}>{t(resource.kind === "terminal" && typeof resource.metadata.command === "string" ? "resources.keepTerminalExecution" : "resources.keep")}</button> : null}
            {resourceThreadAssociations(resource).filter((ref) => extensionWindow || previewContext === "workspace" || ref.session_id === resource.session_id).map((ref) => <span className="resource-tree-association" key={`${ref.session_id}/${ref.thread_id}`}>
              <TooltipText tooltip={`${ref.session_id} / ${ref.thread_id}`}>{t("resources.thread", ref.thread_id.slice(-8))}</TooltipText>
              {onOwnerControl ? <button type="button" className="resource-lifecycle-button" disabled={busy || resource.metadata.reconciliation_status !== "verified"} onClick={() => onOwnerControl(resource.resource_id, "detach", ref)}>{t("resources.detach")}</button> : null}
            </span>)}
            {canAttachCurrent && onOwnerControl ? <button type="button" className="resource-lifecycle-button" disabled={busy || resource.metadata.reconciliation_status !== "verified"} onClick={() => onOwnerControl(resource.resource_id, "attach")}>{t("resources.attach")}</button> : null}
            {typeof resource.metadata.reclaim_at === "string" ? <span><TooltipText tooltip={t("resources.reclaimCancelHint")}>{t("resources.reclaim", formatDateTime(resource.metadata.reclaim_at))}</TooltipText></span> : null}
            {lifecycleControl}
            {typeof resource.metadata.error === "string" && resource.metadata.error ? <PanelFeedback summary={failureSummary(resource.metadata.error)} message={resource.metadata.error} /> : null}
          </div> : null}
          {metadataRows.length > 0 ? (
            <details className="resource-details">
              <summary>{t("resources.advanced")}</summary>
              <div className="resource-tree-lifecycle">
                <span>{t("resources.created", formatDateTime(resource.created_at) || t("resources.unknown"))}</span>
                {resource.ended_at ? <span>{t("resources.ended", formatDateTime(resource.ended_at))}</span> : null}
                <TooltipText tooltip={resource.resource_id}>ID {resource.resource_id}</TooltipText>
              </div>
              <button type="button" onClick={() => onCopy(resource.resource_id)}>

                {t("resources.copyId")}
              </button>
              <dl className="resource-detail-grid property-list">
                {metadataRows.map(([key, value]) => (
                  <div key={key} className="resource-detail-row">
                    <dt>{key}</dt>
                    <dd>{value}</dd>
                  </div>
                ))}
              </dl>
            </details>
          ) : null}
        </div>
      ) : null}
    </article>
  );
}
