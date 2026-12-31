import { t } from "../../../../../shared/core/i18n/index.js";
import PanelFeedback from "../../feedback/PanelFeedback";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import { useContext, useState } from "react";
import { formatDateTime } from "../../../utils/format";
import { gatewayWorkspaceOwner, runtimeResourceUri, workspaceOwnerFromKey, type WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import { ChatItemMenuContext, type ChatItemMenuAction } from "../../chat/itemContextMenu";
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
  workspace, onOpenEditor, onSource, onTogglePolicy, runtimeLabel,
}: {
  resource: ResourceDisplay<Action>;
  selected: boolean;
  busy: boolean;
  onControl: (action: Action) => void;
  onOwnerControl?: (resourceId: string, action: "promote") => void;
  onCopy: (resourceId: string) => void;
  onOpenTerminal: (resourceId: string) => void;
  onOpenTerminalExtension?: (resourceId: string) => void;
  onOpenBrowser: (resourceId: string, pageId?: string) => void;
  onReplaceBrowser?: () => void;
  extensionWindow?: boolean;
  previewContext?: "thread" | "workspace";
  workspace?: WorkspaceRequestSelection | null;
  onOpenEditor?: () => void;
  onSource?: () => void;
  onTogglePolicy?: () => Promise<void>;
  runtimeLabel?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const showMenu = useContext(ChatItemMenuContext);
  const { kind, resource_id: id, metadata } = resource;
  const runtime = kind === "terminal" || kind === "browser";
  const metadataRows = expanded && !runtime ? resourceMetadataRows(resource) : [];
  const canOpen = resource.status === "running" && resource.metadata.reconciliation_status === "verified";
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

  const pages = kind === "browser" && previewContext !== "workspace" && canOpen
    && metadata.resource_state !== "discarded" && Array.isArray(metadata.pages)
    ? metadata.pages.filter((page): page is { page_id: string; title?: string; url?: string } =>
      !!page && typeof page.page_id === "string" && /^page_[0-9a-f]{32}$/.test(page.page_id)) : [];
  const copy = (pageId?: string) => {
    if (!runtime || !workspace) return;
    const owner = typeof workspace === "string" ? workspaceOwnerFromKey(workspace) : gatewayWorkspaceOwner(workspace);
    onCopy(runtimeResourceUri(owner, kind, id, pageId));
  };
  const row = (page?: typeof pages[number]) => {
    const label = page ? page.title || page.url || t("resources.kind.browser") : title;
    const open = page ? () => onOpenBrowser(id, page.page_id) : handleOpen;
    const copyLabel = t(page ? "bottom.browser.copyPage" : kind === "browser" ? "bottom.browser.copyInstance" : "navigation.clipboard.copyUri");
    const menu = (source: HTMLElement, anchor: HTMLElement | { x: number; y: number }) => {
      const actions: ChatItemMenuAction[] = [];
      const add = (key: string, text: string, run: ChatItemMenuAction["run"], options?: Partial<ChatItemMenuAction>) =>
        actions.push({ id: key, label: text, tooltip: text, run, ...options });
      if (canOpen) add("open", openLabel, open);
      if (!page && canOpen && onOpenEditor) add("editor", t("bottom.browser.openEditorView"), onOpenEditor);
      if (!page && canOpen && kind === "terminal" && onOpenTerminalExtension) add("extension", t("resources.open.extensionTerminal"), () => onOpenTerminalExtension(id));
      if (runtime && workspace) add("copyUri", copyLabel, () => copy(page?.page_id));
      if (!page) {
        if (onSource) add("source", t("bottom.browser.source"), onSource, { separatorBefore: true });
        if (runtime && metadata.retention_scope === "thread" && metadata.reconciliation_status === "verified" && onOwnerControl
          && (!Array.isArray(metadata.available_actions) || metadata.available_actions.includes("promote"))) {
          add("keep", t("resources.keep"), () => onOwnerControl(id, "promote"), { separatorBefore: !onSource });
        }
        if (onTogglePolicy) add("keepAlive", t("bottom.browser.keepRunning"), onTogglePolicy, {
          checked: metadata.resource_policy === "keep_alive", tooltip: t("bottom.browser.keepRunningHint") });
        if (kind === "browser" && onReplaceBrowser && (resource.status === "lost" || resource.available_actions.some(action => action === "resume"))) {
          add("replace", t("resources.replaceBrowser"), onReplaceBrowser);
        }
        resource.available_actions.forEach((action, index) => add(action, actionLabelForKind(kind, action),
          () => onControl(action), { separatorBefore: index === 0, enabled: !busy }));
      }
      showMenu?.({ source, anchor, actions, label: t("resources.actions", label) });
    };
    const expandable = !page && (!runtime || pages.length > 0);
    const hint = [label, page ? page.url : description, !page && runtimeLabel,
      !page && runtime && t(metadata.retention_scope === "workspace" ? "resources.retainedInWorkspace" : "resources.releaseWithThread"),
      !page && t("resources.created", formatDateTime(resource.created_at))].filter(Boolean).join(" · ");
    return <div key={page?.page_id ?? id} className={page ? "resource-tree-row resource-tree-tab" : "resource-tree-row"}
      onContextMenu={event => { event.preventDefault(); menu(event.currentTarget, { x: event.clientX, y: event.clientY }); }}
      onKeyDown={event => {
        if (event.key === "ContextMenu" || event.shiftKey && event.key === "F10") {
          event.preventDefault(); menu(event.currentTarget, event.target as HTMLElement);
        }
      }}>
      {expandable ? <TooltipButton type="button" className="resource-tree-chevron" aria-expanded={expanded}
        tooltip={expanded ? t("resources.collapse", label) : t("resources.expand", label)}
        aria-label={expanded ? t("resources.collapse", label) : t("resources.expand", label)}
        onClick={() => setExpanded(!expanded)}>
        <span className={`codicon codicon-chevron-${expanded ? "down" : "right"}`} aria-hidden="true" />
      </TooltipButton> : <span className="resource-tree-chevron" />}
      <TooltipButton type="button" className="resource-tree-main" disabled={busy} onClick={open} tooltip={hint}>
        <span className={`resource-tree-kind codicon ${page ? "codicon-globe" : resourceKindIcon(kind)}`} aria-hidden="true" />
        <span className="resource-tree-copy"><strong>{label}</strong><small>{page ? page.url : description}</small></span>
        {!page && <span className={`resource-tree-status resource-status-${resource.status}`}>
          {runtimeLabel ?? (selected ? t("resources.current") : resourceTreeStatus(resource))}
        </span>}
      </TooltipButton>
      {(page || kind === "terminal") && workspace && <TooltipButton type="button" className="resource-tree-shortcut"
        tooltip={copyLabel} aria-label={copyLabel} onClick={() => copy(page?.page_id)}><span className="codicon codicon-copy" /></TooltipButton>}
      <TooltipButton type="button" aria-haspopup="menu" className="resource-tree-shortcut"
        tooltip={t("resources.actions", label)} aria-label={t("resources.actions", label)}
        onClick={event => menu(event.currentTarget, event.currentTarget)}><span className="codicon codicon-ellipsis" /></TooltipButton>
    </div>;
  };
  return <article className={`resource-tree-item${selected ? " is-selected" : ""}${expanded ? " is-expanded" : ""}`}
    data-resource-id={id} data-resource-kind={kind} data-resource-status={resource.status} aria-busy={busy}>
    {row()}
    {expanded && pages.map(page => row(page))}
    {typeof metadata.error === "string" && metadata.error && <PanelFeedback summary={failureSummary(metadata.error)} message={metadata.error} />}
    {expanded && !runtime && <div className="resource-tree-detail">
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
      }
    </article>;
}
