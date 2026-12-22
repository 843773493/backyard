import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { observeRealtime } from "../../../support/workbench/realtime.mjs";

const input = JSON.parse(process.env.BACKYARD_COMPACTION_CATALOG_FIXTURE ?? "null");
assert(input?.phase && input.baseUrl && input.gatewayId && input.workspaceId && input.resultPath,
  "必须显式提供压缩策略目录 Workbench 验收输入与正式产物路径");
const owner = { gatewayId: input.gatewayId, workspaceId: input.workspaceId };
const ownerHeaders = {
  "X-Backyard-Target-Gateway-Id": owner.gatewayId,
  "X-Backyard-Workspace-Id": owner.workspaceId,
  "Content-Type": "application/json",
};
const result = { phase: "launch", scenario: input.phase, pageErrors: [], cleanupErrors: [] };
const contexts = [];
const pages = [];
const realtimeObservers = [];
const realtimeSubscriptions = [];
const realtimeFrames = [];
const configEventPath = "/api/v1/config/events/stream";
const activeConfigSubscriptions = observer => [...observer.active.keys()]
  .filter(request => new URL(request.url).pathname === configEventPath).length;
const closedContexts = new Set();
let browser;
let failure;

const command = (page, id, ...args) => page.evaluate(async ({ id, args }) => {
  await globalThis.workbench.commands.executeCommand(id, ...args);
}, { id, args });

async function api(page, pathname, init = {}, expectedStatus = 200) {
  const value = await page.evaluate(async ({ pathname, init, headers }) => {
    const credential = await fetch("/api/gateway/auth/local-credential");
    if (!credential.ok) throw new Error(`本机认证 ${credential.status}`);
    const token = (await credential.json()).data.token;
    const started = performance.now();
    const response = await fetch(pathname, {
      ...init,
      headers: { ...headers, ...init.headers, "X-Local-Token": token },
    });
    const text = await response.text();
    let body;
    try { body = JSON.parse(text); }
    catch { throw new Error(`${pathname} 返回非 JSON: ${text.slice(0, 200)}`); }
    return {
      status: response.status,
      body,
      requestId: response.headers.get("x-request-id"),
      bytes: new TextEncoder().encode(text).length,
      elapsedMs: performance.now() - started,
    };
  }, { pathname, init, headers: ownerHeaders });
  assert.equal(value.status, expectedStatus, JSON.stringify(value.body));
  assert(value.requestId, `${pathname} 缺少 X-Request-ID`);
  if (value.body.request_id) assert.equal(value.body.request_id, value.requestId);
  return value;
}

