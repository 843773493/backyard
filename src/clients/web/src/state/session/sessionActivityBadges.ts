import { sessionScopeKeyPrefix } from "./sessionScope";

/** 导航树节点身份：四种节点的折叠图标都要承载状态徽标。 */
export type SessionActivityNodeKind = "workspace" | "workspace_folder" | "folder" | "session";

export interface SessionActivityNode {
  /** 与展开态一致的身份：workspace:<工作区> / navigation:<节点> / catalog:<工作区>:<节点>。 */
  id: string;
  parentId: string | null;
  kind: SessionActivityNodeKind;
  /** 会话节点自身的作用域键；其它节点为 null。 */
  sessionKey: string | null;
  /** 工作区节点声明的所属工作区；只有工作区节点有。 */
  workspaceId: string | null;
}

export interface SessionActivityBadge {
  unread: boolean;
  running: boolean;
}

export interface SessionActivityInput {
  nodes: readonly SessionActivityNode[];
  expandedIds: ReadonlySet<string>;
  unreadSessionKeys: ReadonlySet<string>;
  runningSessionKeys: ReadonlySet<string>;
}

interface SubtreeState {
  /** 已加载会话节点中的状态。 */
  loadedUnread: boolean;
  loadedRunning: boolean;
  /** 按工作区作用域键汇总的状态，覆盖尚未加载的目录分支。 */
  scopedUnread: boolean;
  scopedRunning: boolean;
  /** 作用域内存在、但当前已加载节点无法表达的状态。 */
  hiddenUnread: boolean;
  hiddenRunning: boolean;
  workspaces: string[];
  loadedKeys: Set<string>;
}

/**
 * 计算每个节点折叠图标上要显示的待看／运行徽标。
 *
 * 截断规则：节点折叠时汇总子孙状态，展开后把状态交给更深的可见节点；会话节点自身
 * 的状态始终显示。工作区节点的作用域键可能尚未进入任何已加载目录分支，这类状态无法
 * 在更深的可见节点上表达，因此即使工作区展开也保留在工作区节点上，状态不会丢失。
 */
export function buildSessionActivityBadges({
  nodes,
  expandedIds,
  unreadSessionKeys,
  runningSessionKeys,
}: SessionActivityInput): ReadonlyMap<string, SessionActivityBadge> {
  const nodeById = new Map(nodes.map((node) => [node.id, node]));
  const childrenByParent = new Map<string, SessionActivityNode[]>();
  for (const node of nodes) {
    const parentId = node.parentId !== null && nodeById.has(node.parentId) ? node.parentId : "";
    const siblings = childrenByParent.get(parentId);
    if (siblings) siblings.push(node);
    else childrenByParent.set(parentId, [node]);
  }

  const stateById = new Map<string, SubtreeState>();
  const stateFor = (node: SessionActivityNode): SubtreeState => {
    const cached = stateById.get(node.id);
    if (cached) return cached;
    const state: SubtreeState = {
      loadedUnread: false,
      loadedRunning: false,
      scopedUnread: false,
      scopedRunning: false,
      hiddenUnread: false,
      hiddenRunning: false,
      workspaces: [],
      loadedKeys: new Set<string>(),
    };
    for (const child of childrenByParent.get(node.id) ?? []) {
      const childState = stateFor(child);
      state.loadedUnread ||= childState.loadedUnread;
      state.loadedRunning ||= childState.loadedRunning;
      state.scopedUnread ||= childState.scopedUnread;
      state.scopedRunning ||= childState.scopedRunning;
      state.hiddenUnread ||= childState.hiddenUnread;
      state.hiddenRunning ||= childState.hiddenRunning;
      state.workspaces.push(...childState.workspaces);
      for (const key of childState.loadedKeys) state.loadedKeys.add(key);
    }
    if (node.workspaceId !== null) {
      state.workspaces.push(node.workspaceId);
      const prefixes = state.workspaces.map(sessionScopeKeyPrefix);
      const scoped = (keys: ReadonlySet<string>) => {
        let hit = false;
        let hidden = false;
        for (const key of keys) {
          if (!prefixes.some((prefix) => key.startsWith(prefix))) continue;
          hit = true;
          if (!state.loadedKeys.has(key)) hidden = true;
        }
        return { hit, hidden };
      };
      const unread = scoped(unreadSessionKeys);
      const running = scoped(runningSessionKeys);
      state.scopedUnread ||= unread.hit;
      state.scopedRunning ||= running.hit;
      state.hiddenUnread ||= unread.hidden;
      state.hiddenRunning ||= running.hidden;
    }
    if (node.sessionKey !== null) {
      state.loadedKeys.add(node.sessionKey);
      state.loadedUnread ||= unreadSessionKeys.has(node.sessionKey);
      state.loadedRunning ||= runningSessionKeys.has(node.sessionKey);
      state.scopedUnread ||= unreadSessionKeys.has(node.sessionKey);
      state.scopedRunning ||= runningSessionKeys.has(node.sessionKey);
    }
    stateById.set(node.id, state);
    return state;
  };

  const badges = new Map<string, SessionActivityBadge>();
  const visibilityById = new Map<string, boolean>();
  // 折叠祖先之下的节点不渲染，徽标只在可见节点上存在，避免把状态留在看不见的行里。
  const isVisible = (node: SessionActivityNode): boolean => {
    const cached = visibilityById.get(node.id);
    if (cached !== undefined) return cached;
    const parent = node.parentId !== null ? nodeById.get(node.parentId) : undefined;
    const visible = parent === undefined
      || (expandedIds.has(parent.id) && isVisible(parent));
    visibilityById.set(node.id, visible);
    return visible;
  };
  for (const node of nodes) {
    if (!isVisible(node)) continue;
    const state = stateFor(node);
    const collapsed = !expandedIds.has(node.id);
    const selfUnread = node.sessionKey !== null && unreadSessionKeys.has(node.sessionKey);
    const selfRunning = node.sessionKey !== null && runningSessionKeys.has(node.sessionKey);
    let unread: boolean;
    let running: boolean;
    switch (node.kind) {
      case "workspace":
        unread = state.scopedUnread && (collapsed || state.hiddenUnread);
        running = state.scopedRunning && (collapsed || state.hiddenRunning);
        break;
      case "workspace_folder":
        unread = state.scopedUnread && collapsed;
        running = state.scopedRunning && collapsed;
        break;
      case "folder":
        unread = state.loadedUnread && collapsed;
        running = state.loadedRunning && collapsed;
        break;
      case "session":
        unread = state.loadedUnread && (collapsed || selfUnread);
        running = state.loadedRunning && (collapsed || selfRunning);
        break;
    }
    if (unread || running) badges.set(node.id, { unread, running });
  }
  return badges;
}
