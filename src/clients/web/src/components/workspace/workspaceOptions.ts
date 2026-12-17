type Workspace = { name: string; workspace_id: string; gateway_id?: string };

// 同名时用短 ID，尾号相同则展示完整 ID。同一工作区来自多个 Gateway 时保留来源。
export function workspaceLabels(items: readonly Workspace[]) {
  const counts = (key: (item: Workspace) => string) => {
    const values = new Map<string, number>();
    for (const item of items) values.set(key(item), (values.get(key(item)) ?? 0) + 1);
    return (item: Workspace) => (values.get(key(item)) ?? 0) > 1;
  };
  const duplicate = counts(item => item.name);
  const collision = counts(item => item.workspace_id.slice(-8));
  const shared = counts(item => item.workspace_id);
  return (item: Workspace) => {
    if (!duplicate(item)) return item.name;
    const id = collision(item) ? item.workspace_id : item.workspace_id.slice(-8);
    return [item.name, id, shared(item) && item.gateway_id].filter(Boolean).join(" · ");
  };
}
