import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";

const baseUrl = process.env.BOXTEAM_BROWSER_BASE_URL;
const artifacts = process.env.BOXTEAM_BROWSER_ARTIFACTS;
if (!baseUrl || !artifacts) throw new Error("日志诊断验收缺少目标或产物目录");
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
const errors = [];
let executionError;
let page;
try {
  page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded" });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  const initialization = await page.evaluate(async () => {
    const token = (await (await fetch("/api/gateway/auth/local-credential")).json()).data.token;
    const observed = [];
    for (const route of ["/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"]) {
      const response = await fetch(route, { headers: { "X-Local-Token": token } });
      const payload = await response.json();
      if (!response.ok || !payload.request_id || response.headers.get("X-Request-ID") !== payload.request_id) {
        throw new Error(`页面初始化失败 ${route}: ${JSON.stringify(payload)}`);
      }
      observed.push({ route, request_id: payload.request_id, data: payload.data });
    }
    return observed;
  });
  const applied = JSON.parse(await readFile(path.join(artifacts, "runtime-logging-reload.json"), "utf8"));
  await page.keyboard.press("F1");
  const quick = page.locator(".quick-input-widget:visible");
  await quick.locator("input").first().fill(">日志与诊断");
  const [response] = await Promise.all([
    page.waitForResponse((item) => new URL(item.url()).pathname === "/api/gateway/diagnostics"),
    quick.getByText("日志与诊断", { exact: true }).click(),
  ]);
  const diagnostics = (await response.json()).data;
  assert.equal(response.status(), 200);
  const byInstance = (items) => Object.fromEntries(items.map((item) => [item.state.runtime_instance_id, item]));
  assert.equal(diagnostics.processes.length, applied.at(-1).diagnostics.length);
  assert.deepEqual(byInstance(diagnostics.processes), byInstance(applied.at(-1).diagnostics));
  const backends = diagnostics.processes.filter((process) => process.service === "backend");
  if (backends.length !== 1 || backends[0].workspace_ids.length !== 2) throw new Error("共享 Backend 未按实例去重");
  const panel = page.getByTestId("gateway-diagnostics-panel").locator(".gateway-diagnostics-runtime").filter({
    has: page.locator("summary", { hasText: "进程日志设置" }),
  });
  await panel.waitFor({ state: "visible" });
  await panel.locator("summary").click();
  for (const process of diagnostics.processes) {
    const state = process.state;
    const row = panel.locator(":scope > div").filter({ hasText: state.runtime_instance_id });
    await expect(row).toContainText(`PID ${state.pid}`);
    await expect(row).toContainText(state.applied_revision);
    if (state.log_sink) {
      await expect(row).toContainText(`所有者：${state.log_sink.owner_id}`);
      await expect(row).toContainText(`文件身份：${state.log_sink.device}:${state.log_sink.inode}`);
    } else {
      await expect(row).toContainText("stdout-only：由启动环境接收输出");
    }
  }
  const text = await panel.innerText();
  await page.screenshot({ path: path.join(artifacts, "runtime-logging-diagnostics.png"), fullPage: true });
  await writeFile(path.join(artifacts, "runtime-logging-diagnostics-web.json"), JSON.stringify({ initialization, diagnostics, text, errors }, null, 2));
  if (errors.length) throw new Error(`页面错误：${errors.join("\n")}`);
} catch (error) {
  executionError = error;
  if (page) {
    await writeFile(path.join(artifacts, "runtime-logging-web-failure.json"), JSON.stringify({
      error: error.stack ?? String(error), pageErrors: errors,
    }, null, 2));
  }
  throw error;
} finally {
  try {
    await browser.close();
  } catch (cleanupError) {
    if (executionError) throw new AggregateError([executionError, cleanupError], "日志诊断验收与浏览器清理均失败");
    throw cleanupError;
  }
}
