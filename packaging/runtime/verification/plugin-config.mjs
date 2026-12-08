import { randomUUID } from "node:crypto";
import { parse } from "jsonc-parser";

export async function setDeveloperPluginBinding(requestJson, { gatewayId, workspaceId, pluginId, packageVersion, enabled }) {
  const headers = { "X-BoxTeam-Workspace-Id": workspaceId };
  const sourceKey = "workspace_root_mutable_override";
  const sourcePath = `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/config/sources/${sourceKey}`;
  const { data: document } = await requestJson(sourcePath, { headers });
  const errors = [];
  const config = parse(document.jsonc, errors, { allowTrailingComma: true });
  if (errors.length || !config?.settings?.workspace) {
    throw new Error(`工作区插件配置 JSONC 无效: ${JSON.stringify(errors)}`);
  }
  const runtime = (config.settings.workspace.plugins ??= {}).runtime ??= {};
  const packageId = "boxteam.developer-tools";
  runtime.entries = (runtime.entries ?? []).filter(
    (entry) => entry.package_id !== packageId || entry.plugin_id !== pluginId,
  );
  if (enabled) {
    runtime.entries.push({ package_id: packageId, package_version: packageVersion, plugin_id: pluginId, enabled: true });
  }
  const { data } = await requestJson(sourcePath, {
    method: "PUT",
    headers,
    body: JSON.stringify({
      gateway_id: gatewayId,
      workspace_id: workspaceId,
      source_key: sourceKey,
      jsonc: `${JSON.stringify(config, null, 2)}\n`,
      base_file_digest: document.file_digest,
      base_layer_revision: document.layer_revision,
      base_layer_digest: document.layer_digest,
      expected_active_revision: document.active_revision,
      expected_active_digest: document.active_digest,
      idempotency_key: randomUUID(),
    }),
  });
  if (data?.edit?.state !== "active") {
    throw new Error(`插件 ${pluginId} 配置未生效: ${JSON.stringify(data?.edit)}`);
  }
}