async function openWorkbench(page) {
  await page.goto(input.baseUrl, { waitUntil: "domcontentloaded" });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
  await page.waitForFunction(() => typeof globalThis.workbench?.commands?.executeCommand === "function",
    undefined, { timeout: 30_000 });
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}`))
    .toBeVisible({ timeout: 30_000 });
  for (const endpoint of ["/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"])
    await api(page, endpoint);
}

async function createClient(label) {
  const context = await browser.newContext({ viewport: { width: 1_600, height: 1_000 } });
  contexts.push(context);
  const page = await context.newPage();
  pages.push(page);
  page.setDefaultTimeout(20_000);
  page.on("pageerror", error => result.pageErrors.push({ client: label, message: error.message }));
  const observer = observeRealtime(page, {
    subscribe(request) {
      realtimeSubscriptions.push({ client: label, path: new URL(request.url).pathname + new URL(request.url).search,
        transport: request.transport, headers: request.headers });
    },
    data(request, frame) {
      const pathname = new URL(request.url).pathname;
      if (pathname !== configEventPath || frame.type !== "event") return;
      assert.equal(typeof frame.data, "object", "页面 WS 必须直接交付结构化 JSON 事件，不能嵌套 SSE 字符串");
      realtimeFrames.push({ client: label, path: pathname, event: frame.event, id: frame.id, data: frame.data });
    },
  });
  realtimeObservers.push(observer);
  await openWorkbench(page);
  return page;
}

const catalog = page => page.locator(".settings-editor:visible .compaction-policy-catalog");
const statusField = (section, label) => section.locator(".compaction-policy-catalog-status > div")
  .filter({ hasText: label }).locator("dd");

async function openCatalog(page, configured) {
  const started = performance.now();
  await command(page, "backyard.settings.openTarget",
    { gateway_id: owner.gatewayId, name: "本地", connection_kind: "local" },
    { workspace_id: owner.workspaceId, source_key: "workspace_root_mutable_override", source_scope: "workspace" },
    { settingsCategory: "runtime", settingsSection: "context" });
  const section = catalog(page);
  await expect(section).toBeVisible({ timeout: 30_000 });
  await expect(section.getByRole("heading", { name: "压缩策略目录", exact: true })).toBeVisible();
  const fetchButton = section.getByRole("button", { name: "获取最新策略目录", exact: true });
  if (configured) await expect(fetchButton).toBeEnabled();
  else await expect(fetchButton).toBeDisabled();
  return { section, elapsedMs: performance.now() - started };
}

async function fetchCatalog(section, sourceId, revision) {
  await section.getByRole("button", { name: "受信目录来源", exact: true }).click();
  await section.page().getByRole("option", { name: sourceId, exact: true }).click();
  await section.getByRole("button", { name: "获取最新策略目录", exact: true }).click();
  await expect(section).toContainText(`已获取目录修订 ${revision}`, { timeout: 15_000 });
}

async function previewCatalog(section, revision) {
  await section.getByRole("button", { name: "预览匹配", exact: true }).click();
  const preview = section.locator(".compaction-policy-catalog-preview");
  await expect(preview).toBeVisible();
  await expect(preview).toContainText(`修订 ${revision}`);
  return preview;
}

async function adoptPreview(section) {
  await section.getByRole("button", { name: "应用此策略目录", exact: true }).click();
  await expect(statusField(section, "当前来源")).toContainText("已采用目录", { timeout: 15_000 });
}

async function failedFetch(section, sourceId, expected) {
  await section.getByRole("button", { name: "受信目录来源", exact: true }).click();
  await section.page().getByRole("option", { name: sourceId, exact: true }).click();
  await section.getByRole("button", { name: "获取最新策略目录", exact: true }).click();
  const alert = section.getByRole("alert");
  await expect(alert).toContainText(expected, { timeout: 30_000 });
  await expect(section.getByRole("button", { name: "获取最新策略目录", exact: true })).toBeEnabled();
  return await alert.innerText();
}

async function status(page) {
  return (await api(page, "/api/v1/config/compaction/catalog")).body.data;
}

async function observeIdle(page) {
  await new Promise(resolve => setTimeout(resolve, 1_000));
  const requests = [];
  const beforeSubscriptions = realtimeSubscriptions.length;
  const record = request => {
    const url = new URL(request.url());
    if (!["http:", "https:"].includes(url.protocol) || !url.pathname.startsWith("/api/")) return;
    requests.push({ method: request.method(), path: url.pathname, at: new Date().toISOString() });
  };
  page.on("request", record);
  const startedAt = new Date().toISOString();
  await new Promise(resolve => setTimeout(resolve, 5_000));
  const finishedAt = new Date().toISOString();
  page.off("request", record);
  assert.deepEqual(requests, [], "稳定空闲时不得持续产生业务 HTTP 请求");
  const newSubscriptions = realtimeSubscriptions.slice(beforeSubscriptions);
  assert.deepEqual(newSubscriptions, [], "稳定空闲时不得重新订阅业务事件");
  return { startedAt, finishedAt, businessHttpRequests: requests, newSubscriptions };
}

try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  if (input.phase === "offline") {
    result.phase = "offline-workbench";
    const page = await createClient("offline");
    const { section, elapsedMs } = await openCatalog(page, false);
    await expect(section).toContainText("内置策略可用，但未配置受信远端目录，无法获取。");
    await expect(statusField(section, "当前来源")).toContainText("内置策略");
    const current = await status(page);
    assert.equal(current.remote_available, false);
    assert.equal(current.state.source, "builtin");
    result.offline = {
      uiReadyMs: elapsedMs,
      remoteUnavailable: true,
      status: current,
      realtimeSubscriptions: realtimeSubscriptions.filter(item => item.path.startsWith("/api/v1/config/events/stream")),
    };
  } else if (input.phase === "configured") {
    assert.equal(input.sourceIds.length, 4);
    result.phase = "configured-workbench";
    const first = await createClient("A");
    const second = await createClient("B");
    result.contexts = contexts.length;

    result.phase = "status-performance";
    result.statusSamples = [];
    for (let index = 0; index < 21; index++) {
      const sample = await api(first, "/api/v1/config/compaction/catalog");
      result.statusSamples.push({ index, ...sample });
    }

    result.phase = "open-two-catalogs";
    const opened = await Promise.all([openCatalog(first, true), openCatalog(second, true)]);
    const [firstCatalog, secondCatalog] = opened.map(item => item.section);
    result.uiReadyMs = opened.map(item => item.elapsedMs);
    for (const section of [firstCatalog, secondCatalog]) {
      await expect(section).toContainText("工作区显式最晚压缩位置优先于目录建议值。");
      await expect(statusField(section, "显式最晚压缩位置")).toContainText("93%");
      await section.getByRole("button", { name: "受信目录来源", exact: true }).click();
      const popup = section.page().locator(".backyard-search-dropdown:visible");
      await expect(popup.getByRole("option")).toHaveText(input.sourceIds);
      await section.page().keyboard.press("Escape");
      await expect(popup).toBeHidden();
    }
    await expect.poll(() => realtimeObservers.map(activeConfigSubscriptions)).toEqual([1, 1]);
    assert.deepEqual(realtimeSubscriptions.filter(item => item.path.startsWith(`${configEventPath}?`))
      .map(item => item.client).sort(), ["A", "B"], "打开设置应复用该客户端已有配置流");

    result.phase = "fetch-preview-adopt";
    await fetchCatalog(firstCatalog, "matching", input.matchingRevision);
    const preview = await previewCatalog(firstCatalog, input.matchingRevision);
    await expect(preview.locator("tbody tr")).toHaveCount(1);
    await expect(preview.locator("tbody tr")).toContainText(`${input.expectedProviderId} / ${input.expectedModelId}`);
    await expect(preview.locator("tbody tr")).toContainText("72%");
    await expect(preview.locator("tbody tr")).toContainText("88%");
    await expect(preview.locator("tbody tr")).toContainText("93%");
    await expect(preview.locator("tbody tr")).toContainText(/32[,\s]?768/);
    const beforeAdoptEvents = realtimeFrames.length;
    await adoptPreview(firstCatalog);
    await expect(statusField(secondCatalog, "当前来源")).toContainText("已采用目录", { timeout: 15_000 });
    await expect(statusField(secondCatalog, "修订")).toContainText(input.matchingRevision);
    await expect.poll(() => realtimeFrames.slice(beforeAdoptEvents).some(frame => frame.client === "B"
      && frame.event === "config" && frame.data.source === "compaction-policy-catalog"
      && frame.data.changed_paths?.includes("/context/compaction"))).toBe(true);
    const adopted = await status(second);
    assert.equal(adopted.state.source, "catalog");
    assert.equal(adopted.state.revision, input.matchingRevision);
    assert.equal(adopted.explicit_apply_fraction, 0.93);

    result.phase = "no-match-and-errors";
    await fetchCatalog(firstCatalog, "no-match", input.noMatchRevision);
    const noMatch = await previewCatalog(firstCatalog, input.noMatchRevision);
    await expect(noMatch).toContainText("该目录与当前工作区的摘要端点没有可验证匹配。");
    await expect(noMatch.locator("tbody tr")).toHaveCount(0);
    assert.equal((await status(first)).state.revision, input.matchingRevision,
      "仅预览无匹配目录不得替换已采用状态");
    const invalidError = await failedFetch(firstCatalog, "invalid", "压缩策略目录");
    const afterInvalid = await status(first);
    assert.equal(afterInvalid.state.source, "catalog");
    assert.equal(afterInvalid.state.revision, input.matchingRevision);
    const unreachableError = await failedFetch(firstCatalog, "unreachable", "压缩策略目录网络失败");
    const afterUnreachable = await status(first);
    assert.equal(afterUnreachable.state.source, "catalog");
    assert.equal(afterUnreachable.state.revision, input.matchingRevision);
    result.failures = { invalidError, unreachableError, afterInvalid, afterUnreachable };

    result.phase = "restore-and-sync";
    const beforeRestoreEvents = realtimeFrames.length;
    await secondCatalog.getByRole("button", { name: "恢复内置策略", exact: true }).click();
    await expect(statusField(secondCatalog, "当前来源")).toContainText("内置策略", { timeout: 15_000 });
    await expect(statusField(firstCatalog, "当前来源")).toContainText("内置策略", { timeout: 15_000 });
    await expect.poll(() => realtimeFrames.slice(beforeRestoreEvents).some(frame => frame.client === "A"
      && frame.event === "config" && frame.data.source === "compaction-policy-catalog"
      && frame.data.changed_paths?.includes("/context/compaction"))).toBe(true);
    for (const section of [firstCatalog, secondCatalog])
      await expect(statusField(section, "显式最晚压缩位置")).toContainText("93%");

    result.phase = "close-one-client-and-continue";
    await contexts[0].close();
    closedContexts.add(0);
    await fetchCatalog(secondCatalog, "matching", input.matchingRevision);
    await previewCatalog(secondCatalog, input.matchingRevision);
    await adoptPreview(secondCatalog);
    result.finalStatus = await status(second);
    assert.equal(result.finalStatus.state.source, "catalog");
    assert.equal(result.finalStatus.state.revision, input.matchingRevision);
    assert.equal(result.finalStatus.explicit_apply_fraction, 0.93);

    result.phase = "stable-idle";
    result.idle = await observeIdle(second);
    const configEvents = realtimeFrames.filter(frame => frame.event === "config"
      && frame.data.source === "compaction-policy-catalog"
      && frame.data.changed_paths?.includes("/context/compaction"));
    result.realtime = {
      subscriptions: realtimeSubscriptions,
      configEvents,
      structuredConfigEvents: configEvents.length,
      remainingClientActiveSubscriptions: activeConfigSubscriptions(realtimeObservers[1]),
    };
    assert.equal(result.realtime.remainingClientActiveSubscriptions, 1,
      "关闭一端后另一端必须继续持有原配置实时订阅");
  } else {
    throw new Error(`未知压缩策略目录验收阶段: ${input.phase}`);
  }
  assert.deepEqual(result.pageErrors, []);
  result.phase = "complete";
} catch (error) {
  failure = error;
  result.phase = "failed";
  result.error = { name: error?.name, message: error?.message, stack: error?.stack };
  result.activeConfigSubscriptions = realtimeObservers.map(activeConfigSubscriptions);
  result.realtimeSubscriptions = realtimeSubscriptions;
} finally {
  for (const observer of realtimeObservers) observer.dispose();
  for (let index = contexts.length - 1; index >= 0; index--) {
    if (closedContexts.has(index)) continue;
    try { await contexts[index].close(); }
    catch (error) { result.cleanupErrors.push(`context ${index}: ${String(error)}`); }
  }
  if (browser) {
    try { await browser.close(); }
    catch (error) { result.cleanupErrors.push(`browser: ${String(error)}`); }
  }
  await writeFile(input.resultPath, `${JSON.stringify(result, null, 2)}\n`, "utf8");
}

if (failure) throw failure;
assert.deepEqual(result.cleanupErrors, []);
