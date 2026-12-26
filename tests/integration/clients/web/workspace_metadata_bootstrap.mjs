// Integration：实际产品页面通过 Gateway 初始化；没有请求拦截或元数据替身。
import { writeFile } from "node:fs/promises";
import { applyEdits, modify } from "jsonc-parser";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { filePreviewEditor, readFilePreviewText, replaceFilePreviewText } from "../../../support/workbench/file-preview.mjs";
import { editSettingsFile, openSettingsFile } from "../../../support/workbench/settings.mjs";
import { observeNativeOutput, verifyNativeOutput } from "./native_output.mjs";

function required(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}
function check(value, message) {
  if (!value) throw new Error(message);
}
const fixture = JSON.parse(required("BACKYARD_BROWSER_FIXTURE"));
const result = { classification: "Integration", provider_boundary: "model_stream 精确回放，无模型调用",
  route_stubs: [], page_errors: [], console_errors: [], network: [], metadata: null,
  workspace_navigation_visible: false, settings_reload_rounds: [] };
const runContext = TestRunContext.fromTestFile("tests/integration/clients/web/test_workspace_metadata_bootstrap.py");
let page;
let executionError;
const pendingRequests = new Map();

const command = id => page.evaluate(async id => {
  await globalThis.workbench.commands.executeCommand(id);
}, id);

async function verifyUserSettingsReload() {
  const openUserSettings = () => openSettingsFile({ page, command }, "workbench.action.openSettingsJson");
  // 使用原版设置编辑器及保存链路；直接刷新，不预先 flush 或改写 IndexedDB。
  for (const fontSize of [16, 19, 17]) {
    const round = { fontSize, phase: "editing" };
    result.settings_reload_rounds.push(round);
    const dialog = await openUserSettings();
    const settings = { "editor.fontSize": fontSize };
    await editSettingsFile(page, dialog, settings);
    const expectedText = JSON.stringify(settings, null, 2);
    await command("workbench.action.files.save");
    round.phase = "reloading";
    await page.reload({ waitUntil: "domcontentloaded" });
    const reopened = await openUserSettings();
    await expect.poll(async () => (await readFilePreviewText(reopened.locator(".monaco-editor"))).trimEnd()).toBe(expectedText);
    const line = reopened.locator(".view-line").first();
    await expect.poll(async () => {
      round.restoredFontSize = await line.evaluate(element => element.ownerDocument.defaultView
        .getComputedStyle(element).getPropertyValue("font-size"));
      return round.restoredFontSize;
    }).toBe(`${fontSize}px`);
    round.phase = "restored";
  }
}

async function verifyThemeBackgroundWarning() {
  const missingAsset = "0".repeat(64);
  const missingUrl = new URL(`/api/gateway/ui-assets/${missingAsset}`, required("BACKYARD_BROWSER_BASE_URL")).href;
  await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand("workbench.action.openSettingsJson"); });
  const editor = page.locator('.editor-group-container.active .monaco-editor:visible').last();
  await editor.locator('.view-lines').click();
  await page.keyboard.press('ControlOrMeta+A');
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await page.keyboard.press('ControlOrMeta+C');
  const original = await page.evaluate(() => navigator.clipboard.readText());
  const edited = applyEdits(original, modify(original, ['backyard.appearance', 'overrides', 'background'], { image: missingUrl }, {}));
  await page.evaluate(value => navigator.clipboard.writeText(value), edited);
  await page.keyboard.press('ControlOrMeta+V');
  const missingReady = page.waitForResponse(response => response.url() === missingUrl && response.request().method() === "GET");
  await page.keyboard.press('ControlOrMeta+S');
  const response = await missingReady;
  const payload = await response.json();
  check(response.status() === 404, `缺失背景图片没有返回真实 404: ${JSON.stringify(payload)}`);
  check(payload.request_id && response.headers()["x-request-id"] === payload.request_id, "背景图片 404 缺少原请求身份");
  check(payload.detail === `'Gateway UI 资源不存在: ${missingAsset}'`, "背景图片错误不属于指定资源");
  const warning = `背景图加载失败，已清除展示图片，配置仍保留：背景图片加载失败: ${missingUrl}`;
  const toast = page.locator(".notifications-toasts").getByText(warning, { exact: true });
  await expect(toast).toBeVisible();
  const hosts = page.locator(".backyard-react-surface");
  check(await hosts.count() >= 2, "主题验收必须同时存在导航和会话宿主");
  await expect.poll(() => hosts.evaluateAll(nodes => nodes.every(node => getComputedStyle(node).getPropertyValue("--bkyd-background-image") === "none"))).toBe(true);
  result.theme_background_warning = { request_id: payload.request_id, asset_id: missingAsset, url: missingUrl,
    http_status: response.status(), notification: await toast.innerText(), hosts: await hosts.count() };
  await editor.locator('.view-lines').click();
  await page.keyboard.press('ControlOrMeta+A');
  await page.evaluate(value => navigator.clipboard.writeText(value), original);
  await page.keyboard.press('ControlOrMeta+V');
  await page.keyboard.press('ControlOrMeta+S');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${fixture.workspaceId}"][data-session-id="${fixture.nativeDirectory.sessionId}"][data-thread-id="${fixture.nativeDirectory.threadId}"]`);
  await expect(thread.getByTestId("composer-input")).toBeVisible();
}

