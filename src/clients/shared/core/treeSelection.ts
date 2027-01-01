/** 只消费可见逻辑行。断页改变 segment，不影响全选已加载项目。 */
export interface TreeRow {
  key: string;
  scope: string;
  segment: number;
  parent?: string;
  expanded?: boolean;
}

export interface TreeSelection {
  focus?: string;
  anchor?: string;
  keys: ReadonlySet<string>;
}

export const emptySelection: TreeSelection = { keys: new Set() };

export function reconcileSelection(rows: readonly TreeRow[], state: TreeSelection): TreeSelection {
  if (!state.focus && !state.keys.size && !state.anchor) return state;
  const visible = new Set(rows.map(row => row.key));
  const keys = new Set([...state.keys].filter(key => visible.has(key)));
  const focus = state.focus && visible.has(state.focus) ? state.focus : keys.values().next().value;
  const anchor = state.anchor && visible.has(state.anchor) ? state.anchor : focus;
  return focus === state.focus && anchor === state.anchor && keys.size === state.keys.size
    ? state : { focus, anchor, keys };
}

export function selectTreeRows(
  rows: readonly TreeRow[], state: TreeSelection, key: string,
  mode: "focus" | "single" | "toggle" | "range" | "extend" | "all",
): TreeSelection | "scope" | "partial" | "changed" {
  const index = rows.findIndex(row => row.key === key);
  const target = rows[index];
  if (!target) return "changed";
  if (mode === "focus") return { ...state, focus: key };
  if (mode === "all") return { focus: key, anchor: key, keys: new Set(rows.filter(row => row.scope === target.scope).map(row => row.key)) };
  const additive = mode === "toggle" || mode === "extend";
  if (additive && rows.some(row => state.keys.has(row.key) && row.scope !== target.scope)) return "scope";
  const keys = new Set(additive ? state.keys : []);
  if (mode === "range" || mode === "extend") {
    const anchor = state.anchor ?? state.focus ?? key;
    const from = rows.findIndex(row => row.key === anchor);
    if (from < 0) return "changed";
    for (let i = Math.min(from, index); i <= Math.max(from, index); i++) {
      if (rows[i].scope !== target.scope) return "scope";
      if (rows[i].segment !== target.segment) return "partial";
      keys.add(rows[i].key);
    }
    return { anchor, focus: key, keys };
  }
  if (mode === "toggle" && keys.has(key)) keys.delete(key);
  else keys.add(key);
  return { focus: key, anchor: key, keys };
}

export function orderedTreeKeys(rows: readonly TreeRow[], state: TreeSelection, key: string): string[] {
  return state.keys.has(key) ? [...new Set(rows.filter(row => state.keys.has(row.key)).map(row => row.key))] : [key];
}
