import { t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../../api/workspaceIdentity";
import type { GatewayWorkspace, Session, SessionCatalogNode } from '../../types/backend';
import { formatDateTime } from '../../utils/format';

export type SessionFilterMode = 'all' | 'current' | 'attachments' | 'named';
export type SessionSortMode = 'created' | 'updated';
export type SessionGroupingMode = 'workspace' | 'time';

export interface SessionSection {
  id: string;
  label: string;
  sessions: Session[];
  totalCount: number;
  showMoreCount: number;
}

export interface VisibleWorkspaceNode {
  workspace: GatewayWorkspace;
  depth: number;
}

export interface WorkspaceFailurePresentation {
  title: string;
  message: string;
}

export interface WorkspaceStatusPresentation {
  label: string;
  title: string;
}

export const WORKSPACE_SECTION_RECENT_LIMIT = 10;
const RECENT_SECTION_DAYS = 7;

export function sessionCatalogHoverTitle(
  node: Pick<SessionCatalogNode, "name" | "created_at" | "updated_at">,
): string {
  const timestamp = formatDateTime(node.updated_at ?? node.created_at);
  return timestamp ? `${node.name}\n${t('navigation.catalog.updatedAt', timestamp)}` : node.name;
}

export function workspaceHoverTitle(workspace: GatewayWorkspace): string {
  const lines = [workspace.name];
  if (workspace.connection_kind === 'remote_gateway') {
    lines.push(...workspace.remote_gateways.map(remote => t('navigation.workspace.hostname', remote.host)));
  }
  return lines.join('\n');
}

/** 远程 Gateway 展示名的唯一实现：优先 SSH 配置主机名。 */
export function remoteGatewayName(workspace: GatewayWorkspace): string {
  return workspace.remote_gateways.map(remote => remote.ssh_config_host ?? remote.name ?? remote.host).join(t('navigation.listSeparator')) || t('navigation.workspace.remoteGateway');
}

export function workspaceFailurePresentation(
  workspace: GatewayWorkspace | undefined,
): WorkspaceFailurePresentation {
  if (workspace?.runtime_action === 'reconnect_remote_gateway') {
    return {
      title: t('navigation.workspace.remoteReadFailed'),
      message: t('navigation.workspace.remoteUnavailable', remoteGatewayName(workspace)),
    };
  }
  if (workspace?.status === 'offline' && workspace.managed) {
    return {
      title: t('navigation.workspace.stopped'),
      message: t('navigation.workspace.backendStopped'),
    };
  }
  return {
    title: t('navigation.workspace.catalogReadFailed'),
    message: t('navigation.workspace.catalogUnavailable'),
  };
}

export function workspaceStatusPresentation(
  workspace: GatewayWorkspace | undefined,
): WorkspaceStatusPresentation | null {
  // 工作区导航索引里仍存在该引用，但工作区已不在 Gateway 列表（被移除或尚未同步）。
  // 不能回落成一行可点击的幽灵节点，必须显式说明它为何不可用。
  if (!workspace) {
    return {
      label: t('navigation.workspace.noLongerAvailable'),
      title: t('navigation.workspace.noLongerRegistered'),
    };
  }
  if (workspace.starting) {
    const label = t('gateway.workspace.startingWorkspace');
    return { label, title: label };
  }
  if (workspace.status !== 'offline') return null;
  if (workspace.runtime_action === 'reconnect_remote_gateway') {
    const summary = t('navigation.workspace.remoteDisconnected', remoteGatewayName(workspace));
    return {
      label: t('navigation.workspace.connectionFailed'),
      title: workspace.connection_error
        ? t('navigation.workspace.technicalDetails', summary, workspace.connection_error)
        : summary,
    };
  }
  if (workspace.managed) {
    return {
      label: t('navigation.workspace.stopped'),
      title: workspace.connection_error
        ? t('navigation.workspace.backendStoppedDetails', workspace.connection_error)
        : t('navigation.workspace.backendStopped'),
    };
  }
  return {
    label: t('navigation.workspace.unavailable'),
    title: workspace.connection_error ?? t('navigation.workspace.currentlyUnavailable'),
  };
}

function sessionSortTime(session: Session, sortMode: SessionSortMode): number {
  const value = sortMode === 'updated' ? session.updated_at : session.created_at;
  const time = new Date(value || '').getTime();
  return Number.isFinite(time) ? time : 0;
}

export function sortSessions(sessions: Session[], sortMode: SessionSortMode): Session[] {
  const timestampedSessions = sessions.map((session) => ({
    session,
    timestamp: sessionSortTime(session, sortMode),
  }));
  timestampedSessions.sort((left, right) => right.timestamp - left.timestamp);
  return timestampedSessions.map(({ session }) => session);
}

function workspaceSectionLabel(workspaceId: string, workspaceName: string): string {
  if (workspaceName) {
    return workspaceName;
  }
  return workspaceId || 'workspace';
}

export function buildWorkspaceSections(
  sessions: Session[],
  workspaceName: string,
  capped: boolean,
): SessionSection[] {
  const groups = new Map<string, Session[]>();
  for (const session of sessions) {
    const workspaceId = session.workspace_id || 'workspace';
    const workspaceSessions = groups.get(workspaceId);
    if (workspaceSessions) {
      workspaceSessions.push(session);
    } else {
      groups.set(workspaceId, [session]);
    }
  }

  return [...groups.entries()].map(([workspaceId, groupSessions]) => {
    const visibleSessions =
      capped && groupSessions.length > WORKSPACE_SECTION_RECENT_LIMIT
        ? groupSessions.slice(0, WORKSPACE_SECTION_RECENT_LIMIT)
        : groupSessions;
    return {
      id: `workspace:${workspaceId}`,
      label: workspaceSectionLabel(workspaceId, workspaceName),
      sessions: visibleSessions,
      totalCount: groupSessions.length,
      showMoreCount: groupSessions.length - visibleSessions.length,
    };
  });
}

export function buildTimeSections(sessions: Session[], sortMode: SessionSortMode): SessionSection[] {
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfRecent = startOfToday - RECENT_SECTION_DAYS * 86_400_000;
  const recent: Session[] = [];
  const older: Session[] = [];

  for (const session of sessions) {
    if (sessionSortTime(session, sortMode) >= startOfRecent && recent.length < WORKSPACE_SECTION_RECENT_LIMIT) {
      recent.push(session);
    } else {
      older.push(session);
    }
  }

  const sections: SessionSection[] = [];
  if (recent.length > 0) {
    sections.push({
      id: 'time:recent',
      label: t('navigation.sessions.recent'),
      sessions: recent,
      totalCount: recent.length,
      showMoreCount: 0,
    });
  }
  if (older.length > 0) {
    sections.push({
      id: 'time:older',
      label: t('navigation.sessions.older'),
      sessions: older,
      totalCount: older.length,
      showMoreCount: 0,
    });
  }
  return sections;
}

export function buildVisibleWorkspaceTree(
  workspaces: GatewayWorkspace[],
  collapsedWorkspaceIds: Set<string>,
): VisibleWorkspaceNode[] {
  const workspaceIds = new Set(
    workspaces.map((workspace) => gatewayWorkspaceKey(workspace)),
  );
  const childrenByParent = new Map<string, GatewayWorkspace[]>();
  const roots: GatewayWorkspace[] = [];
  for (const workspace of workspaces) {
    const parentWorkspaceId = nullableGatewayWorkspaceKey(workspace.parent_workspace);
    if (!parentWorkspaceId || !workspaceIds.has(parentWorkspaceId)) {
      roots.push(workspace);
      continue;
    }
    const siblings = childrenByParent.get(parentWorkspaceId);
    if (siblings) {
      siblings.push(workspace);
    } else {
      childrenByParent.set(parentWorkspaceId, [workspace]);
    }
  }

  const result: VisibleWorkspaceNode[] = [];
  const visited = new Set<string>();
  const visit = (
    workspace: GatewayWorkspace,
    depth: number,
    visible: boolean,
  ) => {
    if (visited.has(gatewayWorkspaceKey(workspace))) {
      throw new Error(
        t('navigation.workspace.parentCycle', gatewayWorkspaceKey(workspace)),
      );
    }
    visited.add(gatewayWorkspaceKey(workspace));
    if (visible) {
      result.push({ workspace, depth });
    }
    const childrenVisible =
      visible && !collapsedWorkspaceIds.has(gatewayWorkspaceKey(workspace));
    for (const child of childrenByParent.get(gatewayWorkspaceKey(workspace)) ?? []) {
      visit(child, depth + 1, childrenVisible);
    }
  };

  for (const root of roots) {
    visit(root, 0, true);
  }
  if (visited.size !== workspaces.length) {
    const unresolved = workspaces.find(
      (workspace) => !visited.has(gatewayWorkspaceKey(workspace)),
    );
    throw new Error(
      t('navigation.workspace.parentUnresolved', unresolved?.workspace_id ?? "unknown"),
    );
  }
  return result;
}