async function verifyShutdownLogPersistence() {
  // 显式合成生命周期事件，让同一文档存活到延迟日志提交；上面的真实刷新仍独立验收。
  const readLogs = () => page.evaluate(async () => {
    const database = await new Promise((resolve, reject) => {
      const request = indexedDB.open("vscode-web-db");
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      request.onupgradeneeded = () => request.transaction.abort();
    });
    try {
      return await new Promise((resolve, reject) => {
        const entries = [];
        const transaction = database.transaction("vscode-logs-store", "readonly");
        const cursor = transaction.objectStore("vscode-logs-store").openCursor();
        cursor.onsuccess = () => {
          if (!cursor.result) return;
          if (String(cursor.result.key).endsWith("/window.log")) entries.push({
            key: String(cursor.result.key), text: new TextDecoder().decode(cursor.result.value),
          });
          cursor.result.continue();
        };
        transaction.oncomplete = () => resolve(entries);
        transaction.onerror = () => reject(transaction.error);
        transaction.onabort = () => reject(transaction.error);
      });
    } finally {
      database.close();
    }
  });
  const marker = "[lifecycle] onBeforeUnload triggered and handled with veto support";
  const count = entries => entries.reduce((sum, entry) => sum + entry.text.split(marker).length - 1, 0);
  const before = count(await readLogs());
  result.controlled_shutdown = { boundary: "synthetic beforeunload/pagehide, real IndexedDB", before };
  await page.evaluate(() => {
    window.dispatchEvent(new Event("beforeunload"));
    window.dispatchEvent(new PageTransitionEvent("pagehide"));
  });
  await expect.poll(async () => {
    const logs = await readLogs();
    result.controlled_shutdown.after = count(logs);
    result.controlled_shutdown.keys = logs.map(entry => entry.key);
    return result.controlled_shutdown.after;
  }, { timeout: 5000 }).toBeGreaterThan(before);
  const storageErrors = result.console_errors.filter(({ text }) => /IndexedDB|database.*closed/i.test(text));
  check(storageErrors.length === 0, `关闭期间存储异常: ${JSON.stringify(storageErrors)}`);
}

