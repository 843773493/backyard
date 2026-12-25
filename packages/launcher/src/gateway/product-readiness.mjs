import { setTimeout as delay } from "node:timers/promises";

export async function verifyInstalledWorkspace(url) {
  const signal = AbortSignal.timeout(120_000);
  async function json(route, headers, startingWorkspace) {
    for (;;) {
      const response = await fetch(new URL(route, url), { headers, signal });
      const result = await response.json();
      const requestId = response.headers.get("X-Request-ID");
      if (startingWorkspace && response.status === 503 && result.detail?.code === "workspace_starting" &&
          result.detail.gateway_id === startingWorkspace.gateway_id &&
          result.detail.workspace_id === startingWorkspace.workspace_id) {
        // 安装验收先取得登记。真实 Backend 挂载完成后再校验业务首读。
        await delay(500, undefined, { signal });
        continue;
      }
      if (!response.ok || !result.data || !requestId || result.request_id !== requestId) {
        throw new Error(`工作台初始化检查失败: ${route} HTTP ${response.status}`);
      }
      return { data: result.data, requestId };
    }
  }
  const health = await json("/api/gateway/health");
  const { data: credential } = await json("/api/gateway/auth/local-credential", { "Sec-Fetch-Site": "same-origin" });
  const headers = { "X-Local-Token": credential.token };
  // 工作区目录可先返回登记，目标就绪由实际业务请求确认。
  const { data: catalog } = await json("/api/gateway/workspaces?check_health=false", headers);
  const selected = health.data.active_workspace;
  const active = catalog.items?.find((item) => item.workspace_id === selected?.workspace_id && item.gateway_id === selected?.gateway_id);
  if (!active?.workspace_id) throw new Error("实际 Gateway 没有可用工作区");
  const workspaceHeaders = { ...headers,
    "X-Backyard-Workspace-Id": active.workspace_id, "X-Backyard-Target-Gateway-Id": active.gateway_id };
  const workspace = await json("/api/v1/workspace", workspaceHeaders, active);
  // 只从原目录 owner 读一条，避免镜像掩盖数据库读取问题，也不触发历史正文升级。
  const sessions = await json("/api/v1/session-catalog/roots?limit=1", { ...workspaceHeaders, "Cache-Control": "no-cache" });
  if (!Array.isArray(sessions.data.items) || sessions.data.sync?.source !== "authoritative" ||
      sessions.data.sync.workspace_id !== active.workspace_id ||
      sessions.data.sync?.gateway_id !== active.gateway_id) {
    throw new Error("实际会话目录应答身份与 Gateway 路由不一致");
  }
  const page = await fetch(new URL("/", url), { signal });
  if (!page.ok || !(await page.text()).includes('id="workbench"')) {
    throw new Error(`Gateway 未提供内置工作台: HTTP ${page.status}`);
  }
  if (workspace.data.workspace_id !== active.workspace_id) {
    throw new Error("实际工作区应答身份与 Gateway 路由不一致");
  }
  return { gateway: health.data, workspace: workspace.data, workspaceId: active.workspace_id, requestId: workspace.requestId };
}
