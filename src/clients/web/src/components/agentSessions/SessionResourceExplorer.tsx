import CatalogSelection, { type CatalogActions, type CatalogMenu } from "./CatalogSelection";
import { workspaceRequestKey } from "../../api/workspaceIdentity";
import { useResourceTreeSelection, useTreeUndo } from "../../hooks/useResourceTreeSelection";
import TreeNameInput from "../overlays/TreeNameInput";
import type { CatalogDragItem } from "./useSessionResourceTreeNavigation";
import PanelFeedback from '../feedback/PanelFeedback.js';
import { formatNumber, t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { resolveCatalogSearchTarget } from "../../api/gateway/catalogSearch";
import { getSessionCatalogBreadcrumb } from "../../api/session/sessionCatalog";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  useSessionResourceExplorer,
  type ProjectedCatalogBranchState,
} from "../../hooks/session/useSessionResourceExplorer";
import type {
  GatewayWorkspace,
  Session,
  WorkspaceNavigationNode,
} from "../../types/backend";
import type {
  SessionCatalogOutboxRuntime,
  SessionCatalogOutboxSnapshot,
} from "../../hooks/session/sessionCatalogOutboxRuntime";
import type { CatalogProjectedNode } from "../../state/session/sessionCatalogProjection";
import SessionActivityIndicator from "./SessionActivityIndicator";
import SessionStatusIcon from "./SessionStatusIcon";
import {
  buildSessionActivity,
  type SessionActivityBadge,
  type SessionActivityNode,
} from "../../state/session/sessionActivityBadges";
import {
  remoteGatewayName,
  workspaceFailurePresentation,
  workspaceHoverTitle,
  sessionCatalogHoverTitle,
  workspaceStatusPresentation,
} from "./agentSessionsUtils";
import { sessionScopeKey } from "../../state/session/sessionScope";
import {
  sessionResourceDropTargetKey,
  type SessionResourceDragItem,
  type SessionResourceDropTarget,
} from "./sessionResourceDrag";
import SessionResourceOverlays, {
  type SessionFolderContextMenu,
  type SessionResourceDialog,
  type WorkspaceFolderContextMenu,
  type WorkspaceFolderEditor,
} from "./SessionResourceOverlays";
import { buildWorkspaceNavigationSyncKey } from "../../hooks/sessionResourceExplorer/resourceTreeSync";
import { useSessionResourceTreeNavigation } from "./useSessionResourceTreeNavigation";
import { errorDiagnostic } from "../../utils/errorMessage";
import { useCatalogReveal, type CatalogRevealRequest } from "../../hooks/sessionResourceExplorer/useCatalogReveal";
import TooltipButton from "../overlays/TooltipButton";

export interface SessionResourceExplorerActions {
  refresh: () => void;
  collapseAll: () => void;
}

interface SessionResourceExplorerProps {
  catalogActions?: CatalogActions;
  onActionsChange?: (actions?: SessionResourceExplorerActions) => void;
  catalogReveal?: CatalogRevealRequest;
  apiPort: number;
  workspaces: GatewayWorkspace[];
  activeWorkspaceId: string | null;
  currentSessionId: string;
  currentSessionWorkspaceId: string | null;
  currentSessionConnectionId?: string;
  selectedSessionKey: string | null;
  searchOpen: boolean;
  searchQuery: string;
  workspaceSwitching: boolean;
  removingWorkspaceIds: ReadonlySet<string>;
  onActivateWorkspace: (workspaceId: string) => Promise<void>;
  onSetWorkspaceParent: (
    workspaceId: string,
    parentWorkspaceId: string | null,
  ) => Promise<void>;
  onCreateCatalogSession: (workspaceId: string, locationName: string, parentNodeId?: string) => void;
  onSessionFolderDeleted: (
    workspaceId: string,
    deletedCurrentSession: boolean,
  ) => Promise<void>;
  catalogRefreshVersions: ReadonlyMap<string, number>;
  sessionCatalogOutboxRuntime?: SessionCatalogOutboxRuntime | null;
  sessionCatalogOutboxSnapshot?: SessionCatalogOutboxSnapshot;

  onSelectSession: (workspaceId: string, sessionId: string) => void | Promise<void>;
  onCloseSearch: () => void;
  onPinSession?: (workspaceId: string, sessionId: string) => void;
  onStatusChange: (message: string) => void;
  onOpenDiagnostic: (title: string, detail: string) => void;
  onOpenWorkspaceMenu: (workspace: GatewayWorkspace, x: number, y: number, sort?: () => void) => void;
  onOpenSessionMenu: (session: Session, workspaceId: string, x: number, y: number, organize?: () => void, sort?: () => void) => void;
  runningSessionKeys: ReadonlySet<string>;
  unreadSessionKeys: ReadonlySet<string>;
  onRequestAddWorkspace: (parentNodeId?: string) => void;
  onOpenConnectionManager: () => void;
  onReconnectWorkspace: (workspaceId: string) => Promise<void>;
  onManageBackend: (workspaceId: string) => Promise<void>;
}

/**
 * 把导航树、子工作区与已加载的目录分支摊平成会话状态聚合用的树。
 * 节点 id 直接复用展开态 id，聚合结果才能按同一身份挂到折叠图标上。
 */
function buildSessionActivityNodes(
  navigationNodes: readonly WorkspaceNavigationNode[],
  workspaces: readonly GatewayWorkspace[],
  branches: ReadonlyMap<string, ProjectedCatalogBranchState>,
): SessionActivityNode[] {
  const nodes: SessionActivityNode[] = [];
  const parentWorkspaceByKey = new Map(
    workspaces.map((workspace) => [
      gatewayWorkspaceKey(workspace),
      nullableGatewayWorkspaceKey(workspace.parent_workspace),
    ]),
  );
  for (const node of navigationNodes) {
    const parentNodeId = node.parent_node_id !== null
      ? `navigation:${node.parent_node_id}` : null;
    if (node.kind === "workspace_ref") {
      const workspaceId = nullableGatewayWorkspaceKey(node.workspace);
      if (!workspaceId) continue;
      const parentWorkspaceId = parentWorkspaceByKey.get(workspaceId) ?? null;
      nodes.push({
        id: `workspace:${workspaceId}`,
        parentId: parentWorkspaceId ? `workspace:${parentWorkspaceId}` : parentNodeId,
        sessionKey: null,
        workspaceId,
      });
      continue;
    }
    nodes.push({
      id: `navigation:${node.node_id}`,
      parentId: parentNodeId,
      sessionKey: null,
      workspaceId: null,
    });
  }
  const visitBranch = (workspaceId: string, parentNodeId: string | null) => {
    for (const item of branches.get(`${workspaceId}:${parentNodeId ?? "root"}`)?.items ?? []) {
      const isSession = item.kind === "session";
      nodes.push({
        id: `catalog:${workspaceId}:${item.node_id}`,
        parentId: item.parent_node_id !== null
          ? `catalog:${workspaceId}:${item.parent_node_id}`
          : `workspace:${workspaceId}`,
        sessionKey: isSession && item.session_id
          ? sessionScopeKey(workspaceId, item.session_id)
          : null,
        workspaceId: null,
      });
      if (!isSession || item.has_children) visitBranch(workspaceId, item.node_id);
    }
  };
  for (const workspace of workspaces) visitBranch(gatewayWorkspaceKey(workspace), null);
  return nodes;
}

