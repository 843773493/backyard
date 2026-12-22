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
