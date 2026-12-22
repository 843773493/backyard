import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";

import { installPlugin } from "../../../tests/support/plugin_package.mjs";
import { setDeveloperPluginBinding } from "./plugin-config.mjs";

export async function verifyBrowserResource(requestJson, { gatewayId, workspaceId, packagePath, url }) {
  const packageDigest = createHash("sha256").update(await readFile(packagePath)).digest("hex");
  const installation = await installPlugin(
    async (pathname, options) => (await requestJson(pathname, {
      ...options,
      body: JSON.stringify(options.body),
    })).data,
    { gateway_id: gatewayId, path: packagePath, expected_digest: packageDigest },
  );
  // 默认工作区的模板导入由原配置 owner 异步完成；结清后再冻结来源 CAS 基线。
  const configurationDeadline = performance.now() + 30_000;
  while (true) {
    const status = (await requestJson("/api/gateway/service-plugins/status", {
      method: "POST", body: JSON.stringify({ gateway_id: gatewayId }),
    })).data;
    const configuration = status.workspace_configurations.find((item) => item.workspace_id === workspaceId);
    if (configuration?.state === "ready") break;
    if (configuration?.state === "failed") {
      throw new Error(`工作区插件初始配置失败: ${JSON.stringify(configuration)}`);
    }
    if (performance.now() >= configurationDeadline) throw new Error("工作区插件初始配置未在期限内就绪");
    await delay(100);
  }
  const packageVersion = installation.artifact.package_version;
  await setDeveloperPluginBinding(requestJson, { gatewayId, workspaceId, pluginId: "browser", packageVersion, enabled: true });

  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    const status = (await requestJson("/api/gateway/service-plugins/status", {
      method: "POST",
      body: JSON.stringify({ gateway_id: gatewayId }),
    })).data;
    const browser = status.plugins?.find((item) =>
      item.binding?.package_id === "backyard.developer-tools"
      && item.binding?.plugin_id === "browser"
      && item.binding?.package_version === packageVersion
      && item.binding?.workspace_id === workspaceId,
    );
    if (browser?.state === "ready" && browser.instance?.package_version === packageVersion) break;
    if (browser?.state === "failed") {
      throw new Error(`Browser 插件启动失败: ${JSON.stringify(browser)}`);
    }
    await delay(100);
  }
  if (Date.now() >= deadline) throw new Error("Browser 插件未在期限内就绪");

  const headers = { "X-Backyard-Workspace-Id": workspaceId };
  const session = (await requestJson("/api/v1/sessions", {
    method: "POST",
    headers,
    body: JSON.stringify({ title: "Packaged Browser Smoke" }),
  })).data;
  const resource = (await requestJson("/api/v1/resources/browsers", {
    method: "POST",
    headers,
    body: JSON.stringify({ session_id: session.session_id, thread_id: session.initial_thread_selection.thread_id,
      retention_scope: "workspace", url }),
  })).data;
  if (resource.status !== "running" || !resource.metadata?.page_id) {
    throw new Error(`安装版 Gateway 未通过 Browser 产品入口启动页面: ${JSON.stringify(resource)}`);
  }
  return { resource_id: resource.resource_id, page_id: resource.metadata.page_id, packageVersion };
}
