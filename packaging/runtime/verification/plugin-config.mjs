import { randomUUID } from "node:crypto";
import { parse } from "jsonc-parser";

export async function setDeveloperPluginBinding(requestJson, { gatewayId, workspaceId, pluginId, packageVersion, enabled }) {
  const headers = { "X-Backyard-Workspace-Id": workspaceId };
  const sourceKey = "workspace_root_mutable_override";
  const sourcePath = `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/config/sources/${sourceKey}`;
  const { data: document } = await requestJson(sourcePath, { headers });
  const errors = [];
  const config = parse(document.jsonc, errors, { allowTrailingComma: true });
  if (errors.length || !config?.settings?.workspace) {
    throw new Error(`工作区插件配置 JSONC 无效: ${JSON.stringify(errors)}`);
  }
  const workspace = config.settings.workspace;
  if (pluginId === "browser" && enabled) {
    // Browser 验收需要创建会话。环回占位模型方案满足创建合同，验收不发模型请求。
    const planId = "packaging-smoke";
    (config.profiles ??= {})[planId] = {
      extends: "context:workspace",
      settings: { model_options: {
        endpoint: "http://127.0.0.1:1/v1",
        api_key: "",
        custom_llm_provider: "openai",
        api_mode: { protocol: "chat_completions", model_info: { supports_function_calling: true } },
      } },
    };
    const llm = workspace.llm ??= {};
    (llm.providers ??= {})[planId] = {
      config_ref: `#/profiles/${planId}`,
      models: { default: { model: planId, config_ref: `context:provider/${planId}` } },
    };
    (llm.model_plans ??= {})[planId] = {
      name: "Packaging Smoke",
      primary: { provider_id: planId, model_id: "default" },
    };
    ((workspace.agents ??= {}).default ??= {}).model_plan_id = planId;
  }
  const runtime = (workspace.plugins ??= {}).runtime ??= {};
  const packageId = "backyard.developer-tools";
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