try {
  const browser = await chromium.launch({
    executablePath: required("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), headless: true,
  });
  runContext.addCleanup("元数据 Chromium", () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
  runContext.addCleanup("元数据 context", () => context.close());
  page = await context.newPage();
  const outputLogs = observeNativeOutput(page);
  page.on("pageerror", (error) => result.page_errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") result.console_errors.push({ text: message.text(), location: message.location() });
  });
  page.on("request", request => pendingRequests.set(request, { url: request.url(), startedAt: Date.now() }));
  page.on("requestfinished", request => pendingRequests.delete(request));
  page.on("requestfailed", (request) => {
    pendingRequests.delete(request);
    result.network.push({ url: request.url(), method: request.method(), failure: request.failure(), timing: request.timing() });
  });
  page.on("response", (response) => {
    if (new URL(response.url()).pathname.startsWith("/api/") || response.status() >= 400) result.network.push({
      url: response.url(), status: response.status(), timing: response.request().timing(),
    });
  });
  const bootstrapPath = `/api/v1/sessions/${fixture.nativeDirectory.sessionId}/bootstrap`;
  const [response] = await Promise.all([
    page.waitForResponse((response) => response.request().method() === "GET"
      && new URL(response.url()).pathname === bootstrapPath, { timeout: 30_000 }),
    (async () => {
      await page.goto(new URL("/", required("BACKYARD_BROWSER_BASE_URL")).href, { waitUntil: "domcontentloaded", timeout: 30_000 });
      await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
      await page.locator(`button[data-session-id="${fixture.nativeDirectory.sessionId}"]`).dblclick();
    })(),
  ]);
  const payload = await response.json();
  check(response.status() === 200, `产品初始化元数据失败 ${response.status()}: ${JSON.stringify(payload)}`);
  check(response.headers()["x-request-id"] === payload.request_id, "产品初始化元数据 request_id 不一致");
  const session = payload.data.session;
  check(session.workspace_id === fixture.workspaceId && session.session_id === fixture.nativeDirectory.sessionId
    && payload.data.thread_id === fixture.nativeDirectory.threadId, "页面初始化取得了其他会话或工作区的元数据");
  const metadataHeaders = await response.request().allHeaders();
  check(metadataHeaders["x-backyard-workspace-id"] === fixture.workspaceId
    && metadataHeaders["x-backyard-target-gateway-id"] === fixture.gatewayId, "页面初始化请求归属错误");
  check(!Object.hasOwn(session, "root_path"), "会话元数据仍包含工作区原生根路径");
  result.metadata = payload;
  await verifyNativeOutput(page, fixture, result, outputLogs);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closePanel"));
  const workspace = page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`);
  await workspace.waitFor({ state: "visible", timeout: 30_000 });
  result.workspace_navigation_visible = true;
  const native = fixture.nativeDirectory;
  check(native, "缺少未注册目录验收输入");
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${fixture.workspaceId}"][data-session-id="${native.sessionId}"][data-thread-id="${native.threadId}"]`);
  await expect(thread).toBeVisible();
  const toggle = thread.getByRole("button", { name: "切换会话资源", exact: true });
  if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
  await thread.getByRole("tab", { name: "文件", exact: true }).click();
  const tree = thread.getByRole("tree", { name: "工作区文件树", exact: true });
  const shortcut = tree.locator("button.files-tree-favorite-main").filter({ hasText: "未注册目录" });
  await shortcut.waitFor({ state: "visible", timeout: 30_000 });
  check(await shortcut.getAttribute("data-file-uri") === native.rootUri, "快捷目录未保存URI");
  if (await shortcut.getAttribute("aria-expanded") !== "true") await shortcut.click();
  const file = tree.locator("button.files-tree-item").filter({
    has: page.locator(".file-label").getByText(native.fileName, { exact: true }),
  });
  const fileUri = await file.getAttribute("data-file-uri");
  check(fileUri?.startsWith(native.rootUri + "/"), "文件行所属的快捷目录不正确");
  await file.click();
  const editor = await filePreviewEditor(page, thread, fileUri);
  await expect.poll(() => readFilePreviewText(editor)).toBe(native.content);
  await thread.locator(".native-thread-layout > .layout-sash").press("Home");
  const divider = thread.locator(".has-shared-preview > .layout-sash");
  const treeWidth = () => thread.locator(".has-shared-preview > .thread-resource-panel").evaluate(node => node.clientWidth);
  await expect(divider).toBeVisible();
  const defaultWidth = await treeWidth();
  await divider.press("ArrowLeft");
  await expect.poll(treeWidth).toBe(defaultWidth + 20);
  await replaceFilePreviewText(page, thread, editor, native.edited);
  const saved = page.waitForResponse((response) => response.request().method() === "PUT"
    && new URL(response.url()).pathname === "/api/v1/workspace/files/content");
  await thread.getByRole("button", { name: "保存", exact: true }).click();
  const savedResponse = await saved;
  check(savedResponse.status() === 200, `原生目录编辑失败: ${await savedResponse.text()}`);
  const savedBody = await savedResponse.json();
  check(savedBody.data.path.startsWith(native.rootUri + "/"), "编辑响应丢失原生目录URI");
  await expect.poll(() => readFilePreviewText(editor)).toBe(native.edited);
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  await page.reload({ waitUntil: "domcontentloaded" });
  const reopened = await filePreviewEditor(page, thread, fileUri);
  await expect.poll(() => readFilePreviewText(reopened)).toBe(native.edited);
  await expect(divider).toBeVisible();
  await expect.poll(treeWidth).toBe(defaultWidth + 20);
  result.native_directory_reopened = true;
  await verifyUserSettingsReload();
  await command("workbench.action.closeModalEditor");
  await expect(page.getByRole("dialog", { name: /settings\.json$/ })).not.toBeVisible();
  const afterSettings = await filePreviewEditor(page, thread, fileUri);
  await expect.poll(() => readFilePreviewText(afterSettings)).toBe(native.edited);
  await verifyThemeBackgroundWarning();
  await verifyShutdownLogPersistence();
  check(result.page_errors.length === 0, `页面异常: ${result.page_errors.join("; ")}`);
  const storageErrors = result.console_errors.filter(({ text }) => /IndexedDB|database.*closed/i.test(text));
  check(storageErrors.length === 0, `刷新期间存储异常: ${JSON.stringify(storageErrors)}`);
} catch (error) {
  executionError = error;
  result.error = String(error);
  result.pending_requests = [...pendingRequests.values()];
  throw error;
} finally {
  const failures = [];
  result.pending_requests ??= [...pendingRequests.values()];
  if (page) {
    try { result.page_text = await page.locator("body").innerText({ timeout: 5000 }); }
    catch (error) { failures.push(error); }
    try { await page.screenshot({ path: required("BACKYARD_BROWSER_SCREENSHOT_PATH"), fullPage: true, timeout: 5000 }); }
    catch (error) { failures.push(error); }
  }
  try { await runContext.close(); }
  catch (error) { failures.push(error); }
  result.diagnostic_errors = failures.map(String);
  try { await writeFile(required("BACKYARD_BROWSER_RESULT_PATH"), JSON.stringify(result, null, 2) + "\n"); }
  catch (error) { failures.push(error); }
  if (failures.length) throw new AggregateError(executionError ? [executionError, ...failures] : failures,
    "元数据页面执行、诊断或清理失败");
}