export default function SessionResourceExplorer({
  catalogActions, onActionsChange,
  catalogReveal,
  apiPort,
  workspaces,
  activeWorkspaceId,
  currentSessionId,
  currentSessionWorkspaceId,
  currentSessionConnectionId,
  selectedSessionKey,
  searchOpen,
  searchQuery,
  workspaceSwitching,
  removingWorkspaceIds,
  onActivateWorkspace,
  onSetWorkspaceParent,
  onCreateCatalogSession,
  onSessionFolderDeleted,
  catalogRefreshVersions,
  sessionCatalogOutboxRuntime,
  sessionCatalogOutboxSnapshot,

  onSelectSession,
  onCloseSearch,
  onPinSession,
  onStatusChange,
  onOpenDiagnostic,
  onOpenWorkspaceMenu,
  onOpenSessionMenu,
  runningSessionKeys,
  unreadSessionKeys,
  onRequestAddWorkspace,
  onOpenConnectionManager,
  onReconnectWorkspace,
  onManageBackend,
}: SessionResourceExplorerProps): ReactNode {
  const [actionError, setActionError] = useState<{
    title: string;
    error: unknown;
    workspaceId?: string;
  } | null>(null);
  const [folderMenu, setFolderMenu] = useState<SessionFolderContextMenu | null>(null);
  const [workspaceFolderMenu, setWorkspaceFolderMenu] =
    useState<WorkspaceFolderContextMenu | null>(null);
  const [workspaceFolderEditor, setWorkspaceFolderEditor] =
    useState<WorkspaceFolderEditor | null>(null);
  const workspaceFolderEditorInput = useRef<HTMLInputElement | null>(null);
  const [resourceDialog, setResourceDialog] = useState<SessionResourceDialog | null>(null);
  const [recoveringWorkspaceIds, setRecoveringWorkspaceIds] =
    useState<Set<string>>(new Set());
  const explorer = useSessionResourceExplorer({
    apiPort,
    workspaces,
    activeWorkspaceId,
    searchOpen,
    searchQuery,
    currentSessionId,
    currentSessionWorkspaceId,
    currentSessionConnectionId,
    workspaceNavigationSyncKey: buildWorkspaceNavigationSyncKey(workspaces),
    catalogRefreshVersions,
    sessionCatalogOutboxRuntime,
    sessionCatalogOutboxSnapshot,
  });
  const workspacesById = new Map(
    workspaces.map((workspace) => [gatewayWorkspaceKey(workspace), workspace]),
  );
  const catalogTarget = useCatalogReveal(apiPort, catalogReveal, explorer);
  const navigationNodes = explorer.navigation?.nodes ?? [];
  // 待看与运行状态沿导航树向上汇总，折叠节点承载整棵子树的提示；展开后交给更深一层。
  const activity = useMemo(() => buildSessionActivity({
    nodes: buildSessionActivityNodes(navigationNodes, workspaces, explorer.branches),
    expandedIds: explorer.expandedIds,
    unreadSessionKeys,
    runningSessionKeys,
  }), [
    runningSessionKeys,
    explorer.branches,
    explorer.expandedIds,
    navigationNodes,
    unreadSessionKeys,
    workspaces,
  ]);
  const catalogLoading = (!explorer.navigation && !explorer.navigationError)
    || [...explorer.branches.values()].some(branch => branch.loading);
  // 导航已加载但没有任何节点（也没有内联编辑器在创建）时，空树会看起来像坏掉了。
  // 存在 navigationError 时优先展示错误卡：此时旧快照可能恰好是空的，
  // 不能再并列宣称「还没有工作区」，否则用户分不清是空目录还是加载失败。
  const navigationEmpty = explorer.navigation !== null
    && explorer.navigation !== undefined
    && !explorer.navigationError
    && navigationNodes.length === 0
    && workspaceFolderEditor?.mode !== "create";

  const handleError = (
    title: string,
    error: unknown,
    workspaceId?: string,
  ) => {
    setActionError({ title, error, workspaceId });
    onStatusChange(t('navigation.diagnostic.openHint', title));
  };
  const openDiagnostic = (title: string, detail: string, workspaceId?: string) => {
    const workspace = workspaceId ? workspacesById.get(workspaceId) : null;
    onOpenDiagnostic(workspaceId ? `${workspace?.name ?? workspaceId} · ${title}` : title, detail);
  };

  // 内联编辑器与本目录的右键菜单在同一批提交里换位：React 提交末尾的焦点恢复会把
  // autoFocus 抢回提交前的元素，随后编辑器被当成失焦而自我关闭。这里在布局阶段重新
  // 聚焦并全选默认名，用户直接输入即替换「新建文件夹」占位名。
  useLayoutEffect(() => {
    if (!workspaceFolderEditor) return;
    workspaceFolderEditorInput.current?.focus();
    workspaceFolderEditorInput.current?.select();
  }, [
    workspaceFolderEditor?.mode,
    workspaceFolderEditor?.nodeId,
    workspaceFolderEditor?.parentNodeId,
  ]);
  const workspaceFolderEditorOpen = workspaceFolderEditor !== null;
  // 关闭条件只认「在编辑框之外按下指针」「Esc」和提交：挂载瞬间的失焦不属于用户操作。
  useEffect(() => {
    if (!workspaceFolderEditorOpen) return;
    const closeOnOutsidePointerDown = (event: PointerEvent) => {
      const input = workspaceFolderEditorInput.current;
      if (!input || !event.composedPath().includes(input)) setWorkspaceFolderEditor(null);
    };
    document.addEventListener("pointerdown", closeOnOutsidePointerDown, true);
    return () => document.removeEventListener("pointerdown", closeOnOutsidePointerDown, true);
  }, [workspaceFolderEditorOpen]);

  const [menu, setMenu] = useState<CatalogMenu>();
  const [editing, setEditing] = useState<string>();
  const {
    navigationChildren, hoverExpanded, cancelMove, cutSources, paste, dropAnnouncement,
    dragItem,
    dropTargetClass,
    clearDropTarget,
    moveRow,
    moveKey,
    handleDragOver,
    handleDrop,
    openingSession,
    openSessionNode,
  } = useSessionResourceTreeNavigation({
    canStillMove,
    selectedSources: item => selection.snapshot(`catalog:${item.workspaceId}:${item.nodeId}`).map(row => row.item),
    explorer,
    navigationNodes,
    handleError,
    onSetWorkspaceParent,
    onStatusChange,
    onSelectSession,
  });

  const refreshSessionCatalogBranchInBackground = (
    workspaceId: string,
    parentNodeId: string | null,
  ) => {
    void explorer.loadBranch(workspaceId, parentNodeId).catch(() => {
      // loadBranch 已将失败写入对应分支，恢复入口与详情由分支统一展示。
    });
  };

  const refreshResourceTreeInBackground = () => {
    void explorer.refreshResourceTree().catch(() => {
      // 导航与目录请求各自保存失败状态，由对应节点提供重试与诊断入口。
      onStatusChange(t('navigation.catalog.refreshNodesFailed'));
    });
  };
  useEffect(() => {
    onActionsChange?.({
      refresh: refreshResourceTreeInBackground,
      collapseAll: explorer.collapseAll,
    });
    return () => onActionsChange?.();
  }, [onActionsChange, explorer.refreshResourceTree, explorer.collapseAll, onStatusChange]);

  const workspaceRefsByWorkspaceId = new Map(
    navigationNodes
      .filter((node) => node.kind === "workspace_ref" && node.workspace)
      .map((node) => [gatewayWorkspaceKey(node.workspace!), node]),
  );
  const workspaceNavigationParent = (workspace: GatewayWorkspace | undefined) => {
    const parent = nullableGatewayWorkspaceKey(workspace?.parent_workspace);
    return parent && workspaceRefsByWorkspaceId.has(parent) ? parent : null;
  };
  const workspaceChildren = new Map<string, WorkspaceNavigationNode[]>();
  for (const workspace of workspaces) {
    const parentWorkspaceId = workspaceNavigationParent(workspace);
    const reference = workspaceRefsByWorkspaceId.get(gatewayWorkspaceKey(workspace));
    if (!parentWorkspaceId || !reference) {
      continue;
    }
    workspaceChildren.set(parentWorkspaceId, [
      ...(workspaceChildren.get(parentWorkspaceId) ?? []),
      reference,
    ]);
  }
  for (const children of workspaceChildren.values()) {
    children.sort((left, right) => left.position - right.position || left.name.localeCompare(right.name));
  }

  const sessionCreationReady = (workspaceId: string) =>
    !removingWorkspaceIds.has(workspaceId) && workspacesById.get(workspaceId)?.status === "ready";
  const renderNewSessionButton = (onClick: () => void) => (
    <TooltipButton
      type="button"
      className="session-resource-row-action session-resource-create row-end-action"
      aria-label={t('navigation.sessions.new')}
      tooltip={t('navigation.sessions.new')}
      disabled={workspaceSwitching}
      onClick={onClick}
    >
      <span className="codicon codicon-new-session" aria-hidden="true" />
    </TooltipButton>
  );

  const submitWorkspaceFolderEditor = (editor: WorkspaceFolderEditor) => {
    const name = editor.value.trim();
    if (!name) {
      handleError(t('navigation.workspace.saveFolderFailed'), new Error(t('navigation.name.required')));
      return;
    }
    setWorkspaceFolderEditor(null);
    const operation = editor.mode === "create"
      ? explorer.createWorkspaceFolder(name, editor.parentNodeId)
      : explorer.renameWorkspaceFolder(editor.nodeId as string, name);
    void operation
      .then(() => onStatusChange(editor.mode === "create" ? t('navigation.workspace.folderCreated', name) : t('navigation.workspace.folderRenamed', name)))
      .catch((error) => {
        setWorkspaceFolderEditor(editor);
        handleError(t('navigation.workspace.saveFolderFailed'), error);
      });
  };

  const renderWorkspaceFolderNameInput = (editor: WorkspaceFolderEditor): ReactNode => (
    <input
      autoFocus
      ref={workspaceFolderEditorInput}
      className="session-resource-inline-editor"
      aria-label={editor.mode === "create" ? t('navigation.workspace.newFolderName') : t('navigation.workspace.renameFolderName')}
      value={workspaceFolderEditor?.value ?? editor.value}
      onChange={(event) => setWorkspaceFolderEditor({ ...editor, value: event.target.value })}
      onKeyDown={(event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          submitWorkspaceFolderEditor({ ...editor, value: event.currentTarget.value });
        } else if (event.key === "Escape") {
          event.preventDefault();
          setWorkspaceFolderEditor(null);
        }
      }}
    />
  );

  const renderWorkspaceFolderEditor = (
    editor: WorkspaceFolderEditor,
    depth: number,
  ): ReactNode => (
    <li className="session-resource-inline-editor-row">
      <div className="session-resource-row workspace-folder" style={{ paddingLeft: `${depth * 12 + 4}px` }}>
        <span className="session-resource-node-icon codicon codicon-folder-library" aria-hidden="true" />
        {renderWorkspaceFolderNameInput(editor)}
      </div>
    </li>
  );

  const catalogBranch = (workspaceId: string, parentNodeId: string | null) =>
    explorer.branches.get(`${workspaceId}:${parentNodeId ?? "root"}`);

  // 剪切只保存当前树中的移动意图。来源即使已经折叠，也按最新目录复核位置。
  function canStillMove(source: SessionResourceDragItem): boolean {
    if (source.kind === "workspace_folder") {
      return !!navigationChildren.get(source.parentNodeId)?.some(node =>
        node.kind === "workspace_folder" && node.node_id === source.nodeId);
    }
    const workspace = workspacesById.get(source.workspaceId);
    if (!workspace || removingWorkspaceIds.has(source.workspaceId)) return false;
    if (source.kind !== "workspace" && workspace.status !== "ready") return false;
    if (source.kind === "workspace") {
      const node = workspaceRefsByWorkspaceId.get(source.workspaceId);
      return !workspaceSwitching && node?.node_id === source.nodeId && node.parent_node_id === source.parentNodeId
        && nullableGatewayWorkspaceKey(workspace.parent_workspace) === source.parentWorkspaceId;
    }
    return !!catalogBranch(source.workspaceId, source.parentNodeId)?.items.some(node =>
      node.node_id === source.nodeId && node.state !== "deleting" && node.parent_node_id === source.parentNodeId
      && (source.revision === undefined || source.revision === node.node_revision));
  }

  const rows: { key: string; scope: string; segment: number; item: CatalogDragItem;
    parent?: string; expanded?: boolean; node: CatalogProjectedNode }[] = [];
  let segment = 0;
  const visit = (scope: string, parentId: string | null) => {
    const branch = catalogBranch(scope, parentId);
    if (!branch) { segment++; return; }
    for (const node of branch.items) {
      if (node.state === "deleting" || !node.node_revision || node.client_ref) continue;
      const key = `catalog:${scope}:${node.node_id}`;
      const expanded = node.has_children || node.kind === "folder"
        ? explorer.expandedIds.has(key) || hoverExpanded.has(key) : undefined;
      const location = { nodeId: node.node_id, parentNodeId: parentId, workspaceId: scope, revision: node.node_revision };
      const item: CatalogDragItem = node.kind === "folder" ? { ...location, kind: "session_folder" }
        : { ...location, kind: "session", sessionId: node.session_id! };
      rows.push({ key, scope, segment, expanded, item, node, parent: parentId ? `catalog:${scope}:${parentId}` : undefined });
      if (expanded) visit(scope, node.node_id);
    }
    if (branch.cursor || branch.error) segment++;
  };
  const visitWorkspace = (id: string) => {
    if (!explorer.expandedIds.has(`workspace:${id}`) || removingWorkspaceIds.has(id)) return;
    for (const child of workspaceChildren.get(id) ?? []) visitWorkspace(gatewayWorkspaceKey(child.workspace!));
    visit(id, null);
  };
  const visitNavigation = (parent: string | null) => {
    for (const node of navigationChildren.get(parent) ?? []) {
      if (node.kind === "workspace_ref" && node.workspace) {
        const id = gatewayWorkspaceKey(node.workspace);
        if (!workspaceNavigationParent(workspacesById.get(id))) visitWorkspace(id);
      } else if (explorer.expandedIds.has(`navigation:${node.node_id}`)) visitNavigation(node.node_id);
    }
  };
  if (!(searchOpen && searchQuery.trim())) visitNavigation(null);
  const selection = useResourceTreeSelection(rows, onStatusChange, {
    partial: segment > 0, cancel: cancelMove,
    expand: row => explorer.toggleExpanded(row.key, row.scope, row.item.nodeId),
    open: row => row.item.kind === "session"
      ? openSessionNode(row.scope, row.item.sessionId, sessionScopeKey(row.scope, row.item.sessionId))
      : explorer.toggleExpanded(row.key, row.scope, row.item.nodeId),
    rename: row => setEditing(row.key),
  });
  const treeRef = useRef<HTMLUListElement>(null);
  useTreeUndo(treeRef, key => {
    const row = rows.find(item => item.key === key);
    if (row && explorer.canUndoPlacement(row.scope)) void explorer.placeCatalogNodes(row.scope, [], null, "undo")
      .catch(error => handleError(t("tree.undo"), error, row.scope));
  });

  const live = useRef({ canStillMove, explorer });
  useLayoutEffect(() => { live.current = { canStillMove, explorer }; });
  const sortLayer = (workspace: string, parent: string | null, source?: CatalogDragItem) => {
    const route = workspaceRequestKey(explorer.workspaceRequestTarget(workspace));
    return () => {
      const current = live.current;
      void (async () => {
        if ((source && !current.canStillMove(source))
          || workspaceRequestKey(current.explorer.workspaceRequestTarget(workspace)) !== route) throw new Error(t("tree.changed"));
        await current.explorer.placeCatalogNodes(workspace, [], parent, "automatic");
      })().catch(error => handleError(t(parent ? "tree.sortChildren" : "tree.sortRoot"), error, workspace));
    };
  };
  const captureMenu = (key: string, x: number, y: number) => {
    if (!catalogActions) return;
    const chosen = selection.snapshot(key);
    if (!chosen[0]) return;
    const ancestors = new Map(rows.map(row => [row.key, row.parent]));
    const keys = new Set(chosen.map(row => row.key));
    const sources = chosen.map(row => ({ item: row.item, name: row.node.name }));
    const roots = sources.filter((_, index) => {
      for (let parent = chosen[index].parent; parent; parent = ancestors.get(parent)) if (keys.has(parent)) return false;
      return true;
    });
    return { x, y, rows: sources, roots, route: workspaceRequestKey(explorer.workspaceRequestTarget(chosen[0].scope)),
      selected: selection.selected.has(key), toggle: () => selection.select(key, "toggle") };
  };
  const isCatalogBranchLoading = (workspaceId: string, parentNodeId: string | null) => {
    const branch = catalogBranch(workspaceId, parentNodeId);
    return !branch || (branch.loading && branch.catalog_revision === undefined && !branch.local_pending);
  };

  const activityDescription = (
    badge: SessionActivityBadge | undefined,
    aggregate: boolean,
  ): string | undefined => {
    if (!badge) return undefined;
    const parts = [
      badge.running ? t(aggregate ? 'navigation.activity.runningInside' : 'navigation.activity.running') : null,
      badge.unread ? t(aggregate ? 'navigation.activity.unreadInside' : 'navigation.activity.unread') : null,
    ].filter((part): part is string => part !== null);
    return parts.length > 0 ? parts.join(' · ') : undefined;
  };

  const activityTooltip = (id: string, title: string): string => {
    const counts = activity.countsByNode.get(id);
    return counts ? [
      title,
      t('navigation.activity.unreadCount', formatNumber(counts.unread)),
      t('navigation.activity.runningCount', formatNumber(counts.running)),
    ].join('\n') : title;
  };

  const renderCatalogFreshness = (workspaceId: string, parentNodeId: string | null) => {
    const branch = catalogBranch(workspaceId, parentNodeId);
    if (!branch || branch.error || branch.sync?.source !== "gateway_mirror" || !branch.sync.stale) return null;
    const status = t('navigation.catalog.possiblyOutdated');
    const reload = t('navigation.catalog.reload');
    return (
      <TooltipButton
        type="button"
        className="row-end-action session-resource-freshness"
        aria-label={reload}
        aria-description={status}
        aria-busy={branch.loading || undefined}
        tooltip={`${status}\n${reload}`}
        onClick={() => refreshSessionCatalogBranchInBackground(workspaceId, parentNodeId)}
      >
        <span className={`codicon ${branch.loading ? "codicon-loading codicon-modifier-spin" : "codicon-history"}`} aria-hidden="true" />
      </TooltipButton>
    );
  };

  const renderCatalogStatus = (workspaceId: string, parentNodeId: string | null, expanded = true) => {
    const branch = catalogBranch(workspaceId, parentNodeId);
    const workspaceActionError = parentNodeId === null && actionError?.workspaceId === workspaceId
      ? actionError : null;

    const workspace = workspacesById.get(workspaceId);
    const disconnected = workspace?.status === "offline" && workspace.runtime_action === "reconnect_remote_gateway";
    const backendOffline = workspace?.status === "offline" && workspace.managed && !disconnected;
    const reconnect = disconnected && workspace.remote_gateways.length === 1;
    const recoveryLabel = backendOffline ? 'navigation.workspace.manageBackend'
      : disconnected ? reconnect ? 'navigation.workspace.reconnectGateway' : 'navigation.workspace.connections'
      : 'navigation.catalog.reload';
    const recoverWorkspace = async () => {
      if (disconnected && !reconnect) {
        onOpenConnectionManager();
        return;
      }
      setRecoveringWorkspaceIds((previous) => new Set(previous).add(workspaceId));
      let recoveryTitle: string | undefined = t('navigation.workspace.recoverFailed');
      try {
        if (backendOffline) {
          recoveryTitle = t('navigation.workspace.manageBackend');
          await onManageBackend(workspaceId);
          return;
        }
        if (reconnect) {
          await onReconnectWorkspace(workspaceId);
        }
        recoveryTitle = undefined;
        await explorer.loadBranch(workspaceId, parentNodeId);
        setActionError((previous) => previous === workspaceActionError ? null : previous);
      } catch (recoveryError) {
        // 目录读取失败已经由分支记录，额外的操作提示只处理连接或后端管理失败。
        if (recoveryTitle) handleError(recoveryTitle, recoveryError, workspaceId);
      } finally {
        setRecoveringWorkspaceIds((previous) => {
          const next = new Set(previous);
          next.delete(workspaceId);
          return next;
        });
      }
    };
    const recovering = recoveringWorkspaceIds.has(workspaceId);
    const branchError = !expanded ? undefined : !branch?.loading
      && workspace?.status === "offline"
      && workspace.connection_error
      ? workspace.connection_error
      : branch?.error;
    const branchFailure = branchError
      ? workspaceFailurePresentation(workspace)
      : null;
    const failureTitle = workspaceActionError?.title ?? branchFailure?.title;
    const warning = expanded && branch?.consistency_warning;
    if (!failureTitle && !warning) return expanded ? renderCatalogFreshness(workspaceId, parentNodeId) : null;
    const title = failureTitle ?? t('navigation.catalog.physicalTreeInvalid');
    const detail = [
      workspaceActionError && workspaceActionError.title + ": " + errorDiagnostic(workspaceActionError.error),
      branchFailure && branchFailure.message + "\n" + errorDiagnostic(branchError),
      warning && t("navigation.catalog.physicalTreeExplanation") + "\n" + warning,
    ].filter(Boolean).join("\n\n");
    const label = t(failureTitle ? recoveryLabel : 'navigation.catalog.revalidate');
    const busy = recovering || !!branch?.loading;
    const progress = t(backendOffline ? 'navigation.workspace.manageBackend'
      : reconnect ? 'navigation.workspace.reconnecting' : 'navigation.catalog.reloading');
    return <span className="session-resource-issue">
      <span className="feedback-announcement" role={failureTitle ? "alert" : "status"}>{title}</span>
      <TooltipButton type="button" className="resource-icon-button" aria-label={t("navigation.diagnostic.details")}
        aria-description={title} tooltip={title + "\n" + t("navigation.diagnostic.details")}
        onClick={() => openDiagnostic(title, detail, workspaceId)}>
        <span className={failureTitle ? "codicon codicon-error" : "codicon codicon-warning"} aria-hidden="true" />
      </TooltipButton>
      <TooltipButton type="button" className="resource-icon-button" aria-label={label} aria-busy={busy}
        disabled={busy} tooltip={busy ? progress : label}
        onClick={failureTitle ? recoverWorkspace : refreshResourceTreeInBackground}>
        <span className={busy ? "codicon codicon-loading codicon-modifier-spin" :
          backendOffline ? "codicon codicon-server" : disconnected ? "codicon codicon-plug" : "codicon codicon-refresh"} aria-hidden="true" />
      </TooltipButton>
      {reconnect && <TooltipButton type="button" className="resource-icon-button"
        aria-label={t('navigation.workspace.connections')} tooltip={t('navigation.workspace.connections')} onClick={onOpenConnectionManager}>
        <span className="codicon codicon-remote" aria-hidden="true" />
      </TooltipButton>}
      {workspaceActionError && <TooltipButton type="button" className="resource-icon-button"
        aria-label={t('navigation.close')} tooltip={t('navigation.close')} onClick={() => setActionError(null)}>
        <span className="codicon codicon-close" aria-hidden="true" />
      </TooltipButton>}
    </span>;
  };

  const renderCatalogBranch = (
    workspaceId: string,
    parentNode: CatalogProjectedNode | null,
    depth: number,
  ): ReactNode => {
    const parentNodeId = parentNode?.node_id ?? null;
    const branch = catalogBranch(workspaceId, parentNodeId);
    if (!branch) return null;
    return (
      <ul className="session-resource-list" role="group" aria-busy={branch.loading || undefined}>
        {branch.items.map(node => renderCatalogNode(workspaceId, node, depth))}
        {branch.cursor ? (
          <li>
            <button
              type="button"
              className="session-resource-load-more"
              onClick={() => void explorer.loadBranch(workspaceId, parentNodeId, true).catch(() => {
                // 追加页加载失败同样由当前分支展示。
              })}
            >
              {t('navigation.catalog.loadMore', formatNumber(branch.items.length), branch.total === null ? '' : formatNumber(branch.total))}
            </button>
          </li>
        ) : null}
      </ul>
    );
  };

  const renderCatalogNode = (
    workspaceId: string,
    node: CatalogProjectedNode,
    depth: number,
  ): ReactNode => {
    const expansionId = `catalog:${workspaceId}:${node.node_id}`;
    const expanded = explorer.expandedIds.has(expansionId) || hoverExpanded.has(expansionId);
    const isFolder = node.kind === "folder";
    const available = node.state !== "deleting";
    const canExpand = available && (isFolder || node.has_children);
    const loading = canExpand && expanded && isCatalogBranchLoading(workspaceId, node.node_id);
    const icon = isFolder
      ? expanded ? "codicon-folder-opened" : "codicon-folder"
      : node.has_children ? "codicon-comment-discussion" : "codicon-comment";
    const expandLabel = t(isFolder
      ? expanded ? 'navigation.catalog.collapseFolder' : 'navigation.catalog.expandFolder'
      : expanded ? 'navigation.catalog.collapseSession' : 'navigation.catalog.expandSession', node.name);
    const isCurrent = node.session_id === currentSessionId && workspaceId === currentSessionWorkspaceId;
    const sessionCacheKey = node.session_id
      ? sessionScopeKey(workspaceId, node.session_id)
      : null;
    const isReading = sessionCacheKey !== null && sessionCacheKey === selectedSessionKey;
    const opening = sessionCacheKey !== null
      && sessionCacheKey === openingSession?.sessionKey;
    const unread = sessionCacheKey !== null && unreadSessionKeys.has(sessionCacheKey);
    const badge = activity.badges.get(expansionId);
    const changeStatus = node.pending_state !== null || node.state === "deleting"
      ? t('navigation.catalog.changeStatus', node.pending_state === "accepted" ? t('navigation.catalog.acceptedPending') : node.pending_state ?? node.state)
      : undefined;
    const openNode = () => {
      if (!node.session_id || !sessionCacheKey) {
        throw new Error(t('navigation.catalog.sessionIdMissing', node.node_id));
      }
      openSessionNode(workspaceId, node.session_id, sessionCacheKey);
    };
    const pinNode = node.session_id && onPinSession
      ? () => onPinSession(workspaceId, node.session_id!)
      : undefined;
    const location = { nodeId: node.node_id, workspaceId, parentNodeId: node.parent_node_id ?? null };
    const target = isFolder
      ? { ...location, kind: "session_folder" as const }
      : { ...location, kind: "session" as const, sessionId: node.session_id as string };
    const targetKey = sessionResourceDropTargetKey(target);
    return (
      <li key={node.node_id} role="treeitem" aria-selected={selection.selected.has(expansionId)} aria-expanded={canExpand ? expanded : undefined}>
        <div
          className={`session-resource-row row-with-actions${isReading ? " current-session" : ""}${dropTargetClass(targetKey)}${dragItem?.nodeId === node.node_id ? " dragging" : ""}`}
          aria-current={isCurrent ? "true" : undefined}
          aria-grabbed={dragItem?.nodeId === node.node_id}
          {...moveRow(target, available && !node.pending_state && editing !== expansionId && (isFolder ? !!node.folder_id : !!node.session_id))}
          {...selection.bind(expansionId)}
          style={{ paddingLeft: `${depth * 12 + 4}px` }}
          data-testid={`catalog-node-${workspaceId}-${node.node_id}`}
          onContextMenu={(event) => {
            event.preventDefault();
            setWorkspaceFolderMenu(null);
            if (node.state === "deleting") return;
            const captured = captureMenu(expansionId, event.clientX, event.clientY);
            const organize = captured ? () => setMenu(captured) : undefined;
            if (captured && captured.rows.length > 1) { setMenu(captured); return; }
            const sort = captured && node.has_children ? sortLayer(workspaceId, node.node_id, captured.rows[0].item) : undefined;
            if (isFolder && (node.folder_id || node.client_ref)) {
              setFolderMenu({
                organize, sort, workspaceId,
                nodeId: node.node_id,
                folderId: node.folder_id,
                parentNodeId: node.parent_node_id ?? null,
                name: node.name,
                x: event.clientX,
                y: event.clientY,
              });
              return;
            }
            if (isFolder) {
              // 文件夹节点缺 folder_id 属于权威索引契约被破坏。旧实现直接
              // return，右键完全无反应，用户无法判断是节点损坏还是点空了。
              handleError(
                t('navigation.sessions.openMenuFailed'),
                new Error(t('navigation.catalog.folderIdMissing', node.node_id)),
              );
              return;
            }
            if (!node.session_id) {
              handleError(
                t('navigation.sessions.openMenuFailed'),
                new Error(t('navigation.catalog.sessionIdMissing', node.node_id)),
              );
              return;
            }
            setFolderMenu(null);
            const session = node.session;
            if (!session) {
              handleError(
                t('navigation.sessions.openMenuFailed'),
                new Error(t('navigation.catalog.sessionMetadataMissing', node.node_id)),
              );
              return;
            }
            if (session.session_id !== node.session_id) {
              handleError(
                t('navigation.sessions.openMenuFailed'),
                new Error(
                  t('navigation.catalog.sessionMetadataMismatch', node.node_id, session.session_id),
                ),
              );
              return;
            }
            onOpenSessionMenu(session, workspaceId, event.clientX, event.clientY, organize, sort);
          }}
        >
          {editing === expansionId ? <TreeNameInput name={node.name}
            close={() => setEditing(undefined)} submit={value => explorer.renameCatalogNode(
              workspaceId, node.node_id, value, node.parent_node_id, true,
            )} /> : <TooltipButton
            type="button"
            className={`session-resource-main-action${canExpand ? " session-resource-expand-toggle" : ""}`}
            ref={workspaceId === catalogTarget.workspaceId && node.node_id === catalogTarget.nodeId ? catalogTarget.reveal : undefined}
            aria-expanded={canExpand ? expanded : undefined}
            aria-busy={loading || (!canExpand && opening) || undefined}
            aria-label={canExpand ? expandLabel : node.name}
            aria-description={activityDescription(badge, isFolder)}
            tooltipMode="list"
            tooltip={activityTooltip(expansionId, [isFolder ? node.name : sessionCatalogHoverTitle(node), changeStatus].filter(Boolean).join("\n"))}
            disabled={!available}
            onClick={canExpand ? () => explorer.toggleExpanded(expansionId, workspaceId, node.node_id) : openNode}
            onDoubleClick={canExpand ? undefined : pinNode}
          >
            <SessionStatusIcon iconClass={isFolder && loading ? "codicon-loading codicon-modifier-spin" : icon} {...badge} />
            <span className="session-resource-label">{node.name}</span>
            {changeStatus ? (
              <span
                className="session-resource-pending-state"
                data-pending-state={node.pending_state}
                data-catalog-state={node.state ?? undefined}
                aria-label={changeStatus}
              >
                {node.pending_state === "committed" ? t('navigation.catalog.committed') : node.state === "deleting" ? t('navigation.catalog.deleting') : node.pending_state === "accepted" ? t('navigation.catalog.waitingToCommit') : t('navigation.catalog.syncing')}
              </span>
            ) : null}
            {!isFolder && loading ? (
              <span className="codicon codicon-loading codicon-modifier-spin session-resource-branch-loading" aria-hidden="true" />
            ) : null}
          </TooltipButton>}
          {canExpand && expanded ? renderCatalogStatus(workspaceId, node.node_id) : null}
          {isFolder && canExpand && node.folder_id && sessionCreationReady(workspaceId)
            ? renderNewSessionButton(() => onCreateCatalogSession(workspaceId, node.name, node.node_id)) : null}
          {!isFolder && available ? (
            <button
              type="button"
              className="session-resource-row-action row-end-action"
              data-session-id={node.session_id ?? undefined}
              aria-label={t('navigation.sessions.view', node.name)}
              aria-description={unread ? t('navigation.activity.unread') : undefined}
              data-bkyd-tooltip-text={unread ? `${t('navigation.sessions.view', node.name)} · ${t('navigation.activity.unread')}` : t('navigation.sessions.view', node.name)}
              aria-busy={opening || undefined}
              onClick={openNode}
              onDoubleClick={pinNode}
            >
              {opening ? (
                <span
                  className="codicon codicon-loading codicon-modifier-spin session-resource-opening-icon"
                  role="img"
                  aria-label={t('navigation.sessions.opening')}
                />
              ) : <span className="codicon codicon-eye" aria-hidden="true" />}
            </button>
          ) : null}
        </div>
        {canExpand && expanded ? renderCatalogBranch(workspaceId, node, depth + 1) : null}
      </li>
    );
  };

  const renderWorkspace = (node: WorkspaceNavigationNode, parents: readonly string[]): ReactNode => {
    const depth = parents.length;
    const workspaceId = nullableGatewayWorkspaceKey(node.workspace);
    if (!workspaceId) {
      return null;
    }
    const workspace = workspacesById.get(workspaceId);
    const expanded = explorer.expandedIds.has(`workspace:${workspaceId}`);
    const active = workspaceId === activeWorkspaceId;
    // 删除中的工作区仍在 Gateway 列表里（删除请求在途），但这一行必须立刻失去交互能力：
    // 否则用户可以继续展开、拖拽、右键一个正在消失的工作区。
    const removing = removingWorkspaceIds.has(workspaceId);
    const loading = !removing && expanded && isCatalogBranchLoading(workspaceId, null);
    const ready = sessionCreationReady(workspaceId);
    const status = removing ? { label: t('navigation.workspace.deletingLabel'), title: t('navigation.workspace.deleting') }
      : workspaceStatusPresentation(workspace);
    const host = workspace?.connection_kind === "remote_gateway" ? remoteGatewayName(workspace) : undefined;
    const metaLabel = removing || !workspace ? status?.label : host;
    const location = [...parents, node.name];
    const hoverTitle = [[...parents, workspace ? workspaceHoverTitle(workspace) : node.name].join(" › "), host, status?.title]
      .filter(Boolean).join('\n');
    const unavailable = !workspace;
    const target = {
      kind: "workspace" as const,
      nodeId: node.node_id,
      workspaceId,
      parentNodeId: node.parent_node_id ?? null,
      parentWorkspaceId: nullableGatewayWorkspaceKey(workspace?.parent_workspace),
    };
    const targetKey = sessionResourceDropTargetKey(target);
    const childWorkspaces = workspaceChildren.get(workspaceId) ?? [];
    const activityId = `workspace:${workspaceId}`;
    const badge = activity.badges.get(activityId);
    const activityLabel = activityDescription(badge, true);
    const statusLabel = status ? t('navigation.workspace.status', status.label) : host;
    return (
      <li key={node.node_id} role="treeitem" aria-expanded={expanded}>
        <div
          className={`session-resource-row row-with-actions workspace${ready ? " ready" : ""}${active ? " active-workspace" : ""}${removing ? " removing" : ""}${dropTargetClass(targetKey)}${dragItem?.nodeId === node.node_id ? " dragging" : ""}`}
          aria-current={active ? "location" : undefined}
          aria-grabbed={dragItem?.nodeId === node.node_id}
          {...moveRow(target, !workspaceSwitching && !unavailable && !removing)}
          style={{ paddingLeft: `${depth * 12 + 4}px` }}
          data-testid={`workspace-node-${workspaceId}`}
          onContextMenu={(event) => {
            event.preventDefault();
            if (removing) {
              return;
            }
            setWorkspaceFolderMenu(null);
            if (workspace) {
              onOpenWorkspaceMenu(workspace, event.clientX, event.clientY, sortLayer(workspaceId, null));
            }
          }}
        >
          <TooltipButton
            type="button"
            className="session-resource-main-action session-resource-expand-toggle"
            aria-expanded={expanded}
            aria-busy={loading || undefined}
            aria-label={t(expanded ? 'navigation.workspace.collapse' : 'navigation.workspace.expand', node.name)}
            aria-description={[statusLabel, activityLabel].filter(Boolean).join(' · ') || undefined}
            tooltipMode="list"
            tooltip={activityTooltip(activityId, hoverTitle)}
            disabled={removing}
            onClick={() => explorer.toggleExpanded(`workspace:${workspaceId}`, workspaceId, null)}
          >
            <SessionStatusIcon iconClass={loading ? "codicon-loading codicon-modifier-spin"
              : expanded ? "codicon-root-folder-opened" : "codicon-root-folder"} {...badge} />
            <span className="session-resource-label workspace-label">{node.name}</span>
            {metaLabel ? (
              <span className="session-resource-workspace-meta" aria-hidden="true">{metaLabel}</span>
            ) : null}
          </TooltipButton>
          {!removing ? renderCatalogStatus(workspaceId, null, expanded) : null}
          {ready ? renderNewSessionButton(() => onCreateCatalogSession(workspaceId, node.name)) : null}
        </div>
        {expanded && childWorkspaces.length > 0 ? (
          <ul className="session-resource-list" role="group">
            {childWorkspaces.map((child) => renderWorkspace(child, location))}
          </ul>
        ) : null}
        {expanded ? renderCatalogBranch(workspaceId, null, depth + 1) : null}
      </li>
    );
  };

  const renderNavigationNode = (node: WorkspaceNavigationNode, parents: readonly string[]): ReactNode => {
    if (node.kind === "workspace_ref") {
      const workspace = node.workspace
        ? workspacesById.get(gatewayWorkspaceKey(node.workspace))
        : undefined;
      if (workspaceNavigationParent(workspace)) {
        return null;
      }
      return renderWorkspace(node, parents);
    }
    const depth = parents.length;
    const location = [...parents, node.name];
    const expansionId = `navigation:${node.node_id}`;
    const expanded = explorer.expandedIds.has(expansionId);
    const children = navigationChildren.get(node.node_id) ?? [];
    const target: SessionResourceDropTarget = {
      kind: "workspace_folder",
      nodeId: node.node_id,
      parentNodeId: node.parent_node_id ?? null,
    };
    const targetKey = sessionResourceDropTargetKey(target);
    const activeEditor =
      workspaceFolderEditor?.mode === "rename" && workspaceFolderEditor.nodeId === node.node_id
        ? workspaceFolderEditor
        : null;
    const badge = activity.badges.get(expansionId);
    const tooltip = activityTooltip(expansionId, location.join(" › "));
    return (
      <li key={node.node_id} role="treeitem" aria-expanded={expanded}>
        <div
          className={`session-resource-row row-with-actions workspace-folder${dropTargetClass(targetKey)}${dragItem?.nodeId === node.node_id ? " dragging" : ""}`}
          aria-grabbed={dragItem?.nodeId === node.node_id}
          {...moveRow(target, !activeEditor)}
          data-testid={`workspace-folder-node-${node.node_id}`}
          style={{ paddingLeft: `${depth * 12 + 4}px` }}
          onContextMenu={(event) => {
            event.preventDefault();
            event.stopPropagation();
            setFolderMenu(null);
            setWorkspaceFolderMenu({
              nodeId: node.node_id,
              parentNodeId: node.parent_node_id ?? null,
              name: node.name,
              x: event.clientX,
              y: event.clientY,
            });
          }}
        >
          <TooltipButton
            type="button"
            className="session-resource-expand-toggle"
            aria-expanded={expanded}
            aria-label={t(expanded ? 'navigation.workspace.collapseFolder' : 'navigation.workspace.expandFolder', node.name)}
            aria-description={activityDescription(badge, true)}
            tooltipMode="list"
            tooltip={tooltip}
            onClick={() => explorer.toggleExpanded(expansionId)}
          >
            <SessionStatusIcon iconClass={expanded ? "codicon-folder-opened" : "codicon-folder-library"} {...badge} />
          </TooltipButton>
          {activeEditor ? (
            renderWorkspaceFolderNameInput(activeEditor)
          ) : (
            <TooltipButton type="button" className="session-resource-label" tooltipMode="list" tooltip={tooltip}
              onClick={() => explorer.toggleExpanded(expansionId)}>{node.name}</TooltipButton>
          )}
          {!activeEditor ? <TooltipButton
            type="button"
            className="session-resource-row-action session-resource-create row-end-action"
            aria-label={t('navigation.workspace.add')}
            tooltip={t('navigation.workspace.add')}
            onClick={() => {
              if (!expanded) explorer.toggleExpanded(expansionId);
              onRequestAddWorkspace(node.node_id);
            }}
          >
            <span className="codicon codicon-new-folder" aria-hidden="true" />
          </TooltipButton> : null}
        </div>
        {expanded ? (
          <ul className="session-resource-list" role="group">
            {workspaceFolderEditor?.mode === "create" && workspaceFolderEditor.parentNodeId === node.node_id
              ? renderWorkspaceFolderEditor(workspaceFolderEditor, depth + 1)
              : null}
            {children.map((child) => renderNavigationNode(child, location))}
          </ul>
        ) : null}
      </li>
    );
  };

  const search = searchOpen && searchQuery.trim();
  const problems = [
    ...(actionError && !actionError.workspaceId ? [{ title: actionError.title, detail: errorDiagnostic(actionError.error) }] : []),
    ...(search && explorer.searchError ? [{ title: t('navigation.search.failed'), detail: explorer.searchError }] : []),
    ...(!search && explorer.navigationError ? [{ title: t('navigation.workspace.listFailed'), detail: errorDiagnostic(explorer.navigationError) }] : []),
    ...(!search && explorer.revealError ? [{ title: t('navigation.sessions.revealCurrentFailed'), detail: t('navigation.sessions.revealCurrentExplanation') + '\n' + explorer.revealError, workspace: activeWorkspaceId ?? undefined }] : []),
  ];
  const feedback = problems.length > 0 && <div className="navigation-problems">
    <PanelFeedback message={problems.map(item => item.title + "\n" + item.detail).join("\n\n")}
      summary={problems.map(item => item.title).join(" · ")} count={problems.length > 1 ? problems.length : undefined}
      retry={!search && explorer.navigationError ? () => void explorer.refreshNavigation().catch(() => undefined) : undefined}
      actions={<>{problems.map((item, index) => <button key={index} type="button"
        onClick={() => openDiagnostic(item.title, item.detail, "workspace" in item ? item.workspace : undefined)}>
        {problems.length > 1 ? item.title + " · " : ""}{t('navigation.diagnostic.details')}</button>)}
        {actionError && !actionError.workspaceId && <button type="button" onClick={() => setActionError(null)}>{t('child.dismiss')}</button>}</>} />
  </div>;

  if (search) {
    const names = new Map<string, string>();
    const ambiguous = new Set<string>();
    for (const item of explorer.searchResults.items) {
      if (item.node_kind === "workspace_folder") continue;
      const key = gatewayWorkspaceKey(item.owner);
      if (names.has(item.workspace_name) && names.get(item.workspace_name) !== key) ambiguous.add(item.workspace_name);
      names.set(item.workspace_name, key);
    }
    return <>
      {feedback}
      <section className="session-resource-search-results panel-scroll-body" aria-label={t('navigation.search.results')} aria-busy={explorer.searching}>
        {!explorer.searching && !explorer.searchError && explorer.searchResults.items.length === 0
          && !explorer.searchResults.workspaces.some((workspace) => workspace.status === "unavailable" || workspace.limited)
          ? <div className="session-resource-state">{t('navigation.search.empty')}</div> : null}
        {explorer.searchResults.items.map(item => {
          const workspaceKey = item.node_kind === "workspace_folder" ? null : gatewayWorkspaceKey(item.owner);
          const workspace = workspaceKey ? workspacesById.get(workspaceKey) : undefined;
          const gateway = item.node_kind === "workspace_folder" ? undefined
            : workspace?.connection_kind === "remote_gateway" ? remoteGatewayName(workspace) : item.owner.gateway_id;
          const root = item.node_kind === "workspace_folder" || item.node_kind === "workspace"
            ? t("navigation.search.workspaceFolders") : item.workspace_name;
          const parents = item.breadcrumb_node_ids.at(-1) === item.node_id
            ? item.breadcrumb_names.slice(0, -1) : item.breadcrumb_names;
          const location = [root, ...parents].join(" › ");
          const source = item.node_kind !== "workspace_folder" && ambiguous.has(item.workspace_name) ? gateway : undefined;
          const sessionKey = item.node_kind === "session" && item.session_id && workspaceKey
            ? sessionScopeKey(workspaceKey, item.session_id) : undefined;
          return <TooltipButton
            tooltipMode="list"
            tooltip={[`${location} › ${item.name}`, gateway && t("navigation.search.sourceGateway", gateway)].filter(Boolean).join("\n")}
            type="button"
            className="session-resource-search-result"
            key={workspaceKey ? `${workspaceKey}:${item.node_id}` : item.node_id}
            onClick={() => {
              if (item.node_kind === "workspace_folder") {
                explorer.revealWorkspaceFolder(item.breadcrumb_node_ids);
                onStatusChange(t('navigation.search.workspaceFolderRevealed', item.breadcrumb_names.join(' › ')));
                return;
              }
              const nodeKind = item.node_kind;
              void resolveCatalogSearchTarget(apiPort, item.owner).then(async (route) => {
                if (nodeKind === "workspace") {
                  await onActivateWorkspace(route);
                } else {
                  const breadcrumb = nodeKind === "session" && item.session_id
                    ? await getSessionCatalogBreadcrumb(apiPort,
                      item.owner, item.session_id, { requireCurrent: true })
                    : undefined;
                  await explorer.revealSearchResult(route,
                    breadcrumb?.items.map((node) => node.node_id) ?? item.breadcrumb_node_ids, nodeKind,
                    { minimumCatalogRevision: breadcrumb?.catalog_revision, knownRevision: breadcrumb?.revision });
                  if (nodeKind === "session") onCloseSearch();
                  if (item.session_id) await onSelectSession(route, item.session_id);
                }
              }).catch((error) => handleError(t('navigation.search.revealFailed'), error));
            }}
          >
            <strong className="resource-label">{item.name}</strong>
            <span className="resource-label">{[source, location].filter(Boolean).join(" · ")}</span>
            {sessionKey && <SessionActivityIndicator running={runningSessionKeys.has(sessionKey)}
              unread={unreadSessionKeys.has(sessionKey)} />}
          </TooltipButton>;
        })}
        {explorer.searchResults.limited ? <div className="session-resource-state">{t('navigation.search.limitReached')}</div> : null}
        {explorer.searchResults.workspaces.some((workspace) => workspace.status === "stale" || workspace.status === "unavailable"
          || workspace.limited || (workspace.branch?.diagnostics?.length ?? 0) > 0) ? (
          <details className="session-resource-offline-summary">
            <summary>{t('navigation.search.diagnosticSummary')}</summary>
            {explorer.searchResults.workspaces.filter((workspace) => workspace.status === "stale" || workspace.status === "unavailable"
              || workspace.limited || (workspace.branch?.diagnostics?.length ?? 0) > 0)
              .map((workspace) => <div key={workspace.workspaceKey}>
                {t('navigation.search.workspaceStatus', workspace.workspace_name, t(workspace.status === "stale" ? 'navigation.search.cached'
                  : workspace.status === "unavailable" ? 'navigation.search.unsearchable' : 'navigation.search.available'), workspace.error ?? "")}
                {workspace.limited ? ` · ${t('navigation.search.limitReached')}` : ""}
                {workspace.source?.updated_at ? t('navigation.search.catalogUpdated', workspace.source.updated_at) : ""}
                {workspace.branch ? <div className="session-resource-search-diagnostic">
                  <div>{[`state: ${workspace.branch.state}`, workspace.branch.code && `code: ${workspace.branch.code}`,
                    workspace.branch.message && `message: ${workspace.branch.message}`,
                    workspace.branch.provider_id && `provider_id: ${workspace.branch.provider_id}`,
                    workspace.branch.error_owner && `error_owner: ${workspace.branch.error_owner}`,
                    workspace.branch.reason && `reason: ${workspace.branch.reason}`,
                    typeof workspace.branch.http_status === 'number' && `http_status: ${workspace.branch.http_status}`,
                    `retryable: ${workspace.branch.retryable}`,
                    workspace.branch.cursor && `cursor: ${workspace.branch.cursor}`,
                    `allocated_results: ${workspace.branch.allocated_results}`,
                    `returned_results: ${workspace.branch.returned_results}`,
                    workspace.request_id && `request_id: ${workspace.request_id}`]
                    .filter(Boolean).join(' · ')}</div>
                  {(workspace.branch.diagnostics ?? []).map((notice, index) => <div key={`${notice.owner}:${notice.code}:${index}`}>
                    {`${notice.severity}: ${notice.message} · code: ${notice.code} · owner: ${notice.owner}`}
                  </div>)}
                </div> : null}
              </div>)}
          </details>
        ) : null}
      </section>
    </>;
  }

  return (
    <>
    <section className="session-resource-explorer panel-feedback-host" aria-label={t('navigation.explorer.title')} aria-busy={catalogLoading}>
      {feedback}
      {explorer.navigationError && !navigationNodes.length && <div className="session-resource-state">{t("navigation.workspace.navigationUnavailable")}</div>}
      {navigationEmpty ? (
        <div className="session-resource-state">
          {t('navigation.workspace.empty')}
        </div>
      ) : null}
      <span className="tree-selection-status" aria-live="polite">{dropAnnouncement || t("tree.count", selection.selected.size)}</span>
      <ul
        className={`session-resource-list navigation-root${dropTargetClass("navigation_root")}`}
        ref={treeRef} role="tree" aria-multiselectable="true"
        tabIndex={0}
        aria-label={t('navigation.workspace.root')}
        data-testid="workspace-navigation-root-drop-target"
        onKeyDown={event => {
          if (event.target !== event.currentTarget) return;
          moveKey(event, { kind: "navigation_root" });
          if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return;
          event.preventDefault();
          const rect = event.currentTarget.getBoundingClientRect();
          setFolderMenu(null);
          setWorkspaceFolderMenu({ nodeId: null, parentNodeId: null, name: t('navigation.workspace.root'), x: rect.left, y: rect.top });
        }}
        onDragOver={(event) => handleDragOver(event, { kind: "navigation_root" })}
        onDragEnter={(event) => handleDragOver(event, { kind: "navigation_root" })}
        onDragLeave={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) clearDropTarget(); }}
        onDrop={(event) => handleDrop(event, { kind: "navigation_root" })}
        onContextMenu={(event) => {
          if (event.target !== event.currentTarget) {
            return;
          }
          event.preventDefault();
          setFolderMenu(null);
          setWorkspaceFolderMenu({
            nodeId: null,
            parentNodeId: null,
            name: t('navigation.workspace.root'),
            x: event.clientX,
            y: event.clientY,
          });
        }}
      >
        {workspaceFolderEditor?.mode === "create" && workspaceFolderEditor.parentNodeId === null
          ? renderWorkspaceFolderEditor(workspaceFolderEditor, 0)
          : null}
        {(navigationChildren.get(null) ?? []).map((node) => renderNavigationNode(node, []))}
      </ul>
    </section>
    {catalogActions && menu && <CatalogSelection menu={menu} explorer={explorer} actions={catalogActions}
      check={source => {
        if ((source ? !live.current.canStillMove(source) : menu.rows.some(({ item }) => !live.current.canStillMove(item)))
          || workspaceRequestKey(live.current.explorer.workspaceRequestTarget(menu.rows[0].item.workspaceId)) !== menu.route) {
          throw new Error(t("tree.changed"));
        }
      }}
      cut={() => cutSources(menu.rows[0].item, menu.rows.map(row => row.item))}
      paste={paste && menu.rows.length === 1 ? () => paste(menu.rows[0].item) : undefined}
      deleted={onSessionFolderDeleted} fail={handleError} close={() => setMenu(undefined)} />}
    <SessionResourceOverlays
      workspaceFolderMenu={workspaceFolderMenu}
      setWorkspaceFolderMenu={setWorkspaceFolderMenu}
      setWorkspaceFolderEditor={setWorkspaceFolderEditor}
      folderMenu={folderMenu}
      setFolderMenu={setFolderMenu}
      resourceDialog={resourceDialog}
      setResourceDialog={setResourceDialog}
      explorer={explorer}
      canCreateInSessionFolder={!!folderMenu && !workspaceSwitching && sessionCreationReady(folderMenu.workspaceId)}
      onRequestAddWorkspace={onRequestAddWorkspace}
      onCreateCatalogSession={onCreateCatalogSession}
      onSessionFolderDeleted={onSessionFolderDeleted}
      onStatusChange={onStatusChange}
      onClearError={() => setActionError(null)}
      handleError={handleError}
    />
    </>
  );
}
