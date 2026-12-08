export async function verifyInstalledWorkspace(url) {
  const signal = AbortSignal.timeout(120_000);
  async function json(route, headers) {
    const response = await fetch(new URL(route, url), { headers, signal });
    const result = await response.json();
    const requestId = response.headers.get("X-Request-ID");
    if (!response.ok || !result.data || !requestId || result.request_id !== requestId) {
      throw new Error(`工作台初始化检查失败: ${route} HTTP ${response.status}`);
    }
    return { data: result.data, requestId };
  }
  const health = await json("/api/gateway/health");
  const { data: credential } = await json("/api/gateway/auth/local-credential", { "Sec-Fetch-Site": "same-origin" });
  const headers = { "X-Local-Token": credential.token };
  const { data: catalog } = await json("/api/gateway/workspaces", headers);
  const active = catalog.items?.find((item) => item.workspace_id === health.data.active_workspace?.workspace_id);
  if (!active?.workspace_id) throw new Error("实际 Gateway 没有可用工作区");
  const workspace = await json("/api/v1/workspace", { ...headers, "X-BoxTeam-Workspace-Id": active.workspace_id });
  const page = await fetch(new URL("/", url), { signal });
  if (!page.ok || !(await page.text()).includes('id="workbench"')) {
    throw new Error(`Gateway 未提供内置工作台: HTTP ${page.status}`);
  }
  if (workspace.data.workspace_id !== active.workspace_id) {
    throw new Error("实际工作区应答身份与 Gateway 路由不一致");
  }
  return { gateway: health.data, workspace: workspace.data, workspaceId: active.workspace_id, requestId: workspace.requestId };
}
