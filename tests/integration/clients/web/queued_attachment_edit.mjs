import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile, writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { testControl } from "../../../support/e2e_control/browser_client.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const scope = TestRunContext.fromTestFile("tests/integration/clients/web/test_attachment_directory.py");
const screenshotDir = dirname(process.env.BACKYARD_BROWSER_RESULT_PATH);
const bytes = Buffer.from("排队附件原始字节 Ω\n");
const image = await readFile(new URL("../../../fixtures/workspaces/default_test_workspace/assets/test.jpg", import.meta.url));
const attachmentRequests = [];
const result = { pageErrors: [], attachmentRequests, stage: "opening" };
let controllerPage;
let failure;
try {
  const cdpPort = process.env.BACKYARD_BROWSER_CDP_PORT;
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: [`--remote-debugging-port=${cdpPort}`] });
  scope.addCleanup("关闭排队附件 Chromium", () => browser.close());
  const editor = target => target.locator(`section.backyard-thread[data-thread-id="${fixture.threadId}"]`);
  const input = target => editor(target).getByTestId("composer-input");
  const resource = `backyard://${fixture.gatewayId}/workspace/${fixture.workspaceId}/resources/session/${fixture.sessionId}/threads/${fixture.threadId}`;
  const open = async name => {
    const context = await browser.newContext({ viewport: { width: 1200, height: 920 } });
    scope.addCleanup(`关闭排队附件客户端 ${name}`, () => context.close());
    const page = await context.newPage();
    if (name === "receiver") controllerPage = page;
    page.on("pageerror", error => result.pageErrors.push(error.message));
    const url = new URL(process.env.BACKYARD_BROWSER_BASE_URL);
    url.searchParams.set("test-view", name);
    await page.goto(url.href, { waitUntil: "domcontentloaded" });
    await expect(page.locator(`button[data-session-id="${fixture.sessionId}"]`)).toBeVisible({ timeout: 80_000 });
    await page.evaluate(uri => globalThis.workbench.commands.executeCommand("_workbench.open", uri), resource);
    await expect(input(page)).toBeVisible({ timeout: 30_000 });
    return page;
  };
  const [page] = await Promise.all([open("sender"), open("receiver")]);
  const queuePath = `/api/v1/sessions/${fixture.sessionId}/threads/${fixture.threadId}`;
  const contentPath = `/api/v1/sessions/${fixture.sessionId}/attachments/content`;
  const submit = async (target, value, queue = false) => {
    await input(target).fill(value);
    await expect(input(target)).toHaveValue(value);
    const send = editor(target).getByTestId("composer-send");
    if (queue) await send.click({ button: "right" });
    const action = queue ? target.getByRole("menuitem", { name: "排队", exact: true }) : send;
    await expect(action).toBeEnabled();
    const response = target.waitForResponse(entry => entry.request().method() === "POST"
      && new URL(entry.url()).pathname === `${queuePath}/messages`);
    // 原生菜单用 100ms 的 mouseup 闸门防止打开菜单的鼠标事件误触发动作。
    await action.click(queue ? { delay: 150 } : undefined);
    const received = await response;
    assert.equal(received.status(), 200, await received.text());
    return { request: received.request(), receipt: (await received.json()).data };
  };
  result.stage = "upload-and-queue";
  const transferRoot = "/api/v1/workspace/files/transfers";
  const barrier = { operation_id: fixture.queueGate, phase: "model.response_ready" };
  await testControl({ action: "arm", ...barrier });
  scope.addCleanup("释放队列编辑模型屏障", () => testControl({ action: "release", ...barrier }));
  assert.equal((await submit(page, "保持首轮执行")).receipt.disposition, "opened");
  await testControl({ action: "acknowledged", ...barrier });
  const uploadQueueAttachment = async file => {
    const pending = page.waitForResponse(response => response.request().method() === "GET"
      && new URL(response.url()).pathname.startsWith(transferRoot + "/op_")
      && response.request().headers()["x-backyard-attachment-result-key"]);
    await editor(page).locator("input.composer-file-input").setInputFiles(file);
    const response = await pending;
    assert.equal(response.status(), 200, await response.text());
    const result = (await response.json()).data.result;
    assert.equal(result.name, file.name);
    return result;
  };
  const queuedImage = await uploadQueueAttachment({ name: "queued-image.jpg", mimeType: "image/jpeg", buffer: image });
  const queuedFile = await uploadQueueAttachment({ name: "queued-drop.txt", mimeType: "text/plain", buffer: bytes });
  await expect(editor(page).getByRole("img", { name: queuedImage.name })).toBeVisible();
  await expect(editor(page).getByText(queuedFile.name, { exact: true })).toBeVisible();
  const queuedText = "带重复附件排队";
  const secondText = "第二条取回编辑";
  const defaultDraft = "这是接收端保留的默认草稿";
  const messageRoute = `**${queuePath}/messages`;
  // 用真实消息接口提交一个重复引用，后续撤回和编辑都走原界面。
  const repeatReference = route => {
    if (route.request().method() !== "POST") return route.fallback();
    const body = route.request().postDataJSON();
    const refs = body.message.attachments;
    const repeated = refs.find(ref => ref.file_id === queuedFile.file_id);
    assert.ok(repeated);
    return route.continue({ postData: { ...body, message: { ...body.message, attachments: [...refs, repeated] } } });
  };
  await page.route(messageRoute, repeatReference);
  try {
    assert.equal((await submit(page, queuedText, true)).receipt.disposition, "queued");
  } finally {
    await page.unroute(messageRoute, repeatReference);
  }
  await expect(input(page)).toHaveValue("");
  assert.equal((await submit(page, secondText, true)).receipt.disposition, "queued");
  const row = (target, text = queuedText) => editor(target).getByRole("listitem").filter({ hasText: text });
  const observingQueue = editor(controllerPage).locator('[data-status-section="queue"]');
  await expect(observingQueue).toHaveAttribute("aria-expanded", "false");
  await observingQueue.click();
  for (const target of [page, controllerPage]) {
    await expect(row(target)).toBeVisible();
    await expect(row(target, secondText)).toBeVisible();
  }
  result.stage = "withdraw-and-preview";
  controllerPage.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.startsWith(transferRoot) || url.pathname.startsWith(`${queuePath}/attachments`)
      || url.pathname.startsWith(`/api/v1/sessions/${fixture.sessionId}/attachments/`)) {
      attachmentRequests.push({ method: request.method(), path: url.pathname, fileId: url.searchParams.get("file_id"),
        variant: url.searchParams.get("variant") });
    }
  });
  await input(controllerPage).fill(defaultDraft);
  await input(controllerPage).evaluate(node => node.setSelectionRange(3, 3));
  const withdrawRoute = url => url.pathname === `${queuePath}/pending-requests/withdraw`
    && url.searchParams.get("for_edit") === "true";
  let releaseFirst;
  const held = new Promise(resolve => { releaseFirst = resolve; });
  let markFirst;
  const firstStarted = new Promise(resolve => { markFirst = resolve; });
  const withdrawals = [];
  const holdFirst = async route => {
    withdrawals.push(route.request().postDataJSON().message_ids[0]);
    if (withdrawals.length === 1) { markFirst(); await held; }
    await route.continue();
  };
  await controllerPage.route(withdrawRoute, holdFirst);
  const take = async text => {
    await row(controllerPage, text).getByRole("button", { name: "更多操作", exact: true }).click();
    await controllerPage.getByRole("menuitem", { name: "编辑消息", exact: true }).click({ delay: 150 });
  };
  try {
    await take(queuedText);
    await firstStarted;
    await take(secondText);
    assert.equal(withdrawals.length, 1);
  } finally {
    releaseFirst();
  }
  await expect(input(controllerPage)).toHaveValue(secondText);
  assert.equal(withdrawals.length, 2);
  await controllerPage.unroute(withdrawRoute, holdFirst);
  await input(controllerPage).press("ArrowUp");
  await expect(input(controllerPage)).toHaveValue(queuedText);
  await input(controllerPage).press("ArrowDown");
  await expect(input(controllerPage)).toHaveValue(secondText);
  await input(controllerPage).press("ArrowDown");
  await expect(input(controllerPage)).toHaveValue(defaultDraft);
  assert.equal(await input(controllerPage).evaluate(node => node.selectionStart), 3);
  await input(controllerPage).press("End");
  await input(controllerPage).press("ArrowUp");
  await input(controllerPage).press("ArrowUp");
  await expect(input(controllerPage)).toHaveValue(queuedText);
  await expect(row(page)).toHaveCount(0);
  await expect(row(page, secondText)).toHaveCount(0);
  await expect(input(page)).toHaveValue("");
  const receiver = editor(controllerPage).locator("footer.composer");
  const thumbnail = receiver.getByRole("img", { name: "queued-image.jpg", exact: true });
  await expect.poll(() => thumbnail.evaluate(node => node.naturalWidth)).toBe(512);
  assert.ok(attachmentRequests.length > 0);
  assert.ok(attachmentRequests.every(request => request.method === "GET" && request.path === contentPath
    && request.fileId === queuedImage.file_id && request.variant === "thumbnail"), JSON.stringify(attachmentRequests));

  result.stage = "theme-contrast";
  for (const [theme, css] of [["Light Modern", "vs"], ["Dark Modern", "vs-dark"]]) {
    const selection = controllerPage.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
    const picker = controllerPage.locator(".quick-input-widget");
    await picker.locator("input").fill(theme);
    await picker.locator(".quick-input-list .monaco-list-row").filter({ hasText: theme }).first().click();
    await selection;
    await expect(controllerPage.locator(".monaco-workbench")).toHaveClass(new RegExp(`(?:^| )${css}(?: |$)`));
    const contrast = spawnSync("bun", ["run", "check:theme-contrast", "--", controllerPage.url(),
      "--cdp", `http://127.0.0.1:${cdpPort}`, "--selector",
      `section.backyard-thread[data-thread-id="${fixture.threadId}"] .backyard-react-surface >> .composer-attachments`],
    { encoding: "utf8", timeout: 25_000 });
    await writeFile(join(screenshotDir, `contrast-queue-attachments-${css}.log`), contrast.stdout + contrast.stderr);
    assert.equal(contrast.status, 0, contrast.error?.message ?? contrast.stderr);
    await receiver.screenshot({ path: join(screenshotDir, `queue-attachments-${css}.png`) });
  }
  result.stage = "reload-and-resend";
  await controllerPage.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  await controllerPage.reload({ waitUntil: "domcontentloaded" });
  await expect(controllerPage.locator(`button[data-session-id="${fixture.sessionId}"]`)).toBeVisible({ timeout: 80_000 });
  await expect(input(controllerPage)).toHaveValue(queuedText, { timeout: 30_000 });
  await expect(thumbnail).toBeVisible();
  const fileCard = receiver.locator(".composer-attachment").filter({
    has: controllerPage.getByRole("button", { name: "移除 queued-drop.txt", exact: true }),
  });
  await expect(fileCard).toHaveCount(2);
  await fileCard.first().hover();
  await fileCard.first().getByRole("button", { name: "移除 queued-drop.txt", exact: true }).click();
  await expect(fileCard).toHaveCount(1);
  await fileCard.hover();
  await fileCard.getByRole("button", { name: "移除 queued-drop.txt", exact: true }).click();
  await expect(receiver.locator(".composer-attachment")).toHaveCount(1);
  const resent = await submit(controllerPage, "保留图片重新排队", true);
  assert.equal(resent.receipt.disposition, "queued");
  assert.ok(!withdrawals.includes(resent.receipt.message_id));
  await expect(input(controllerPage)).toHaveValue(defaultDraft);
  await input(controllerPage).press("End");
  await input(controllerPage).press("ArrowUp");
  await input(controllerPage).press("ArrowUp");
  await expect(input(controllerPage)).toHaveValue(secondText);
  await input(controllerPage).press("Escape");
  await expect(input(controllerPage)).toHaveValue(defaultDraft);
  assert.deepEqual(resent.request.postDataJSON().message.attachments, [{ file_id: queuedImage.file_id, directory_uri: queuedImage.directory_uri,
    name: queuedImage.name, content_type: queuedImage.content_type }]);
  assert.ok(attachmentRequests.every(request => request.method === "GET" && request.path === contentPath
    && request.fileId === queuedImage.file_id && request.variant === "thumbnail"), JSON.stringify(attachmentRequests));
  const headers = Object.fromEntries(Object.entries(await resent.request.allHeaders())
    .filter(([key]) => ["x-backyard-target-gateway-id", "x-backyard-workspace-id", "x-local-token"].includes(key)));
  const original = await controllerPage.request.get(new URL(`${contentPath}?${new URLSearchParams({ file_id: queuedFile.file_id })}`,
    process.env.BACKYARD_BROWSER_BASE_URL).href, { headers });
  assert.equal(original.status(), 200, await original.text());
  assert.deepEqual(await original.body(), bytes);
  await testControl({ action: "release", ...barrier });
  await expect(editor(controllerPage).getByText("已收到保留的图片。", { exact: true })).toBeVisible({ timeout: 30_000 });
  result.resentFileId = queuedImage.file_id;
  result.removedFileId = queuedFile.file_id;
  assert.deepEqual(result.pageErrors, []);
  result.stage = "completed";
} catch (error) {
  failure = error;
} finally {
  const errors = failure ? [failure] : [];
  try { await writeFile(process.env.BACKYARD_BROWSER_RESULT_PATH, JSON.stringify(result, null, 2)); }
  catch (error) { errors.push(error); }
  if (failure && controllerPage) {
    try { await controllerPage.screenshot({ path: join(screenshotDir, "queue-attachments-failure.png"), timeout: 5_000 }); }
    catch (error) { errors.push(error); }
  }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, "排队附件跨端编辑验收失败");
}
