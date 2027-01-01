import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index";
import { streamFederatedSearch } from "../../api/stream/federatedSearch";
import { getSessionCatalogBreadcrumb, listSessionCatalogChildren } from "../../api/session/sessionCatalog";
import { catalogResourceUri, workspaceOwnerFromKey, workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import type { SessionResourceExplorerController } from "../../hooks/session/useSessionResourceExplorer";
import type { SessionCatalogNode, SessionCatalogPage } from "../../types/backend";
import { copyTextToClipboard } from "../../utils/clipboard";
import { errorMessage } from "../../utils/errorMessage";
import AnchoredOverlay from "../overlays/AnchoredOverlay";
import WarmActionDialog from "../overlays/WarmActionDialog";
import type { CatalogDragItem } from "./useSessionResourceTreeNavigation";

export interface CatalogActions {
  markRead: (workspace: string, ids: string[]) => void;
  attach: (value: string, check: () => void) => Promise<void>;
  openGroup: (route: string, ids: string[]) => Promise<void>;
  archive: (route: string, id: string, revision: number) => Promise<void>;
  deleteSession: (route: string, id: string, revision: number) => Promise<void>;
}

type Row = { item: CatalogDragItem; name: string };
export interface CatalogMenu {
  x: number; y: number; route: string; rows: Row[]; roots: Row[];
  toggle: () => void; selected: boolean;
}
type Position = "before" | "after" | "inside";

function Destination({ menu, close, place, group }: {
  group: boolean;
  menu: CatalogMenu; close: () => void;
  place: (parent: string | null, position: Position, anchor: string | undefined, revision: number, name?: string) => Promise<void>;
}) {
  const sameParent = menu.roots.every(row => row.item.parentNodeId === menu.roots[0].item.parentNodeId);
  const initialParent = group && sameParent ? menu.roots[0].item.parentNodeId : null;
  const [chosen, setChosen] = useState(!group || sameParent);
  const [locatedRevision, setLocatedRevision] = useState<number>();
  const [locating, locate] = useState<string | null>(initialParent);
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<{ id: string; path: string }[]>();
  const [path, setPath] = useState<SessionCatalogNode[]>([]);
  const [page, setPage] = useState<SessionCatalogPage>();
  const [cursor, setCursor] = useState<string>();
  const [error, setError] = useState<string>();
  const [candidate, choose] = useState<SessionCatalogNode>();
  const [position, setPosition] = useState<Position>("inside");
  const parent = path.at(-1)?.node_id ?? null;
  useEffect(() => {
    const controller = new AbortController();
    const route = workspaceRequestTargetFromKey(menu.route);
    const { signal } = controller;
    const failed = (cause: unknown) => { if (!signal.aborted) setError(errorMessage(cause)); };
    if (locating) {
      void getSessionCatalogBreadcrumb(0, route, locating, { signal, requireCurrent: true }).then(result => {
        if (signal.aborted) return;
        const target = result.items.at(-1);
        if (!target || target.node_id !== locating || result.items.some(node => node.state !== "active" || node.archived_at
          || menu.rows.some(row => row.item.nodeId === node.node_id))) throw new Error(t("tree.changed"));
        navigate(result.items.slice(0, -1), result.catalog_revision);
        choose(target);
      }).catch(failed);
    } else if (query.trim()) {
      const timer = setTimeout(() => {
        void streamFederatedSearch(0, { scope: { mode: "selected", owners: [
          { gateway_id: route.gateway_id, workspace_id: route.workspace_id },
        ] }, queries: [{ category: "catalog", operation: "name", contract_version: 1, query: query.trim(),
          match_mode: "fuzzy", limit: 50, file_targets: [], diagnostic_targets: [], allow_catalog_mirror: false }],
          continuations: [], max_results: 50 }, { route, signal, onEvent(event) {
            const page = event.page?.catalog;
            if (page && !signal.aborted) setHits(page.items.map(hit => {
              if (!hit.node) throw new Error(t("tree.changed"));
              return { id: hit.node.node_id, path: hit.relative_path || hit.node.name };
            }));
          } }).then(summary => {
            const branch = summary.branches[0];
            if (!branch || !["complete", "limited"].includes(branch.state)) throw new Error(branch?.message || t("tree.changed"));
            if (!signal.aborted) setHits(current => current ?? []);
          }).catch(failed);
      }, 220);
      return () => { clearTimeout(timer); controller.abort(); };
    } else void listSessionCatalogChildren(0, route, parent, cursor,
      { signal: controller.signal, requireCurrent: true }).then(next => {
        if (signal.aborted) return;
        if (locatedRevision !== undefined && next.catalog_revision !== locatedRevision) throw new Error(t("tree.changed"));
        setPage(old => cursor && old ? { ...next, items: [...old.items, ...next.items] } : next);
      }).catch(failed);
    return () => controller.abort();
  }, [menu, parent, cursor, query, locating, locatedRevision]);
  const navigate = (next: SessionCatalogNode[], revision = page?.catalog_revision) => {
    setChosen(true); setLocatedRevision(revision);
    locate(null); setQuery(""); setHits(undefined);
    setPath(next); setCursor(undefined); setPage(undefined); setError(undefined); choose(undefined); setPosition("inside");
  };
  const selected = new Set(menu.rows.map(row => row.item.nodeId));
  const searching = !!query.trim() || !!locating;
  return <WarmActionDialog open title={t(group ? "tree.group" : "tree.target")} problem={error}
    inputLabel={group ? t("tree.groupName") : undefined} initialValue={group ? t("navigation.folder.newName") : ""}
    confirmText={t(`tree.${position}`)}
    onClose={close} confirmDisabled={!chosen || searching || !page || !!error || (!candidate && position !== "inside")}
    onConfirm={async name => {
      if (!chosen || searching || !page) throw new Error(t("tree.changed"));
      await place(position === "inside" ? candidate?.node_id ?? parent : parent, position,
        position === "inside" ? undefined : candidate?.node_id, page.catalog_revision, group ? name.trim() : undefined);
    }}>
    <div className="fork-option-content">
      <label className="session-name-field">{t("tree.findDestination")}
        <input type="search" value={query} onChange={event => {
          setChosen(false); setLocatedRevision(page?.catalog_revision ?? locatedRevision); setCursor(undefined); setPage(undefined);
          setQuery(event.target.value); setHits(undefined); setError(undefined); locate(null);
          choose(undefined); setPosition("inside");
        }} />
      </label>
      {searching ? <div className="fork-destination-list">
        {hits?.map(hit => <div key={hit.id}><button type="button" disabled={selected.has(hit.id)}
          onClick={() => locate(hit.id)}>{hit.path}</button></div>)}
        {!error && !hits?.length && <span>{t(hits ? "tree.noTargets" : "navigation.fork.loadingDestinations")}</span>}
      </div> : <>
      <div className="fork-destination-path">
        {!!path.length && <button type="button" onClick={() => navigate(path.slice(0, -1))}>{t("navigation.fork.parentFolder")}</button>}
        <button type="button" aria-pressed={chosen && !candidate} onClick={() => { setChosen(true); choose(undefined); setPosition("inside"); }}>
          {path.map(item => item.name).join(" / ") || t("tree.root")}
        </button>
      </div>
      <div className="fork-destination-list">
        {page?.items.map(node => <div key={node.node_id}>
          <button type="button" disabled={selected.has(node.node_id) || node.state !== "active"}
            aria-pressed={node.node_id === candidate?.node_id} onClick={() => { setChosen(true); choose(node); }}>
            <span className={"codicon codicon-" + (node.node_id === candidate?.node_id ? "check" : node.kind === "folder" ? "folder" : "comment")} />
            <span>{node.name}</span>
          </button>
          {node.has_children && !selected.has(node.node_id) && <button type="button" onClick={() => navigate([...path, node])}
            aria-label={t("navigation.fork.browseDestination", node.name)}><span className="codicon codicon-chevron-right" /></button>}
        </div>)}
      </div>
      {page?.cursor && <button type="button" disabled={cursor === page.cursor}
        onClick={() => { setLocatedRevision(page.catalog_revision); setCursor(page.cursor ?? undefined); }}>{t("navigation.fork.moreDestinations")}</button>}
      {!chosen && <div role="status">{t("tree.chooseParent")}</div>}
      {candidate && <div>{t("tree.target")} · {candidate.name}</div>}
      {!group && <div className="fork-destination-path">{(["before", "inside", "after"] as const).map(value =>
        <label key={value}><input type="radio" checked={position === value} disabled={!candidate && value !== "inside"}
          onChange={() => setPosition(value)} />{t(`tree.${value}`)}</label>)}</div>}
      </>}
    </div>
  </WarmActionDialog>;
}

export default function CatalogSelection({ menu, explorer, actions, check, cut, paste, deleted, close, fail }: {
  menu: CatalogMenu; explorer: SessionResourceExplorerController; actions: CatalogActions;
  check: (item?: CatalogDragItem) => void; cut: () => void; paste?: () => void;
  deleted: (workspace: string, current: boolean) => Promise<void>;
  close: () => void; fail: (title: string, cause: unknown) => void;
}) {
  const [view, show] = useState<"menu" | "move" | "group" | "delete" | "result">("menu");
  const [results, update] = useState<{ name: string; value: string; done: boolean }[]>([]);
  const [busy, setBusy] = useState(false);
  const items = menu.rows.map(row => row.item);
  const first = items[0];
  const workspace = first.workspaceId;
  const ids = items.flatMap(item => item.kind === "session" ? [item.sessionId] : []);
  const references = (titles: boolean) => menu.rows.map(({ item, name }) => {
    const uri = catalogResourceUri(workspaceOwnerFromKey(workspace), item.kind === "session" ? "session" : "folder",
      item.kind === "session" ? item.sessionId : item.nodeId);
    return titles ? name + " · " + uri : uri;
  }).join("\n");
  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const manage = async (remove: boolean) => {
    check();
    const rows = remove ? menu.roots : [...menu.rows].reverse();
    show("result");
    setBusy(true);
    const status = rows.map(({ name }) => ({ name, value: t("tree.staged"), done: false }));
    const publish = () => update([...status]);
    publish();
    try {
      for (const [index, { item }] of rows.entries()) {
        if (!mounted.current) break;
        status[index] = { ...status[index], value: t("tree.submitted") };
        publish();
        try {
          check(item);
          if (item.kind === "session") {
            await (remove ? actions.deleteSession : actions.archive)(menu.route, item.sessionId, item.revision!);
          } else if (remove) {
            const task = await explorer.deleteSessionFolder(workspace, item.nodeId, item.parentNodeId, item.revision);
            await deleted(workspace, await task.completion);
          }
          status[index] = { ...status[index], value: t("tree.done"), done: true };
        } catch (error) { status[index] = { ...status[index], value: errorMessage(error) }; }
        publish();
      }
    } finally { setBusy(false); }
  };
  if (view === "result") {
    return <WarmActionDialog open title={t("tree.catalogBatch", results.filter(row => row.done).length, results.length)}
      confirmText={t("dialogs.close")} busy={busy} onConfirm={async () => close()} onClose={close}>
      <div aria-live="polite">{results.map(({ name, value }, i) => <p key={i}>{name} · {value}</p>)}</div>
    </WarmActionDialog>;
  }
  if (view === "delete") return <WarmActionDialog open title={t("navigation.sessions.permanentlyDelete")} danger
    description={t("tree.removeTree", menu.roots.length)} confirmText={t("navigation.delete")}
    onClose={close} closeOnConfirm={false} onConfirm={() => manage(true)}>
    {menu.roots.map(({ item, name }) => <p key={item.nodeId}>{name} · {item.nodeId}</p>)}
  </WarmActionDialog>;
  if (view === "move" || view === "group") return <Destination menu={menu} group={view === "group"} close={close}
    place={async (parent, position, anchor, revision, name) => {
      check();
      await explorer.placeCatalogNodes(workspace, items, parent, position, anchor, name, revision);
    }} />;
  const action = (label: string, icon: string, run: () => void | Promise<void>, dismiss = true) =>
    <button type="button" role="menuitem" onClick={() => {
      try {
        const result = run();
        if (dismiss) close();
        void result?.catch(error => fail(t(label), error));
      } catch (error) { close(); fail(t(label), error); }
    }}><span className={"codicon codicon-" + icon + " agent-sessions-menu-item-icon"} aria-hidden="true" />
      <span className="agent-sessions-menu-item-label">{t(label)}</span></button>;
  return <AnchoredOverlay open point={menu} placement="bottom-start" offset={2} manageFocus onClose={close}>
    <div role="menu" className="agent-sessions-session-menu" aria-label={t("tree.count", items.length)}>
      {action(menu.selected ? "tree.remove" : "tree.add", "list-selection", menu.toggle)}
      {action("tree.copyUri", "copy", () => copyTextToClipboard(references(false)))}
      {action("tree.references", "link", () => copyTextToClipboard(references(true)))}
      {action("workbench.resource.attachToChat", "add", () => actions.attach(references(false), check))}
      {ids.length === items.length && <>
        {action("tree.openGroup", "split-horizontal", () => { check(); return actions.openGroup(menu.route, ids); })}
        {ids.length > 1 && action("tree.read", "check", () => actions.markRead(workspace, ids))}
        {action("tree.archiveBatch", "archive", () => manage(false), false)}
      </>}
      {action("fileTree.relocation.cut", "scissors", () => { check(); cut(); })}
      {paste && action("fileTree.menu.paste", "clippy", () => { check(); paste(); })}
      {action("tree.move", "move", () => show("move"), false)}
      {action("tree.group", "new-folder", () => show("group"), false)}
      {explorer.canUndoPlacement(workspace) && action("tree.undo", "discard", () => { check(); return explorer.placeCatalogNodes(workspace, [], null, "undo"); })}
      {action("navigation.sessions.permanentlyDelete", "trash", () => show("delete"), false)}
    </div>
  </AnchoredOverlay>;
}
