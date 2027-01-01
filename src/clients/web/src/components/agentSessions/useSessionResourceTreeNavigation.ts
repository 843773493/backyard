import { t } from '../../../../shared/core/i18n/index.js';
import { beginTreeDrag, endTreeDrag, treeDrag } from "../../hooks/treeDrag";
import { useLayoutEffect, useMemo, useRef, useState, type DragEvent, type KeyboardEvent } from "react";
import type { WorkspaceNavigationNode } from "../../types/backend";
import type { SessionResourceExplorerController } from "../../hooks/session/useSessionResourceExplorer";
import {
  decideSessionResourceDrop,
  sessionResourceDropTargetKey,
  workspaceDropZoneForPointer,
  type SessionResourceDragItem,
  type SessionResourceDropAction,
  type SessionResourceDropTarget,
  type SessionResourceDropZone,
  type WorkspaceNavigationPlacement,
} from "./sessionResourceDrag";
import { showTreeDragCount, useTreeDrop } from "../../hooks/useTreeDrop";
import { catalogResourceUri, workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { errorMessage } from "../../utils/errorMessage";

export type CatalogDragItem = Extract<SessionResourceDragItem, { kind: "session" | "session_folder" }>;

interface SessionResourceTreeNavigationOptions {
  selectedSources: (item: CatalogDragItem) => CatalogDragItem[];
  canStillMove: (source: SessionResourceDragItem) => boolean;
  explorer: SessionResourceExplorerController;
  navigationNodes: WorkspaceNavigationNode[];
  handleError: (prefix: string, error: unknown) => void;
  onSetWorkspaceParent: (workspaceId: string, parentWorkspaceId: string | null) => Promise<void>;
  onStatusChange: (message: string) => void;
  onSelectSession: (workspaceId: string, sessionId: string) => void | Promise<void>;
}

/**
 * 会话资源浏览器的共享拖放机制：导航层级派生、拖拽/放置状态机，以及两条归属层级各自的
 * 放置提交链——Gateway 工作区导航链（performWorkspaceDrop）与会话目录链（performSessionDrop）。
 * 两条链的状态机共享，但提交动作与失败回滚各自独立，互不渗透。
 */
export function useSessionResourceTreeNavigation({
  canStillMove, selectedSources,
  explorer,
  navigationNodes,
  handleError,
  onSetWorkspaceParent,
  onStatusChange,
  onSelectSession,
}: SessionResourceTreeNavigationOptions) {
  const drop = useTreeDrop();
  const verify = useRef(canStillMove);
  useLayoutEffect(() => { verify.current = canStillMove; });
  const frozen = useRef<CatalogDragItem[]>([]);
  const [cut, setCut] = useState<SessionResourceDragItem | null>(null);
  const [dragItem, setDragItem] = useState<SessionResourceDragItem | null>(null);
  const [dropTargetKey, setDropTargetKey] = useState<string | null>(null);
  const [dropTargetZone, setDropTargetZone] = useState<SessionResourceDropZone | null>(null);
  const openingSessionRequestSequenceRef = useRef(0);
  const [openingSession, setOpeningSession] = useState<{
    requestSequence: number;
    sessionKey: string;
  } | null>(null);
  // 拖放与键盘粘贴共用提交边界，阻止同一帧中的重复移动。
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
    drop.leave();
    setDropTargetKey(null);
    setDropTargetZone(null);
  };

  const startDrag = (
    event: DragEvent<HTMLElement>,
    item: SessionResourceDragItem,
  ) => {
    setCut(null);
    setDragItem(item);
    setDropTargetKey(null);
    setDropTargetZone(null);
    event.dataTransfer.effectAllowed = "move";
    frozen.current = item.kind === "session" || item.kind === "session_folder" ? selectedSources(item) : [];
    const sources = frozen.current;
    if (item.kind === "session" || item.kind === "session_folder") {
      if (!sources.length || !sources.every(canStillMove)) { event.preventDefault(); setDragItem(null); return; }
      const resources = sources.map(source => ({
        uri: catalogResourceUri(workspaceOwnerFromKey(source.workspaceId), source.kind === "session" ? "session" : "folder",
          source.kind === "session" ? source.sessionId : source.nodeId),
        kind: source.kind, path: source.nodeId, label: source.nodeId,
      }));
      const element = event.currentTarget;
      beginTreeDrag(event.dataTransfer, element, { type: "sessions", workspaceId: item.workspaceId, resources,
        valid: () => element.isConnected && sources.every(source => verify.current(source)) });
      showTreeDragCount(event, resources.length);
    } else event.dataTransfer.setData("application/x-backyard-workspace-navigation", crypto.randomUUID());
  };

  const clearDrag = () => {
    endTreeDrag();
    drop.clear();
    setDragItem(null);
    clearDropTarget();
  };

  const dropZoneForEvent = (
    event: DragEvent<HTMLElement>,
    target: SessionResourceDropTarget,
  ): SessionResourceDropZone => {
    if (
      ((dragItem?.kind === "workspace" || dragItem?.kind === "workspace_folder")
        && (target.kind === "workspace" || target.kind === "workspace_folder"))
      || ((dragItem?.kind === "session" || dragItem?.kind === "session_folder")
        && (target.kind === "session" || target.kind === "session_folder"))
    ) {
      const bounds = event.currentTarget.getBoundingClientRect();
      return workspaceDropZoneForPointer(event.clientY, bounds.top, bounds.height);
    }
    return "inside";
  };

  const decide = (source: SessionResourceDragItem, target: SessionResourceDropTarget, zone: SessionResourceDropZone) => {
    if (source.kind !== "session" && source.kind !== "session_folder") return decideSessionResourceDrop(source, target, zone);
    const sources = frozen.current;
    const chosen = new Set(sources.map(item => item.nodeId));
    if (target.kind === "session" || target.kind === "session_folder") {
      let key: string | null | undefined = target.nodeId;
      const seen = new Set<string>();
      while (key && !seen.has(key)) {
        if (chosen.has(key)) return { allowed: false as const, reason: t("navigation.drag.sessionIntoSelf") };
        seen.add(key);
        key = catalogParents.get(`${source.workspaceId}:${key}`);
      }
    }
    const parent = target.kind === "session" || target.kind === "session_folder" ? target.nodeId : null;
    const moving = zone === "inside" && sources.find(item => item.parentNodeId !== parent);
    return decideSessionResourceDrop(moving || source, target, zone);
  };
  const catalogParents = useMemo(() => {
    const parents = new Map<string, string | null>();
    for (const [branchKey, branch] of explorer.branches) {
      const workspace = branchKey.slice(0, branchKey.lastIndexOf(":"));
      for (const item of branch.items) parents.set(`${workspace}:${item.node_id}`, item.parent_node_id);
    }
    return parents;
  }, [explorer.branches]);

  const handleDragOver = (
    event: DragEvent<HTMLElement>,
    target: SessionResourceDropTarget,
  ) => {
    if (!dragItem) {
      return;
    }
    event.stopPropagation();
    const zone = dropZoneForEvent(event, target);
    const decision = decide(dragItem, target, zone);
    if (!decision.allowed) {
      drop.leave();
      event.dataTransfer.dropEffect = "none";
      setDropTargetKey(null);
      setDropTargetZone(null);
      return;
    }
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    const hover = zone === "inside" && (target.kind === "session" || target.kind === "session_folder")
      && explorer.branches.get(`${target.workspaceId}:${target.nodeId}`)?.items.length
      ? `catalog:${target.workspaceId}:${target.nodeId}` : undefined;
    drop.over(event, sessionResourceDropTargetKey(target) + zone, hover);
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
    action: SessionResourceDropAction,
    zone: SessionResourceDropZone,
  ) => {
    if (action.kind === "move_workspace_navigation") {
      const rollbackPlacement = await moveWorkspaceNavigation(
        source,
        action.parentNodeId,
        action.placement,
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
    if (action.kind === "set_workspace_parent") {
      if (source.kind !== "workspace") {
        throw new Error(t('navigation.drag.workspaceRequired'));
      }
      const rollbackPlacement = await moveWorkspaceNavigation(
        source,
        action.navigationParentNodeId,
        action.placement,
      );
      if (source.parentWorkspaceId !== action.parentWorkspaceId) {
        try {
          await onSetWorkspaceParent(source.workspaceId, action.parentWorkspaceId);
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
    action: SessionResourceDropAction,
  ) => {
    // 会话来源的决策只会产出 move_catalog_node；此处守卫同时满足 TS 判别联合收窄，
    // 并在决策契约一旦被改坏时立刻抛出而不是静默什么都不做。
    if (action.kind !== "move_catalog_node") {
      throw new Error(t('navigation.drag.catalogMoveRequired'));
    }
    if (!frozen.current.length || !frozen.current.every(canStillMove)) throw new Error(t("tree.changed"));
    await explorer.placeCatalogNodes(source.workspaceId, frozen.current, action.parentNodeId, action.zone, action.anchor);
    onStatusChange(source.kind === "session"
      ? t('navigation.drag.sessionMovePending')
      : t('navigation.drag.sessionFolderMovePending'));
  };

  const submitMove = (
    source: SessionResourceDragItem,
    target: SessionResourceDropTarget,
    event?: DragEvent<HTMLElement>,
  ) => {
    if (dropInFlightRef.current) return false;
    event?.stopPropagation();
    const zone = event ? dropZoneForEvent(event, target) : "inside";
    clearDrag();
    const decision = decide(source, target, zone);
    if (!decision.allowed) {
      handleError(t(event ? 'navigation.drag.unavailable' : 'navigation.clipboard.moveFailed'), new Error(decision.reason));
      return false;
    }
    event?.preventDefault();
    dropInFlightRef.current = true;
    const move = source.kind === "session" || source.kind === "session_folder"
      ? performSessionDrop(source, decision.action)
      : performWorkspaceDrop(source, decision.action, zone);
    void move.catch((error) => handleError(t(event ? 'navigation.drag.failed' : 'navigation.clipboard.moveFailed'), error))
      .finally(() => {
        dropInFlightRef.current = false;
      });
    return true;
  };

  const handleDrop = (event: DragEvent<HTMLElement>, target: SessionResourceDropTarget) => {
    if (!dragItem) return;
    event.stopPropagation();
    event.preventDefault();
    const hit = sessionResourceDropTargetKey(target) + dropZoneForEvent(event, target);
    if (!drop.matches(event, hit) || ((dragItem.kind === "session" || dragItem.kind === "session_folder")
      && treeDrag(event.currentTarget.ownerDocument, event.dataTransfer, true)?.type !== "sessions")) {
      const decision = decide(dragItem, target, dropZoneForEvent(event, target));
      handleError(t("navigation.drag.unavailable"), new Error(decision.allowed ? t("tree.changed") : decision.reason));
      clearDrag();
      return;
    }
    submitMove(dragItem, target, event);
  };

  const moveKey = (event: KeyboardEvent<HTMLElement>, target: SessionResourceDropTarget, source?: SessionResourceDragItem) => {
    if (event.defaultPrevented || event.nativeEvent.isComposing || event.altKey || event.shiftKey) return;
    if (event.target !== event.currentTarget && !(event.target as Element).closest("button")) return;
    const command = event.ctrlKey || event.metaKey;
    const key = event.key.toLowerCase();
    const cancel = key === "escape" && !command && cut;
    const cutting = command && key === "x" && source;
    const pasting = command && key === "v" && cut;
    if (!cancel && !cutting && !pasting) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.repeat) return;
    if (cancel) {
      setCut(null);
    } else if (cutting) {
      cutSources(cutting);
    } else if (pasting) {
      if (!canStillMove(pasting)) {
        setCut(null);
        handleError(t('navigation.clipboard.moveFailed'), new Error(t('navigation.clipboard.cutUnavailable')));
      } else if (submitMove(pasting, target)) {
        setCut(null);
      }
    }
  };

  const cutSources = (source: SessionResourceDragItem, sources?: CatalogDragItem[]) => {
    frozen.current = sources ?? (source.kind === "session" || source.kind === "session_folder" ? selectedSources(source) : []);
    setCut(source);
  };
  const cutKey = cut && sessionResourceDropTargetKey(cut);
  const moveRow = (item: SessionResourceDragItem, enabled: boolean) => {
    const target = item.kind === "workspace" ? { ...item, navigationParentNodeId: item.parentNodeId } : item;
    return {
      draggable: enabled,
      tabIndex: -1,
      "data-cut": cutKey === sessionResourceDropTargetKey(item)
        || (!!cut && frozen.current.some(source => "workspaceId" in item && item.workspaceId === source.workspaceId && source.nodeId === item.nodeId)) || undefined,
      "aria-keyshortcuts": enabled ? "Control+X Control+V Meta+X Meta+V" : undefined,
      onKeyDown: (event: KeyboardEvent<HTMLElement>) => { if (enabled) moveKey(event, target, item); },
      onDragStart: (event: DragEvent<HTMLElement>) => startDrag(event, item),
      onDragOver: (event: DragEvent<HTMLElement>) => handleDragOver(event, target),
      onDragEnter: (event: DragEvent<HTMLElement>) => handleDragOver(event, target),
      onDragLeave: (event: DragEvent<HTMLElement>) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) clearDropTarget();
      },
      onDrop: (event: DragEvent<HTMLElement>) => handleDrop(event, target),
      onDragEnd: clearDrag,
    };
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
    navigationChildren, cutSources,
    paste: cut && (cut.kind === "session" || cut.kind === "session_folder")
      ? (target: CatalogDragItem) => { if (submitMove(cut, target)) setCut(null); } : undefined,
    hoverExpanded: drop.expanded,
    dropAnnouncement: dragItem && frozen.current.length
      ? t("tree.drag", frozen.current.length, t(dropTargetZone ? `tree.${dropTargetZone}` : "tree.invalid")) : undefined,
    cancelMove: () => {
      if (dragItem) { clearDrag(); return true; }
      if (cut) { setCut(null); return true; }
      return false;
    },
    dragItem,
    dropTargetClass,
    clearDropTarget,
    startDrag,
    clearDrag,
    handleDragOver,
    handleDrop,
    moveRow,
    moveKey,
    openingSession,
    openSessionNode,
  };
}
