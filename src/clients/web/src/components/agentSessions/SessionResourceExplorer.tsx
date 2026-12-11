import { failureSummary } from "../../../../shared/core/failurePresentation";
import { formatNumber, t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { resolveCatalogSearchTarget } from "../../api/gateway/catalogSearch";
import { getSessionCatalogBreadcrumb } from "../../api/session/sessionCatalog";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEventHandler, type ReactNode } from "react";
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
import SessionStatusBadges from "./SessionStatusBadges";
import {
  buildSessionActivityBadges,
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
  onActionsChange?: (actions?: SessionResourceExplorerActions) => void;
  catalogReveal?: CatalogRevealRequest;
  apiPort: number;
  workspaces: GatewayWorkspace[];
  activeWorkspaceId: string | null;
  currentSessionId: string;
  currentSessionWorkspaceId: string | null;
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
  onRefreshWorkspaceSessions: (workspaceId: string) => Promise<void>;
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
  onOpenWorkspaceMenu: (workspace: GatewayWorkspace, x: number, y: number) => void;
  onOpenSessionMenu: (session: Session, workspaceId: string, x: number, y: number) => void;
  activeJobIdsBySession: ReadonlyMap<string, string>;
  unreadSessionKeys: ReadonlySet<string>;
  onRequestAddWorkspace: () => void;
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
        kind: "workspace",
        sessionKey: null,
        workspaceId,
      });
      continue;
    }
    nodes.push({
      id: `navigation:${node.node_id}`,
      parentId: parentNodeId,
      kind: "workspace_folder",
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
        kind: isSession ? "session" : "folder",
        sessionKey: isSession && item.session_id
          ? sessionScopeKey(workspaceId, item.session_id)
          : null,
        workspaceId: null,
      });
      if (!isSession) visitBranch(workspaceId, item.node_id);
    }
  };
  for (const workspace of workspaces) visitBranch(gatewayWorkspaceKey(workspace), null);
  return nodes;
}

