import { t } from '../../../../shared/core/i18n/index.js';
import { useMemo, useRef, useState, type DragEvent } from "react";
import type { WorkspaceNavigationNode } from "../../types/backend";
import type { SessionResourceExplorerController } from "../../hooks/session/useSessionResourceExplorer";
import {
  decideSessionResourceDrop,
  sessionResourceDropTargetKey,
  workspaceDropZoneForPointer,
  type SessionResourceDragItem,
  type SessionResourceDropTarget,
  type SessionResourceDropZone,
  type WorkspaceNavigationPlacement,
} from "./sessionResourceDrag";
import { errorMessage } from "../../utils/errorMessage";

interface SessionResourceTreeNavigationOptions {
  explorer: SessionResourceExplorerController;
  navigationNodes: WorkspaceNavigationNode[];
  handleError: (prefix: string, error: unknown) => void;
  onSetWorkspaceParent: (workspaceId: string, parentWorkspaceId: string | null) => Promise<void>;
  onRefreshWorkspaceSessions: (workspaceId: string) => Promise<void>;
  onStatusChange: (message: string) => void;
  onSelectSession: (workspaceId: string, sessionId: string) => void | Promise<void>;
}

/**
 * 会话资源浏览器的共享拖放机制：导航层级派生、拖拽/放置状态机，以及两条归属层级各自的
 * 放置提交链——Gateway 工作区导航链（performWorkspaceDrop）与会话目录链（performSessionDrop）。
 * 两条链的状态机共享，但提交动作与失败回滚各自独立，互不渗透。
 */
