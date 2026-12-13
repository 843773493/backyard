import { useEffect, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { listSessionCatalogChildren } from "../../api/session/sessionCatalog";
import { gatewayWorkspaceKey, type GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import type { GatewayWorkspace, SessionCatalogNode, SessionForkCreationKind } from "../../types/backend";
import { errorMessage } from "../../utils/errorMessage";

type Folder = Pick<SessionCatalogNode, "kind" | "node_id" | "name" | "session_id">;

export function SessionForkDestination({ workspaces, workspace, creationKind, disabled, onWorkspace, onChange }: {
  workspaces: readonly (GatewayWorkspace & GatewayWorkspaceRequestTarget)[];
  workspace: GatewayWorkspace;
  creationKind: SessionForkCreationKind;
  disabled: boolean;
  onWorkspace: (workspace: GatewayWorkspace, uri: string) => void;
  onChange: (uri: string, label: string) => void;
}) {
  const key = gatewayWorkspaceKey(workspace);
  const [folders, setFolders] = useState<Folder[]>([]);
  const [page, setPage] = useState<{ items: SessionCatalogNode[]; cursor?: string | null }>();
  const [more, setMore] = useState<string>();
  const [error, setError] = useState<string>();
  const [attempt, setAttempt] = useState(0);
  const parent = folders.at(-1);
  const root = (target: GatewayWorkspace) => `boxteam://${target.gateway_id}/workspace/${target.workspace_id}/resources`;

  useEffect(() => {
    const abort = new AbortController();
    void listSessionCatalogChildren(0, workspace, parent?.node_id, more, { signal: abort.signal })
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
  return <div className="fork-option-content">
    <label className="session-name-field"><span>{t("navigation.fork.destinationWorkspace")}</span>
      <select value={key} disabled={disabled} onChange={event => {
        const target = workspaces.find(item => gatewayWorkspaceKey(item) === event.target.value);
        if (target) onWorkspace(target, creationKind === "new_session_main" ? `${root(target)}/session` : "");
      }}>
        {workspaces.map(item => <option key={gatewayWorkspaceKey(item)} value={gatewayWorkspaceKey(item)}
          disabled={!item.gateway_connection_id && item.status !== "ready"}>{item.name}</option>)}
      </select>
    </label>
    <div className="fork-destination-path">
      {parent && <button type="button" disabled={disabled} onClick={() => navigate(folders.slice(0, -1))}>
        <span className="codicon codicon-arrow-up" aria-hidden="true" /> {t("navigation.fork.parentFolder")}
      </button>}
      <span title={folders.map(folder => folder.name).join(" / ")}>{parent?.name ?? workspace.name}</span>
      {creationKind === "new_session_main" && <button type="button" disabled={disabled} onClick={() => onChange(
        parent?.kind === "folder" ? `${root(workspace)}/folder/${parent.node_id}`
          : `${root(workspace)}/session${parent?.session_id ? `/${parent.session_id}` : ""}`,
        parent ? `${workspace.name} / ${folders.map(folder => folder.name).join(" / ")}` : workspace.name,
      )}>{t("navigation.fork.useFolder")}</button>}
    </div>
    {error ? <p className="bt-error-notice" role="alert">{error} <button type="button" className="bt-error-action" disabled={disabled} onClick={() => {
      setError(undefined);
      setAttempt(value => value + 1);
    }}>{t("navigation.fork.retryTasksRead")}</button></p> : !page ? <p role="status">{t("navigation.fork.loadingDestinations")}</p> : <>
      <div className="fork-destination-list">
        {page.items.filter(item => item.state === "active").map(item => <div key={item.node_id}>
          <button type="button" disabled={disabled} title={item.name} onClick={() => {
            if (item.kind === "folder") navigate([...folders, item]);
            else onChange(`${root(workspace)}/session/${item.session_id}`, `${workspace.name} / ${item.name}`);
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