export default function SessionResourceExplorer({
  onActionsChange,
  catalogReveal,
  apiPort,
  workspaces,
  activeWorkspaceId,
  currentSessionId,
  currentSessionWorkspaceId,
  selectedSessionKey,
  searchOpen,
  searchQuery,
  workspaceSwitching,
  removingWorkspaceIds,
  onActivateWorkspace,
  onSetWorkspaceParent,
  onRefreshWorkspaceSessions,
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
  activeJobIdsBySession,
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
  const [workspaceFolderPicker, setWorkspaceFolderPicker] = useState<string | null>(null);
  const workspaceFolderPickerAnchor = useRef<HTMLButtonElement | null>(null);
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
  const activityBadges = useMemo(() => buildSessionActivityBadges({
    nodes: buildSessionActivityNodes(navigationNodes, workspaces, explorer.branches),
    expandedIds: explorer.expandedIds,
    unreadSessionKeys,
    runningSessionKeys: new Set(activeJobIdsBySession.keys()),
  }), [
    activeJobIdsBySession,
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

  const {
    navigationChildren,
    dragItem,
    dropTargetClass,
    clearDropTarget,
    startDrag,
    clearDrag,
    handleDragOver,
    handleDrop,
    openingSession,
    openSessionNode,
  } = useSessionResourceTreeNavigation({
    explorer,
    navigationNodes,
    handleError,
    onSetWorkspaceParent,
    onRefreshWorkspaceSessions,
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

  const refreshWorkspaceNavigationInBackground = () => {
    void explorer.refreshNavigation().catch(() => {
      // 导航加载状态已有错误出口，不能再弹出一份操作错误。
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
  const readyWorkspacesInFolder = (nodeId: string) => {
    const targets: GatewayWorkspace[] = [];
    const visit = (nodes: WorkspaceNavigationNode[], nestedUnderWorkspace = false) => {
      for (const node of nodes) {
        if (node.kind !== "workspace_ref") {
          visit(navigationChildren.get(node.node_id) ?? []);
          continue;
        }
        const workspaceId = nullableGatewayWorkspaceKey(node.workspace);
        const workspace = workspaceId ? workspacesById.get(workspaceId) : undefined;
        if (!workspaceId || !workspace || (!nestedUnderWorkspace && workspaceNavigationParent(workspace))) continue;
        if (sessionCreationReady(workspaceId)) targets.push(workspace);
        visit(workspaceChildren.get(workspaceId) ?? [], true);
      }
    };
    visit(navigationChildren.get(nodeId) ?? []);
    return targets;
  };
  const renderNewSessionButton = (
    onClick: MouseEventHandler<HTMLButtonElement>,
    menuOpen?: boolean,
    disabledReason?: string,
  ) => (
    <button
      type="button"
      className="session-resource-row-action session-resource-create row-end-action"
      aria-label={t('navigation.sessions.new')}
      title={disabledReason ?? t('navigation.sessions.new')}
      aria-expanded={menuOpen}
      aria-haspopup={menuOpen === undefined ? undefined : "menu"}
      disabled={workspaceSwitching || !!disabledReason}
      onClick={onClick}
    >
      <span className="codicon codicon-new-session" aria-hidden="true" />
    </button>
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

  const renderCatalogIcon = (
    icon: string,
    loading: boolean,
    badge?: SessionActivityBadge,
  ) => (
    <span className="session-resource-node-icon" aria-hidden="true">
      <span className={`codicon ${loading ? "codicon-loading codicon-modifier-spin" : icon}`} />
      <SessionStatusBadges unread={badge?.unread ?? false} running={badge?.running ?? false} />
    </span>
  );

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

  const renderCatalogBranch = (
    workspaceId: string,
    parentNode: CatalogProjectedNode | null,
    depth: number,
    showContents = true,
  ): ReactNode => {
    const parentNodeId = parentNode?.node_id ?? null;
    const branch = catalogBranch(workspaceId, parentNodeId);
    const workspaceActionError = parentNodeId === null && actionError?.workspaceId === workspaceId
      ? actionError : null;
    if (!branch && !workspaceActionError) {
      return null;
    }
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
    const branchError = !branch?.loading
      && workspace?.status === "offline"
      && workspace.connection_error
      ? workspace.connection_error
      : branch?.error;
    const branchFailure = branchError
      ? workspaceFailurePresentation(workspace)
      : null;
    const failureTitle = workspaceActionError?.title ?? branchFailure?.title;
    return (
      <ul className="session-resource-list" role="group" aria-busy={branch?.loading || undefined}>
        {showContents && branch?.items.map((node) => renderCatalogNode(workspaceId, node, depth))}
        {showContents && branch?.consistency_warning ? (
          <li className="session-resource-error-card bt-error-notice" role="status">
            <strong>{t('navigation.catalog.physicalTreeInvalid')}</strong>
            <span>{t('navigation.catalog.physicalTreeExplanation')}</span>
            <div className="session-resource-error-actions">
              <button type="button" className="button-with-icon bt-error-action" onClick={refreshResourceTreeInBackground}>
                {t('navigation.catalog.revalidate')}
              </button>
              <button type="button" className="button-with-icon bt-error-action" onClick={() => openDiagnostic(t('navigation.catalog.physicalTreeInvalid'), branch.consistency_warning!, workspaceId)}>{t('navigation.diagnostic.viewLogs')}</button>
            </div>
          </li>
        ) : null}
        {failureTitle ? (
          <li className="session-resource-error-card bt-error-notice" role="alert">
            <strong className="failure-summary">{failureSummary(failureTitle)}</strong>
            <span className="failure-summary">{failureSummary(branchFailure?.message ?? t('navigation.workspace.checkConnection'))}</span>
            <div className="session-resource-error-actions">
              <button type="button" className="button-with-icon bt-error-action" disabled={recovering} onClick={() => void recoverWorkspace()}>
                {t(recovering ? 'navigation.workspace.recovering' : recoveryLabel)}
              </button>
              {reconnect ? (
                <button type="button" className="button-with-icon bt-error-action" onClick={onOpenConnectionManager}>{t('navigation.workspace.connections')}</button>
              ) : null}
              <button type="button" className="button-with-icon bt-error-action" onClick={() => openDiagnostic(failureTitle, [
                ...(workspaceActionError ? [`${workspaceActionError.title}: ${errorDiagnostic(workspaceActionError.error)}`] : []),
                ...(branchFailure ? [errorDiagnostic(branchError)] : []),
              ].join("\n\n"), workspaceId)}>{t('navigation.diagnostic.viewLogs')}</button>
              {workspaceActionError ? <button type="button" className="button-with-icon bt-error-action" onClick={() => setActionError(null)}>{t('navigation.close')}</button> : null}
            </div>
          </li>
        ) : null}
        {showContents && branch?.cursor ? (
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
    const workspace = workspacesById.get(workspaceId);
    const expansionId = `catalog:${workspaceId}:${node.node_id}`;
    const expanded = explorer.expandedIds.has(expansionId);
    const isFolder = node.kind === "folder";
    const canExpand = node.state !== "deleting";
    const loading = canExpand && expanded && isCatalogBranchLoading(workspaceId, node.node_id);
    const icon = isFolder
      ? expanded ? "codicon-folder-opened" : "codicon-folder"
      : !canExpand ? "codicon-comment-discussion"
      : expanded ? "codicon-chevron-down" : "codicon-chevron-right";
    const expandLabel = t(isFolder
      ? expanded ? 'navigation.catalog.collapseFolder' : 'navigation.catalog.expandFolder'
      : expanded ? 'navigation.catalog.collapseSession' : 'navigation.catalog.expandSession', node.name);
    const isCurrent = node.session_id === currentSessionId && workspaceId === currentSessionWorkspaceId;
    const sessionCacheKey = node.session_id
      ? sessionScopeKey(workspaceId, node.session_id)
      : null;
    const isSelected = sessionCacheKey !== null && sessionCacheKey === selectedSessionKey;
    const opening = sessionCacheKey !== null
      && sessionCacheKey === openingSession?.sessionKey;
    const unread = sessionCacheKey !== null && unreadSessionKeys.has(sessionCacheKey);
    const badge = activityBadges.get(expansionId);
    const openNode = () => {
      if (!node.session_id || !sessionCacheKey) {
        throw new Error(t('navigation.catalog.sessionIdMissing', node.node_id));
      }
      openSessionNode(workspaceId, node.session_id, sessionCacheKey);
    };
    const target: SessionResourceDropTarget = isFolder
      ? { kind: "session_folder", nodeId: node.node_id, workspaceId }
      : {
          kind: "session",
          nodeId: node.node_id,
          sessionId: node.session_id as string,
          workspaceId,
        };
    const targetKey = sessionResourceDropTargetKey(target);
    return (
      <li key={node.node_id} role="treeitem" aria-selected={isSelected} aria-expanded={canExpand ? expanded : undefined}>
        <div
          className={`session-resource-row row-with-actions${isSelected ? " current-session" : ""}${dropTargetClass(targetKey)}${dragItem?.nodeId === node.node_id ? " dragging" : ""}`}
          aria-current={isCurrent ? "true" : undefined}
          aria-grabbed={dragItem?.nodeId === node.node_id}
          draggable={node.state !== "deleting" && (isFolder ? node.folder_id !== null : true)}
          style={{ paddingLeft: `${depth * 12 + 4}px` }}
          data-testid={`catalog-node-${workspaceId}-${node.node_id}`}
          onDragStart={(event) => startDrag(
            event,
            isFolder
              ? {
                  kind: "session_folder",
                  nodeId: node.node_id,
                  workspaceId,
                  parentNodeId: node.parent_node_id ?? null,
                }
              : {
                  kind: "session",
                  nodeId: node.node_id,
                  sessionId: node.session_id as string,
                  workspaceId,
                  parentNodeId: node.parent_node_id ?? null,
                },
          )}
          onDragOver={(event) => handleDragOver(event, target)}
          onDragEnter={(event) => handleDragOver(event, target)}
          onDragLeave={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
              clearDropTarget();
            }
          }}
          onDrop={(event) => handleDrop(event, target)}
          onDragEnd={clearDrag}
          onContextMenu={(event) => {
            event.preventDefault();
            setWorkspaceFolderMenu(null);
            if (node.state === "deleting") return;
            if (isFolder && (node.folder_id || node.client_ref)) {
              setFolderMenu({
                workspaceId,
                nodeId: node.node_id,
                folderId: node.folder_id,
                parentNodeId: node.parent_node_id ?? null,
                name: node.name,
                x: event.clientX,
                y: event.clientY,
              });
              if (workspace?.status === "ready" && node.folder_id) {
                refreshSessionCatalogBranchInBackground(workspaceId, node.node_id);
              }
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
            onOpenSessionMenu(session, workspaceId, event.clientX, event.clientY);
          }}
        >
          <button
            type="button"
            className={`session-resource-main-action${canExpand ? " session-resource-expand-toggle" : ""}`}
            ref={workspaceId === catalogTarget.workspaceId && node.node_id === catalogTarget.nodeId ? catalogTarget.reveal : undefined}
            aria-expanded={canExpand ? expanded : undefined}
            aria-busy={loading || undefined}
            aria-label={canExpand ? expandLabel : node.name}
            aria-description={activityDescription(badge, isFolder)}
            title={isFolder ? node.name : sessionCatalogHoverTitle(node)}
            disabled={!canExpand}
            onClick={() => explorer.toggleExpanded(expansionId, workspaceId, node.node_id)}
          >
            {renderCatalogIcon(icon, loading, badge)}
            <span className="session-resource-label">{node.name}</span>
            {node.pending_state !== null || node.state === "deleting" ? (
              <span
                className="session-resource-pending-state"
                data-pending-state={node.pending_state}
                data-catalog-state={node.state ?? undefined}
                data-deletion-settlement={node.settlement ?? undefined}
                title={node.settlement_error ? failureSummary(node.settlement_error) : t('navigation.catalog.changeStatus', node.settlement === "pending" ? t('navigation.catalog.deleteDraining') : node.pending_state === "accepted" ? t('navigation.catalog.acceptedPending') : node.pending_state ?? node.state)}
              >
                {node.settlement_error ? t('navigation.catalog.deleteRepair') : node.settlement === "pending" ? t('navigation.catalog.deleteDraining') : node.settlement === "settled" ? t('navigation.catalog.deleteRefreshing') : node.state === "deleting" ? t('navigation.catalog.deleting') : node.pending_state === "committed" ? t('navigation.catalog.committed') : node.pending_state === "accepted" ? t('navigation.catalog.waitingToCommit') : t('navigation.catalog.syncing')}
              </span>
            ) : null}
          </button>
          {canExpand && expanded ? renderCatalogFreshness(workspaceId, node.node_id) : null}
          {isFolder && canExpand && node.folder_id && sessionCreationReady(workspaceId)
            ? renderNewSessionButton(() => onCreateCatalogSession(workspaceId, node.name, node.node_id)) : null}
          {!isFolder && canExpand ? (
            <button
              type="button"
              className="session-resource-row-action row-end-action"
              data-session-id={node.session_id ?? undefined}
              aria-label={t('navigation.sessions.view', node.name)}
              aria-description={unread ? t('thread.attention.newReply') : undefined}
              data-bt-tooltip-text={unread ? `${t('navigation.sessions.view', node.name)} · ${t('thread.attention.newReply')}` : t('navigation.sessions.view', node.name)}
              data-unread={unread || undefined}
              aria-busy={opening || undefined}
              onClick={openNode}
              onDoubleClick={node.session_id && onPinSession
                ? () => onPinSession(workspaceId, node.session_id!) : undefined}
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

  const renderWorkspace = (node: WorkspaceNavigationNode, depth: number): ReactNode => {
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
    const hoverTitle = [workspace ? workspaceHoverTitle(workspace) : node.name, host, status?.title]
      .filter(Boolean).join('\n');
    const unavailable = !workspace;
    const target: SessionResourceDropTarget = {
      kind: "workspace",
      nodeId: node.node_id,
      workspaceId,
      navigationParentNodeId: node.parent_node_id ?? null,
      parentWorkspaceId: nullableGatewayWorkspaceKey(workspace?.parent_workspace),
    };
    const targetKey = sessionResourceDropTargetKey(target);
    const childWorkspaces = workspaceChildren.get(workspaceId) ?? [];
    const badge = activityBadges.get(`workspace:${workspaceId}`);
    const activityLabel = activityDescription(badge, true);
    const statusLabel = status ? t('navigation.workspace.status', status.label) : host;
    return (
      <li key={node.node_id} role="treeitem" aria-expanded={expanded}>
        <div
          className={`session-resource-row row-with-actions workspace${ready ? " ready" : ""}${active ? " active-workspace" : ""}${removing ? " removing" : ""}${dropTargetClass(targetKey)}${dragItem?.nodeId === node.node_id ? " dragging" : ""}`}
          aria-current={active ? "location" : undefined}
          title={hoverTitle}
          aria-grabbed={dragItem?.nodeId === node.node_id}
          draggable={!workspaceSwitching && !unavailable && !removing}
          style={{ paddingLeft: `${depth * 12 + 4}px` }}
          data-testid={`workspace-node-${workspaceId}`}
          onDragStart={(event) => startDrag(event, {
            kind: "workspace",
            nodeId: node.node_id,
            workspaceId,
            parentWorkspaceId: nullableGatewayWorkspaceKey(workspace?.parent_workspace),
            parentNodeId: node.parent_node_id ?? null,
          })}
          onDragOver={(event) => handleDragOver(event, target)}
          onDragEnter={(event) => handleDragOver(event, target)}
          onDrop={(event) => handleDrop(event, target)}
          onDragEnd={clearDrag}
          onContextMenu={(event) => {
            event.preventDefault();
            if (removing) {
              return;
            }
            setWorkspaceFolderMenu(null);
            if (workspace) {
              onOpenWorkspaceMenu(workspace, event.clientX, event.clientY);
              if (workspace.status === "ready") {
                refreshSessionCatalogBranchInBackground(workspaceId, null);
              }
            }
          }}
        >
          <button
            type="button"
            className="session-resource-main-action session-resource-expand-toggle"
            aria-expanded={expanded}
            aria-busy={loading || undefined}
            aria-label={t(expanded ? 'navigation.workspace.collapse' : 'navigation.workspace.expand', node.name)}
            aria-description={[statusLabel, activityLabel].filter(Boolean).join(' · ') || undefined}
            disabled={removing}
            onClick={() => explorer.toggleExpanded(`workspace:${workspaceId}`, workspaceId, null)}
          >
            {renderCatalogIcon(expanded ? "codicon-root-folder-opened" : "codicon-root-folder", loading, badge)}
            <span className="session-resource-label workspace-label">{node.name}</span>
            {metaLabel ? (
              <span className="session-resource-workspace-meta" aria-hidden="true">{metaLabel}</span>
            ) : null}
          </button>
          {!removing && expanded ? renderCatalogFreshness(workspaceId, null) : null}
          {ready ? renderNewSessionButton(() => onCreateCatalogSession(workspaceId, node.name)) : null}
        </div>
        {expanded && childWorkspaces.length > 0 ? (
          <ul className="session-resource-list" role="group">
            {childWorkspaces.map((child) => renderWorkspace(child, depth + 1))}
          </ul>
        ) : null}
        {expanded || actionError?.workspaceId === workspaceId
          ? renderCatalogBranch(workspaceId, null, depth + 1, expanded) : null}
      </li>
    );
  };

  const renderNavigationNode = (node: WorkspaceNavigationNode, depth: number): ReactNode => {
    if (node.kind === "workspace_ref") {
      const workspace = node.workspace
        ? workspacesById.get(gatewayWorkspaceKey(node.workspace))
        : undefined;
      if (workspaceNavigationParent(workspace)) {
        return null;
      }
      return renderWorkspace(node, depth);
    }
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
    const targets = activeEditor ? [] : readyWorkspacesInFolder(node.node_id);
    const badge = activityBadges.get(expansionId);
    return (
      <li key={node.node_id} role="treeitem" aria-expanded={expanded}>
        <div
          className={`session-resource-row row-with-actions workspace-folder${dropTargetClass(targetKey)}${dragItem?.nodeId === node.node_id ? " dragging" : ""}`}
          aria-grabbed={dragItem?.nodeId === node.node_id}
          draggable={!activeEditor}
          data-testid={`workspace-folder-node-${node.node_id}`}
          style={{ paddingLeft: `${depth * 12 + 4}px` }}
          onDragStart={(event) => startDrag(event, {
            kind: "workspace_folder",
            nodeId: node.node_id,
            parentNodeId: node.parent_node_id ?? null,
          })}
          onDragOver={(event) => handleDragOver(event, target)}
          onDragEnter={(event) => handleDragOver(event, target)}
          onDrop={(event) => handleDrop(event, target)}
          onDragEnd={clearDrag}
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
            refreshWorkspaceNavigationInBackground();
          }}
        >
          <button
            type="button"
            className="session-resource-expand-toggle"
            aria-expanded={expanded}
            aria-label={t(expanded ? 'navigation.workspace.collapseFolder' : 'navigation.workspace.expandFolder', node.name)}
            aria-description={activityDescription(badge, true)}
            onClick={() => explorer.toggleExpanded(expansionId)}
          >
            <span className="session-resource-node-icon" aria-hidden="true">
              {/* 工作区文件夹用资料库文件夹区分于「会话目录」的普通文件夹。 */}
              <span className={`codicon ${expanded ? "codicon-folder-opened" : "codicon-folder-library"}`} />
              <SessionStatusBadges unread={badge?.unread ?? false} running={badge?.running ?? false} />
            </span>
          </button>
          {activeEditor ? (
            renderWorkspaceFolderNameInput(activeEditor)
          ) : (
            <button type="button" className="session-resource-label" onClick={() => explorer.toggleExpanded(expansionId)}>{node.name}</button>
          )}
          {!activeEditor ? renderNewSessionButton(event => {
            if (targets.length === 1) {
              onCreateCatalogSession(gatewayWorkspaceKey(targets[0]), targets[0].name);
              return;
            }
            workspaceFolderPickerAnchor.current = event.currentTarget;
            setWorkspaceFolderPicker(workspaceFolderPicker === node.node_id ? null : node.node_id);
          }, targets.length > 1 ? workspaceFolderPicker === node.node_id : undefined,
          targets.length === 0 ? t('navigation.workspace.noReadyWorkspaceInFolder') : undefined) : null}
        </div>
        {expanded ? (
          <ul className="session-resource-list" role="group">
            {workspaceFolderEditor?.mode === "create" && workspaceFolderEditor.parentNodeId === node.node_id
              ? renderWorkspaceFolderEditor(workspaceFolderEditor, depth + 1)
              : null}
            {children.map((child) => renderNavigationNode(child, depth + 1))}
          </ul>
        ) : null}
      </li>
    );
  };

  const actionErrorCard = actionError && !actionError.workspaceId ? (
    <div className="session-resource-error-card global session-resource-error bt-error-notice" role="alert">
      <strong className="failure-summary">{failureSummary(actionError.title)}</strong>
      <div className="session-resource-error-actions">
        <button type="button" className="button-with-icon bt-error-action" onClick={() => openDiagnostic(actionError.title, errorDiagnostic(actionError.error))}>{t('navigation.diagnostic.viewLogs')}</button>
        <button type="button" className="button-with-icon bt-error-action" onClick={() => setActionError(null)}>{t('navigation.close')}</button>
      </div>
    </div>
  ) : null;

  if (searchOpen && searchQuery.trim()) {
    return (
      <section className="session-resource-search-results panel-feedback-host" aria-label={t('navigation.search.results')} aria-busy={explorer.searching}>
        <div className="panel-feedback">
        {actionErrorCard}
        {explorer.searchError ? (
          <div className="session-resource-error-card global bt-error-notice" role="alert">
            <strong>{t('navigation.search.failed')}</strong>
            <div className="session-resource-error-actions">
              <button type="button" className="button-with-icon bt-error-action" onClick={() => openDiagnostic(t('navigation.search.failed'), explorer.searchError!)}>{t('navigation.diagnostic.viewLogs')}</button>
            </div>
          </div>
        ) : null}
        </div>
        {!explorer.searching && !explorer.searchError && explorer.searchResults.items.length === 0
          && !explorer.searchResults.workspaces.some((workspace) => workspace.status === "unavailable" || workspace.limited)
          ? <div className="session-resource-state">{t('navigation.search.empty')}</div> : null}
        {explorer.searchResults.items.map((item) => (
          <button
            type="button"
            className="session-resource-search-result"
            key={`${item.workspace_id}:${item.node_id}`}
            onClick={() => {
              if (item.node_kind === "workspace_folder") {
                explorer.revealWorkspaceFolder(item.breadcrumb_node_ids);
                onStatusChange(t('navigation.search.workspaceFolderRevealed', item.relative_path));
                return;
              }
              if (!item.owner) throw new Error(t('navigation.search.ownerMissing'));
              const nodeKind = item.node_kind;
              void resolveCatalogSearchTarget(apiPort, item.owner).then(async (route) => {
                if (nodeKind === "workspace") {
                  await onActivateWorkspace(route);
                } else {
                  const breadcrumb = nodeKind === "session" && item.session_id && item.owner
                    ? await getSessionCatalogBreadcrumb(apiPort,
                      { gateway_id: item.owner.gateway_id, workspace_id: item.owner.workspace_id }, item.session_id)
                    : undefined;
                  await explorer.revealSearchResult(route,
                    breadcrumb?.items.map((node) => node.node_id) ?? item.breadcrumb_node_ids, nodeKind);
                  if (nodeKind === "session") onCloseSearch();
                  if (item.session_id) await onSelectSession(route, item.session_id);
                }
              }).catch((error) => handleError(t('navigation.search.revealFailed'), error));
            }}
          >
            <strong>{item.name}</strong>
            <span title={item.relative_path}>{item.workspace_name} / {item.relative_path}</span>
            {item.node_kind === "session" && item.session_id ? (
              <SessionActivityIndicator
                running={activeJobIdsBySession.has(
                  sessionScopeKey(item.workspace_id, item.session_id),
                )}
                unread={unreadSessionKeys.has(
                  sessionScopeKey(item.workspace_id, item.session_id),
                )}
              />
            ) : null}
          </button>
        ))}
        {explorer.searchResults.limited ? <div className="session-resource-state">{t('navigation.search.limitReached')}</div> : null}
        {explorer.searchResults.workspaces.some((workspace) => workspace.status === "stale" || workspace.status === "unavailable"
          || workspace.limited || (workspace.branch?.diagnostics?.length ?? 0) > 0) ? (
          <details className="session-resource-offline-summary">
            <summary>{t('navigation.search.diagnosticSummary')}</summary>
            {explorer.searchResults.workspaces.filter((workspace) => workspace.status === "stale" || workspace.status === "unavailable"
              || workspace.limited || (workspace.branch?.diagnostics?.length ?? 0) > 0)
              .map((workspace) => <div key={workspace.workspace_id}>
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
    );
  }

  const workspaceFolderTargets = workspaceFolderPicker ? readyWorkspacesInFolder(workspaceFolderPicker) : [];
  return (
    <>
    <section className="session-resource-explorer panel-feedback-host" aria-label={t('navigation.explorer.title')} aria-busy={catalogLoading}>
      <div className="panel-feedback">
      {actionErrorCard}
      {explorer.navigationError ? (
        <div className="session-resource-error-card global bt-error-notice" role="alert">
          <strong>{t('navigation.workspace.listFailed')}</strong>
          <span>{t('navigation.workspace.navigationUnavailable')}</span>
          <div className="session-resource-error-actions">
            <button type="button" className="button-with-icon bt-error-action" onClick={() => void explorer.refreshNavigation().catch(() => undefined)}>
              {t('navigation.workspace.reloadList')}
            </button>
            <button type="button" className="button-with-icon bt-error-action" onClick={() => openDiagnostic(t('navigation.workspace.listFailed'), errorDiagnostic(explorer.navigationError))}>{t('navigation.diagnostic.viewLogs')}</button>
          </div>
        </div>
      ) : null}
      {explorer.revealError ? (
        <div className="session-resource-error-card bt-error-notice" role="alert">
          <strong>{t('navigation.sessions.revealCurrentFailed')}</strong>
          <span>{t('navigation.sessions.revealCurrentExplanation')}</span>
          <div className="session-resource-error-actions">
            <button type="button" className="button-with-icon bt-error-action" onClick={() => openDiagnostic(t('navigation.sessions.revealCurrentFailed'), explorer.revealError!, activeWorkspaceId ?? undefined)}>{t('navigation.diagnostic.viewLogs')}</button>
          </div>
        </div>
      ) : null}
      </div>
      {navigationEmpty ? (
        <div className="session-resource-state">
          {t('navigation.workspace.empty')}
        </div>
      ) : null}
      <ul
        className={`session-resource-list navigation-root${dropTargetClass("navigation_root")}`}
        role="tree"
        tabIndex={0}
        aria-label={t('navigation.workspace.root')}
        data-testid="workspace-navigation-root-drop-target"
        onKeyDown={event => {
          if (event.target !== event.currentTarget || (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10'))) return;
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
        {(navigationChildren.get(null) ?? []).map((node) => renderNavigationNode(node, 0))}
      </ul>
    </section>
    <SessionResourceOverlays
      workspaceFolderMenu={workspaceFolderMenu}
      setWorkspaceFolderMenu={setWorkspaceFolderMenu}
      setWorkspaceFolderEditor={setWorkspaceFolderEditor}
      folderMenu={folderMenu}
      setFolderMenu={setFolderMenu}
      resourceDialog={resourceDialog}
      setResourceDialog={setResourceDialog}
      explorer={explorer}
      workspaceFolderPicker={workspaceFolderPicker && workspaceFolderTargets.length > 0 ? {
        anchor: workspaceFolderPickerAnchor,
        targets: workspaceFolderTargets,
        onClose: () => setWorkspaceFolderPicker(null),
      } : undefined}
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