export function useSessionResourceTreeNavigation({
  explorer,
  navigationNodes,
  handleError,
  onSetWorkspaceParent,
  onRefreshWorkspaceSessions,
  onStatusChange,
  onSelectSession,
}: SessionResourceTreeNavigationOptions) {
  const [dragItem, setDragItem] = useState<SessionResourceDragItem | null>(null);
  const [dropTargetKey, setDropTargetKey] = useState<string | null>(null);
  const [dropTargetZone, setDropTargetZone] = useState<SessionResourceDropZone | null>(null);
  const openingSessionRequestSequenceRef = useRef(0);
  const [openingSession, setOpeningSession] = useState<{
    requestSequence: number;
    sessionKey: string;
  } | null>(null);
  // 同一次拖放可能在同一 tick 内投递多次 drop（重复事件 / 快速双击）。
  // 首次 drop 会同步 clearDrag，但该次渲染闭包里的 dragItem 仍非空，
  // 因此必须用 ref 阻断重复提交，保证一次拖放只发一次移动请求。
  const dropInFlightRef = useRef(false);

  const navigationChildren = useMemo(() => {
    const childrenByParent = new Map<string | null, WorkspaceNavigationNode[]>();
    for (const node of navigationNodes) {
      const parentId = node.parent_node_id ?? null;
      const siblings = childrenByParent.get(parentId);
      if (siblings) {
        siblings.push(node);
      } else {
        childrenByParent.set(parentId, [node]);
      }
    }
    for (const siblings of childrenByParent.values()) {
      siblings.sort((left, right) => left.position - right.position || left.name.localeCompare(right.name));
    }
    return childrenByParent;
  }, [navigationNodes]);

  const dropTargetClass = (targetKey: string): string => (
    dropTargetKey === targetKey && dropTargetZone
      ? ` drop-${dropTargetZone}`
      : ""
  );

  const clearDropTarget = () => {
    setDropTargetKey(null);
    setDropTargetZone(null);
  };

  const startDrag = (
    event: DragEvent<HTMLElement>,
    item: SessionResourceDragItem,
  ) => {
    setDragItem(item);
    setDropTargetKey(null);
    setDropTargetZone(null);
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("application/x-backyard-session-resource", JSON.stringify(item));
    event.dataTransfer.setData("text/plain", item.nodeId);
  };

  const clearDrag = () => {
    setDragItem(null);
    clearDropTarget();
  };

  const dropZoneForEvent = (
    event: DragEvent<HTMLElement>,
    target: SessionResourceDropTarget,
  ): SessionResourceDropZone => {
    if (
      (dragItem?.kind === "workspace" || dragItem?.kind === "workspace_folder")
      && (target.kind === "workspace" || target.kind === "workspace_folder")
    ) {
      const bounds = event.currentTarget.getBoundingClientRect();
      return workspaceDropZoneForPointer(event.clientY, bounds.top, bounds.height);
    }
    return "inside";
  };

  const handleDragOver = (
    event: DragEvent<HTMLElement>,
    target: SessionResourceDropTarget,
  ) => {
    if (!dragItem) {
      return;
    }
    event.stopPropagation();
    const zone = dropZoneForEvent(event, target);
    const decision = decideSessionResourceDrop(dragItem, target, zone);
    if (!decision.allowed) {
      event.dataTransfer.dropEffect = "none";
      setDropTargetKey(null);
      setDropTargetZone(null);
      return;
    }
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    setDropTargetKey(sessionResourceDropTargetKey(target));
    setDropTargetZone(zone);
  };

  const placeWorkspaceNavigation = (
    nodeId: string,
    parentNodeId: string | null,
    placement: WorkspaceNavigationPlacement,
  ) => explorer.placeWorkspaceNode(
    nodeId,
    parentNodeId,
    placement.mode,
    placement.mode === "last" ? undefined : placement.targetNodeId,
  );

  const originalNavigationPlacement = (
    source: Extract<SessionResourceDragItem, { kind: "workspace" | "workspace_folder" }>,
  ): WorkspaceNavigationPlacement => {
    const siblings = navigationChildren.get(source.parentNodeId) ?? [];
    const sourceIndex = siblings.findIndex((node) => node.node_id === source.nodeId);
    const nextSibling = sourceIndex >= 0 ? siblings[sourceIndex + 1] : undefined;
    return nextSibling
      ? { mode: "before", targetNodeId: nextSibling.node_id }
      : { mode: "last" };
  };

  const restoreNavigationPlacement = async (
    source: Extract<SessionResourceDragItem, { kind: "workspace" | "workspace_folder" }>,
    error: unknown,
    rollbackPlacement: WorkspaceNavigationPlacement,
  ): Promise<never> => {
    try {
      await placeWorkspaceNavigation(source.nodeId, source.parentNodeId, rollbackPlacement);
    } catch (rollbackError) {
      throw new Error(
        t('navigation.drag.restoreFailed', errorMessage(error), errorMessage(rollbackError)),
      );
    }
    throw error;
  };

  const moveWorkspaceNavigation = async (
    source: Extract<SessionResourceDragItem, { kind: "workspace" | "workspace_folder" }>,
    parentNodeId: string | null,
    placement: WorkspaceNavigationPlacement,
  ) => {
    const rollbackPlacement = originalNavigationPlacement(source);
    await placeWorkspaceNavigation(source.nodeId, parentNodeId, placement);
    return rollbackPlacement;
  };

  const performWorkspaceDrop = async (
    source: Extract<SessionResourceDragItem, { kind: "workspace" | "workspace_folder" }>,
    target: SessionResourceDropTarget,
    zone: SessionResourceDropZone,
  ) => {
    const decision = decideSessionResourceDrop(source, target, zone);
    if (!decision.allowed) {
      throw new Error(decision.reason);
    }
    if (decision.action.kind === "move_workspace_navigation") {
      if (source.kind !== "workspace" && source.kind !== "workspace_folder") {
        throw new Error(t('navigation.drag.workspaceOrFolderRequired'));
      }
      const rollbackPlacement = await moveWorkspaceNavigation(
        source,
        decision.action.parentNodeId,
        decision.action.placement,
      );
      if (source.kind === "workspace" && source.parentWorkspaceId !== null) {
        try {
          await onSetWorkspaceParent(source.workspaceId, null);
        } catch (error) {
          await restoreNavigationPlacement(source, error, rollbackPlacement);
        }
      }
      onStatusChange(
        zone === "inside"
          ? source.kind === "workspace" ? t('navigation.drag.workspaceMoved') : t('navigation.drag.workspaceFolderMoved')
          : source.kind === "workspace" ? t('navigation.drag.workspaceReordered') : t('navigation.drag.workspaceFolderReordered'),
      );
      return;
    }
    if (decision.action.kind === "set_workspace_parent") {
      if (source.kind !== "workspace") {
        throw new Error(t('navigation.drag.workspaceRequired'));
      }
      const rollbackPlacement = await moveWorkspaceNavigation(
        source,
        decision.action.navigationParentNodeId,
        decision.action.placement,
      );
      if (source.parentWorkspaceId !== decision.action.parentWorkspaceId) {
        try {
          await onSetWorkspaceParent(source.workspaceId, decision.action.parentWorkspaceId);
        } catch (error) {
          await restoreNavigationPlacement(source, error, rollbackPlacement);
        }
      }
      onStatusChange(zone === "inside" ? t('navigation.drag.childWorkspaceSet') : t('navigation.drag.childWorkspaceReordered'));
      return;
    }
    throw new Error(t('navigation.drag.workspaceOrFolderRequired'));
  };

  const performSessionDrop = async (
    source: Extract<SessionResourceDragItem, { kind: "session" | "session_folder" }>,
    target: SessionResourceDropTarget,
    zone: SessionResourceDropZone,
  ) => {
    const decision = decideSessionResourceDrop(source, target, zone);
    if (!decision.allowed) {
      throw new Error(decision.reason);
    }
    // 会话来源的决策只会产出 move_catalog_node；此处守卫同时满足 TS 判别联合收窄，
    // 并在决策契约一旦被改坏时立刻抛出而不是静默什么都不做。
    if (decision.action.kind !== "move_catalog_node") {
      throw new Error(t('navigation.drag.catalogMoveRequired'));
    }
    await explorer.moveCatalogNode(
      source.workspaceId,
      source.nodeId,
      decision.action.parentNodeId,
      source.parentNodeId,
    );
    onStatusChange(source.kind === "session"
      ? t('navigation.drag.sessionMovePending')
      : t('navigation.drag.sessionFolderMovePending'));
    // 本地意图已持久化；这里只回读权威会话列表，实际提交由原 outbox 继续跟踪。
    try {
      await onRefreshWorkspaceSessions(source.workspaceId);
    } catch (error) {
      handleError(t('navigation.drag.refreshSessionsFailed'), error);
    }
  };

  const performDrop = async (
    source: SessionResourceDragItem,
    target: SessionResourceDropTarget,
    zone: SessionResourceDropZone,
  ) => {
    if (source.kind === "session" || source.kind === "session_folder") {
      return performSessionDrop(source, target, zone);
    }
    return performWorkspaceDrop(source, target, zone);
  };

  const handleDrop = (
    event: DragEvent<HTMLElement>,
    target: SessionResourceDropTarget,
  ) => {
    if (!dragItem || dropInFlightRef.current) {
      return;
    }
    event.stopPropagation();
    const source = dragItem;
    const zone = dropZoneForEvent(event, target);
    const decision = decideSessionResourceDrop(source, target, zone);
    if (!decision.allowed) {
      clearDrag();
      handleError(t('navigation.drag.unavailable'), new Error(decision.reason));
      return;
    }
    event.preventDefault();
    clearDrag();
    dropInFlightRef.current = true;
    void performDrop(source, target, zone)
      .catch((error) => handleError(t('navigation.drag.failed'), error))
      .finally(() => {
        dropInFlightRef.current = false;
      });
  };

  /**
   * 打开会话并维护进行中状态：同一会话只保留最后一次请求的 loading，
   * 迟到的旧请求完成时不得清除当前请求的 loading。
   */
  const openSessionNode = (
    workspaceId: string,
    sessionId: string,
    sessionKey: string,
  ) => {
    const requestSequence = ++openingSessionRequestSequenceRef.current;
    setOpeningSession({ requestSequence, sessionKey });
    void Promise.resolve().then(() => onSelectSession(workspaceId, sessionId))
      .catch((error) => handleError(t('navigation.sessions.openFailed'), error))
      .finally(() => {
        setOpeningSession((current) => (
          current?.requestSequence === requestSequence ? null : current
        ));
      });
  };

  return {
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
  };
}
