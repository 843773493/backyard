import { parseSessionScopeKey } from "./sessionScope";

export interface SessionActivityNode {
  /** 与展开态一致的身份：workspace:<工作区> / navigation:<节点> / catalog:<工作区>:<节点>。 */
  id: string;
  parentId: string | null;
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

export interface SessionActivityCounts {
  unread: number;
  running: number;
}

/** 悬停显示整棵子树的已知状态；徽标只占当前可见层的一格。 */
export function buildSessionActivity({
  nodes,
  expandedIds,
  unreadSessionKeys,
  runningSessionKeys,
}: SessionActivityInput) {
  const nodeById = new Map(nodes.map((node) => [node.id, node]));
  const childrenByParent = new Map<string, SessionActivityNode[]>();
  const loadedKeys = new Set(nodes.flatMap(node => node.sessionKey === null ? [] : [node.sessionKey]));
  for (const node of nodes) {
    const parentId = node.parentId !== null && nodeById.has(node.parentId) ? node.parentId : "";
    const siblings = childrenByParent.get(parentId);
    if (siblings) siblings.push(node);
    else childrenByParent.set(parentId, [node]);
  }

  // 目录未加载时已知的状态仍归工作区，只在目录已确认归属后计入其所在分支。
  const unplacedByWorkspace = new Map<string, SessionActivityCounts>();
  for (const [kind, keys] of [["unread", unreadSessionKeys], ["running", runningSessionKeys]] as const) {
    for (const key of keys) {
      if (loadedKeys.has(key)) continue;
      const { workspaceId } = parseSessionScopeKey(key);
      const counts = unplacedByWorkspace.get(workspaceId) ?? { unread: 0, running: 0 };
      counts[kind]++;
      unplacedByWorkspace.set(workspaceId, counts);
    }
  }

  const countsByNode = new Map<string, SessionActivityCounts>();
  const badges = new Map<string, SessionActivityBadge>();
  const visit = (node: SessionActivityNode, visible: boolean): SessionActivityCounts => {
    const ownUnread = node.sessionKey !== null && unreadSessionKeys.has(node.sessionKey);
    const ownRunning = node.sessionKey !== null && runningSessionKeys.has(node.sessionKey);
    const unplaced = node.workspaceId === null ? undefined : unplacedByWorkspace.get(node.workspaceId);
    const counts = { unread: Number(ownUnread) + (unplaced?.unread ?? 0), running: Number(ownRunning) + (unplaced?.running ?? 0) };
    const expanded = expandedIds.has(node.id);
    for (const child of childrenByParent.get(node.id) ?? []) {
      const childCounts = visit(child, visible && expanded);
      counts.unread += childCounts.unread;
      counts.running += childCounts.running;
    }
    if (visible) {
      countsByNode.set(node.id, counts);
      // 展开后，工作区只替尚未定位的会话保留提示；各可见子节点自行显示其余状态。
      const unread = expanded ? ownUnread || Boolean(unplaced?.unread) : counts.unread > 0;
      const running = expanded ? ownRunning || Boolean(unplaced?.running) : counts.running > 0;
      if (unread || running) badges.set(node.id, { unread, running });
    }
    return counts;
  };
  for (const root of childrenByParent.get("") ?? []) visit(root, true);
  return { countsByNode, badges };
}
