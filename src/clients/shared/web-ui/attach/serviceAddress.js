/** 附加页沿打开时选择的 Gateway 连接使用已授权回执的服务版本。 */
export function attachServiceUrl(service, { workspaceId, targetGatewayId, gatewayConnectionId }, {
  pluginId, serviceId, path, socketToken,
}) {
  if (!service || service.workspace_id !== workspaceId || service.gateway_id !== targetGatewayId
      || service.package_id !== "backyard.developer-tools" || service.plugin_id !== pluginId
      || !service.package_version || !service.instance_id || service.service_id !== serviceId) {
    throw new Error("附加回执不兼容：缺少原目标的精确插件服务身份");
  }
  const parts = [service.package_id, service.plugin_id, service.instance_id, service.service_id].map(encodeURIComponent);
  const url = new URL(
    `/api/gateway/service-plugins/${parts[0]}/${parts[1]}/instances/${parts[2]}/services/${parts[3]}/${path}`,
    window.location.origin,
  );
  url.searchParams.set("workspace_id", workspaceId);
  url.searchParams.set("target_gateway_id", targetGatewayId);
  url.searchParams.set("package_version", service.package_version);
  if (socketToken !== undefined) {
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    url.searchParams.set("token", socketToken);
    if (gatewayConnectionId) url.searchParams.set("gateway_connection_id", gatewayConnectionId);
  }
  return url;
}


/** 两种独立附加页均固定原选路，只有入口明确拒绝未转发的请求才能原地刷新一次。 */
export function createAttachGateway({ workspaceId, targetGatewayId, gatewayConnectionId }) {
  let token;
  let pending;
  async function initialize() {
    if (!workspaceId || !targetGatewayId) throw new Error("请从明确 Gateway 和工作区的资源入口打开");
    if (!pending) pending = (async () => {
      const response = await fetch("/api/gateway/auth/local-credential", {
        cache: "no-store", redirect: "error", signal: AbortSignal.timeout(15000),
      });
      if (!response.ok) throw new Error(`获取 Gateway 本地凭据失败: ${response.status}`);
      const value = (await response.json()).data?.token;
      if (typeof value !== "string" || !value) throw new Error("Gateway 本地凭据响应缺少 token");
      token = value;
    })().finally(() => { pending = undefined; });
    await pending;
  }

  async function request(url, init = {}) {
    const used = token;
    const send = () => fetch(url, { ...init, redirect: "error", headers: {
      ...init.headers, "X-Local-Token": token, "X-Backyard-Workspace-Id": workspaceId,
      "X-Backyard-Target-Gateway-Id": targetGatewayId,
      ...(gatewayConnectionId ? { "X-Backyard-Gateway-Connection-Id": gatewayConnectionId } : {}),
    } });
    const response = await send();
    const id = response.headers.get("X-Request-ID");
    if (response.status !== 401 || !id || response.headers.get("X-Backyard-Local-Auth-Rejected") !== id) return response;
    await response.body?.cancel();
    if (used === token) await initialize();
    init.signal?.throwIfAborted();
    return send();
  }
  return { initialize, request, get token() { return token; } };
}

/** 同一页面只续接已确认的运行。插件重装、运行替换后需从资源入口重新打开。 */
export function bindAttachRun(kind) {
  let identity;
  return ({ resource, service }) => {
    if (resource.status !== "running" || resource.reconciliation_status !== "verified") {
      throw new Error("原运行已停止或尚未通过身份核实，请刷新资源状态");
    }
    const metadata = resource.metadata;
    if (!service?.instance_id || !service.package_version ||
        (kind === "terminal" && (!Number.isInteger(metadata.os_pid) || metadata.os_pid <= 0))) {
      throw new Error("附加回执缺少原服务或进程身份");
    }
    const current = [resource.resource_id, resource.workspace_id, service.instance_id, service.package_version,
      ...(kind === "terminal" ? [metadata.os_pid, metadata.process_session_id] : [metadata.runtime_generation])];
    if (identity && identity.some((value, index) => value !== current[index])) {
      throw new Error("原运行身份已变化，已停止附加，请从资源入口重新打开");
    }
    identity = current;
  };
}
