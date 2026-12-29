import PanelFeedback from '../feedback/PanelFeedback.js';
import ListFeedback from '../feedback/ListFeedback.js';
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { listSessionCatalogChildren } from "../../api/session/sessionCatalog";
import { catalogResourceUri, gatewayWorkspaceOwner, workspaceRequestKey, workspaceResourceUri, type GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import type { GatewayWorkspace, SessionCatalogNode, SessionForkCreationKind } from "../../types/backend";
import { errorMessage } from "../../utils/errorMessage";

type Folder = Pick<SessionCatalogNode, "kind" | "node_id" | "name">;

type DestinationWorkspace = GatewayWorkspace & GatewayWorkspaceRequestTarget;
export type ShowForkWorkspaceMenu = (anchor: HTMLButtonElement, options: {
  label: string;
  selected: string;
  items: readonly { id: string; label: string; description?: string; disabled: boolean; workspace: DestinationWorkspace }[];
  onSelect: (option: { workspace: DestinationWorkspace }) => void;
}) => () => void;

export function SessionForkDestination({ workspaces, workspace, creationKind, disabled, showWorkspaceMenu, onWorkspace, onChange }: {
  workspaces: readonly DestinationWorkspace[];
  workspace: DestinationWorkspace;
  creationKind: SessionForkCreationKind;
  disabled: boolean;
  showWorkspaceMenu: ShowForkWorkspaceMenu;
  onWorkspace: (workspace: DestinationWorkspace, uri: string) => void;
  onChange: (uri: string, label: string) => void;
}) {
  const closeMenu = useRef<() => void>(undefined);
  useLayoutEffect(() => () => closeMenu.current?.(), [workspaces, disabled, creationKind]);
  const label = t('navigation.fork.destinationWorkspace');
  const [folders, setFolders] = useState<Folder[]>([]);
  const [page, setPage] = useState<{ items: SessionCatalogNode[]; cursor?: string | null }>();
  const [more, setMore] = useState<string>();
  const [error, setError] = useState<string>();
  const [attempt, setAttempt] = useState(0);
  const parent = folders.at(-1);
  const root = (target: GatewayWorkspace) => `${workspaceResourceUri(gatewayWorkspaceOwner(target))}/resources`;

  useEffect(() => {
    const abort = new AbortController();
    void listSessionCatalogChildren(0, workspace, parent?.node_id, more, { signal: abort.signal, requireCurrent: true })
      .then(result => {
        if (!abort.signal.aborted) setPage(prior => ({
          items: more ? [...(prior?.items ?? []), ...result.items] : result.items,
          cursor: result.cursor,
        }));
      }).catch(cause => { if (!abort.signal.aborted) setError(errorMessage(cause)); });
    return () => abort.abort();
  }, [workspace, parent?.node_id, more, attempt]);

  const navigate = (path: Folder[]) => {
    setFolders(path);
    setPage(undefined);
    setMore(undefined);
    setError(undefined);
  };
  const retry = () => {
    setError(undefined);
    setAttempt(value => value + 1);
  };
  return <div className="fork-option-content">
    <div className="session-name-field"><span>{label}</span>
      <button type="button" className="backyard-search-trigger" aria-label={`${label} · ${workspace.name}`}
        aria-haspopup="listbox" aria-expanded="false" disabled={disabled} onClick={event => {
          closeMenu.current = showWorkspaceMenu(event.currentTarget, {
            label, selected: workspaceRequestKey(workspace),
            items: workspaces.map(item => ({
              id: workspaceRequestKey(item), label: item.name, workspace: item,
              description: item.remote_gateways.find(route => route.gateway_connection_id === item.gateway_connection_id)?.name
                ?? (workspaces.some(other => other !== item && other.name === item.name) ? item.workspace_id : undefined),
              disabled: !item.gateway_connection_id && item.status !== 'ready',
            })),
            onSelect: ({ workspace: target }) => onWorkspace(target,
              creationKind === 'new_session_main' ? `${root(target)}/session` : ''),
          });
        }}>
        <span>{workspace.name}</span><span className="codicon codicon-chevron-down" aria-hidden="true" />
      </button>
    </div>
    <div className="fork-destination-path">
      {page && error && <PanelFeedback message={error} retry={retry} retrying={disabled} />}
      {parent && <button type="button" disabled={disabled} onClick={() => navigate(folders.slice(0, -1))}>
        <span className="codicon codicon-arrow-up" aria-hidden="true" /> {t("navigation.fork.parentFolder")}
      </button>}
      <span title={folders.map(folder => folder.name).join(" / ")}>{parent?.name ?? workspace.name}</span>
      {creationKind === "new_session_main" && <button type="button" disabled={disabled} onClick={() => onChange(
        parent ? catalogResourceUri(gatewayWorkspaceOwner(workspace), parent.kind, parent.node_id) : `${root(workspace)}/session`,
        parent ? `${workspace.name} / ${folders.map(folder => folder.name).join(" / ")}` : workspace.name,
      )}>{t("navigation.fork.useFolder")}</button>}
    </div>
    {error && !page ? <ListFeedback kind="error" message={error} retry={retry} retrying={disabled} /> : !page ? <ListFeedback kind="loading" message={t("navigation.fork.loadingDestinations")} /> : <>
      <div className="fork-destination-list">
        {page.items.filter(item => item.state === "active").map(item => <div key={item.node_id}>
          <button type="button" disabled={disabled} title={item.name} onClick={() => {
            if (item.kind === "folder") navigate([...folders, item]);
            else onChange(catalogResourceUri(gatewayWorkspaceOwner(workspace), item.kind, item.node_id), `${workspace.name} / ${item.name}`);
          }}>
            <span className={`codicon codicon-${item.kind === "folder" ? "folder" : "comment-discussion"}`} aria-hidden="true" />
            <span>{item.name}</span>
          </button>
          {item.kind === "session" && item.has_children && <button type="button" disabled={disabled}
            aria-label={t("navigation.fork.browseDestination", item.name)}
            onClick={() => navigate([...folders, item])}><span className="codicon codicon-chevron-right" aria-hidden="true" /></button>}
        </div>)}
      </div>
      {page.cursor && <button type="button" disabled={disabled || more === page.cursor}
        onClick={() => setMore(page.cursor || undefined)}>{t("navigation.fork.moreDestinations")}</button>}
    </>}
  </div>;
}
