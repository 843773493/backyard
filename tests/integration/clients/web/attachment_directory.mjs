import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { filePreviewEditor, readFilePreviewText, replaceFilePreviewText } from "../../../support/workbench/file-preview.mjs";

function required(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}
const fixture = JSON.parse(required("BOXTEAM_BROWSER_FIXTURE"));
const scope = TestRunContext.fromTestFile("tests/integration/clients/web/test_attachment_directory.py");
const result = { classification: "Integration", modelBoundary: "model_stream", pageErrors: [], settingsFailures: [], viewRestored: false, saved: false, reopened: false };
let page;
let failure;
try {
  const browser = await chromium.launch({ executablePath: required("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), headless: true });
  scope.addCleanup("附件目录 Chromium", () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1800, height: 1100 } });
  scope.addCleanup("附件目录 context", () => context.close());
  page = await context.newPage();
  page.on("pageerror", (error) => result.pageErrors.push(error.message));
  page.on("response", (response) => {
    if (/\/file-tree-(?:settings|shortcuts)$/.test(new URL(response.url()).pathname) && response.status() >= 400) {
      result.settingsFailures.push(response.status());
    }
  });
  // 使用本次真实 Gateway 的本机凭据，不拦截页面请求或伪造工作区状态。
  const target = new URL("/", required("BOXTEAM_BROWSER_BASE_URL"));
  await page.goto(target.href, { waitUntil: "domcontentloaded" });
  const thread = page.locator(`section.boxteam-thread[data-workspace-id="${fixture.workspaceId}"][data-session-id="${fixture.sessionId}"][data-thread-id="${fixture.threadId}"]`);
  const metadata = page.waitForResponse((response) => response.request().method() === "GET"
    && new URL(response.url()).pathname === `/api/v1/sessions/${fixture.sessionId}`
    && response.request().headers()["x-boxteam-workspace-id"] === fixture.workspaceId
    && response.request().headers()["x-boxteam-target-gateway-id"] === fixture.gatewayId);
  await page.goto(target.href, { waitUntil: "domcontentloaded" });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible();
  const sessionEntry = page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`)
    .locator("..").locator(`button[data-session-id="${fixture.sessionId}"]`);
  await expect(sessionEntry).toBeVisible();
  const sessionStarted = performance.now();
  await sessionEntry.dblclick();
  await expect(thread).toBeVisible();
  const response = await metadata;
  assert.equal(response.status(), 200, await response.text());
  const initialized = await response.json();
  assert.equal(response.headers()["x-request-id"], initialized.request_id);
  assert.equal(initialized.data.workspace_id, fixture.workspaceId);
  assert.equal(initialized.data.session_id, fixture.sessionId);
  assert.equal(initialized.data.thread_id, fixture.threadId);
  await thread.locator(`.chat-stream-virtual-shell[data-owner-session-id="${fixture.sessionId}"]`).waitFor({ state: "visible" });
  await expect(thread.locator("footer.composer textarea")).toBeEditable();
  result.sessionOpen = { ms: performance.now() - sessionStarted, requestId: initialized.request_id,
    size: (await response.body()).length, domNodes: await thread.locator("*").count() };
  assert.ok(result.sessionOpen.ms <= 2000, JSON.stringify(result.sessionOpen));
  const card = thread.locator(".message-attachment").filter({ hasText: fixture.attachment.name });
  await card.getByRole("button", { name: `在右侧打开附件：${fixture.attachment.name}`, exact: true }).click();
  const preview = thread.getByRole("region", { name: `附件预览：${fixture.attachment.name}` });
  // section 有显式名称，按可访问角色取得真实附件预览。
  const adding = page.waitForResponse((response) => response.request().method() === "POST"
    && new URL(response.url()).pathname === `/api/v1/sessions/${fixture.sessionId}/file-tree-shortcuts`);
  await preview.getByRole("button", { name: "添加附件目录快捷路径", exact: true }).click();
  const added = await adding;
  assert.equal(added.status(), 200, await added.text());
  const receipt = await added.json();
  assert.equal(added.headers()["x-request-id"], receipt.request_id);
  assert.ok(receipt.data.effective_shortcuts.some((shortcut) => shortcut.path === fixture.directoryUri));
  const owner = await added.request().allHeaders();
  assert.equal(owner["x-boxteam-workspace-id"], fixture.workspaceId);
  assert.equal(owner["x-boxteam-target-gateway-id"], fixture.gatewayId);
  const openResult = async () => {
    await thread.getByRole("tab", { name: "文件", exact: true }).click();
    const tree = thread.getByRole("tree", { name: "工作区文件树", exact: true });
    const shortcut = tree.locator("button.files-tree-quick-main").filter({ hasText: `附件：${fixture.attachment.name}` });
    await shortcut.waitFor({ state: "visible" });
    assert.equal(await shortcut.getAttribute("title"), fixture.directoryUri);
    if (await shortcut.getAttribute("aria-expanded") !== "true") await shortcut.click();
    const derived = tree.getByText("derived", { exact: true }).locator("..");
    if (await derived.locator(".codicon-chevron-down").count() === 0) await derived.click();
    const entry = tree.getByText("result.txt", { exact: true });
    await expect(entry).toBeVisible();
    const read = page.waitForResponse(response => {
      const url = new URL(response.url());
      return response.request().method() === "GET" && url.pathname === "/api/v1/workspace/files/content"
        && url.searchParams.get("path") === fixture.directoryUri + "/derived/result.txt";
    });
    const started = performance.now();
    await entry.click();
    const editor = await filePreviewEditor(page, thread, fixture.directoryUri + "/derived/result.txt");
    await expect.poll(() => readFilePreviewText(editor)).toBe(fixture.content);
    const response = await read;
    const payload = await response.json();
    assert.equal(response.headers()["x-request-id"], payload.request_id);
    assert.equal(payload.data.content, fixture.content);
    result.fileOpen = { ms: performance.now() - started, requestId: payload.request_id,
      size: (await response.body()).length, domNodes: await editor.locator("*").count() };
    assert.ok(result.fileOpen.ms <= 2000, JSON.stringify(result.fileOpen));
    return editor;
  };
  const editor = await openResult();
  await replaceFilePreviewText(page, thread, editor, fixture.edited);
  const saving = page.waitForResponse((response) => response.request().method() === "PUT"
    && new URL(response.url()).pathname === "/api/v1/workspace/files/content");
  await thread.getByRole("button", { name: "保存", exact: true }).click();
  const saved = await saving;
  assert.equal(saved.status(), 200, await saved.text());
  assert.equal((await saved.json()).data.path, fixture.directoryUri + "/derived/result.txt");
  result.saved = true;
  const savedHeaders = await saved.request().allHeaders();
  assert.equal(savedHeaders["x-boxteam-workspace-id"], fixture.workspaceId);
  assert.equal(savedHeaders["x-boxteam-target-gateway-id"], fixture.gatewayId);
  await page.evaluate(() => globalThis.boxteamWorkbenchLifecycle.prepareToClose());
  const restoredRead = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return response.request().method() === "GET" && url.pathname === "/api/v1/workspace/files/content"
      && url.searchParams.get("path") === fixture.directoryUri + "/derived/result.txt";
  });
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(thread).toBeVisible();
  await expect(thread.getByRole("tab", { name: "文件", exact: true })).toHaveAttribute("aria-selected", "true");
  const reopened = await filePreviewEditor(page, thread, fixture.directoryUri + "/derived/result.txt");
  await expect.poll(() => readFilePreviewText(reopened)).toBe(fixture.edited);
  const restored = await restoredRead;
  assert.equal(restored.status(), 200, await restored.text());
  assert.equal((await restored.json()).data.content, fixture.edited);
  result.viewRestored = true;
  result.reopened = true;
  assert.deepEqual(result.pageErrors, []);
  assert.deepEqual(result.settingsFailures, []);
} catch (error) {
  failure = error;
} finally {
  const errors = failure ? [failure] : [];
  try {
    if (page) await page.screenshot({ path: required("BOXTEAM_BROWSER_SCREENSHOT_PATH"), fullPage: true });
    await writeFile(required("BOXTEAM_BROWSER_RESULT_PATH"), JSON.stringify(result, null, 2) + "\n");
  } catch (error) { errors.push(error); }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, "附件目录 Web 验收失败");
}
