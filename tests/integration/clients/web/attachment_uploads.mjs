import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { readFile, writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { observeRealtime } from "../../../support/workbench/realtime.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const scope = TestRunContext.fromTestFile("tests/integration/clients/web/test_attachment_directory.py");
const screenshotDir = dirname(process.env.BACKYARD_BROWSER_SCREENSHOT_PATH);
const result = { pageErrors: [], stage: "opening", restored: false, removed: false, replayed: false };
const bytes = Buffer.from("浏览器直接上传原始字节 Ω\n");
const image = (await readFile(new URL("../../../fixtures/workspaces/default_test_workspace/assets/test.jpg", import.meta.url))).toString("base64");
let page;
let failure;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  scope.addCleanup("附件上传 Chromium", () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1400, height: 1000 } });
  scope.addCleanup("附件上传 context", () => context.close());
  page = await context.newPage();
  const businessRequests = [];
  result.businessRequests = businessRequests;
  const subscriptions = [];
  result.subscriptions = subscriptions;
  const trackBusinessRequests = (target, client) => {
    target.on("request", request => {
      const { pathname } = new URL(request.url());
      if (pathname.startsWith("/api/")) businessRequests.push({ client, phase: result.stage, method: request.method(), path: pathname });
    });
    observeRealtime(target, { subscribe: request => {
      subscriptions.push({ client, phase: result.stage, path: new URL(request.url).pathname });
    } });
  };
  trackBusinessRequests(page, "sender");
  page.on("pageerror", error => result.pageErrors.push(error.message));
  const endpoint = `/api/v1/sessions/${fixture.sessionId}/threads/${fixture.threadId}/attachments`;
  const transferRoot = "/api/v1/workspace/files/transfers";
  const uploads = [];
  const deletions = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname === transferRoot + "/attachments" && request.method() === "POST") uploads.push(request.url());
    if (url.pathname === endpoint && request.method() === "DELETE") deletions.push(url.searchParams.get("file_id"));
    assert.ok(url.pathname !== endpoint || request.method() !== "POST", "Composer 绕过了共享传输入口");
  });
  await page.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: "domcontentloaded" });
  const workbench = page.locator("#workbench .monaco-workbench");
  await expect(workbench).toBeVisible({ timeout: 20_000 });
  await page.locator(`button[data-session-id="${fixture.sessionId}"]`).dblclick();
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${fixture.workspaceId}"][data-session-id="${fixture.sessionId}"][data-thread-id="${fixture.threadId}"]`);
  const composer = thread.locator("footer.composer");
  const expectAttachmentBelowText = async editor => {
    const attachment = await editor.locator(".composer-attachment").boundingBox();
    const text = await editor.locator("textarea").boundingBox();
    const toolbar = await editor.locator(".sessions-chat-toolbar").boundingBox();
    assert.ok(attachment && text && toolbar
      && text.y + text.height <= attachment.y
      && attachment.y + attachment.height <= toolbar.y, "附件卡片应显示在正文和工具栏之间");
  };
  const uploadResponse = () => page.waitForResponse(response =>
    new URL(response.url()).pathname.startsWith(transferRoot + "/op_")
    && response.request().method() === "GET"
    && response.request().headers()["x-backyard-attachment-result-key"]);
  let ownerHeaders;
  const readAttachment = fileId => context.request.get(
    new URL(`/api/v1/sessions/${fixture.sessionId}/attachments/content?${new URLSearchParams({ file_id: fileId })}`,
      process.env.BACKYARD_BROWSER_BASE_URL).href, { headers: ownerHeaders });
  const selectFile = async (name = "source.txt", buffer = bytes, { mimeType = "text/plain" } = {}) => {
    const uploaded = uploadResponse();
    await composer.locator("input.composer-file-input").setInputFiles({ name, mimeType, buffer });
    const response = await uploaded;
    assert.equal(response.status(), 200, await response.text());
    const body = await response.json();
    assert.equal(response.headers()["x-request-id"], body.request_id);
    const headers = await response.request().allHeaders();
    assert.equal(body.data.state, "committed");
    assert.equal(body.data.result.content_type, mimeType);
    ownerHeaders = Object.fromEntries(Object.entries(headers)
      .filter(([key]) => key === "x-backyard-target-gateway-id" || key === "x-backyard-workspace-id" || key === "x-local-token"));
    const observed = await context.request.get(response.url(), { headers: ownerHeaders });
    assert.equal((await observed.json()).data.result, null);
    const content = await readAttachment(body.data.result.file_id);
    assert.equal(content.status(), 200, await content.text());
    assert.deepEqual(await content.body(), buffer);
    await expect(composer.getByRole("progressbar")).toHaveCount(0);
    await expect(composer.getByText(name, { exact: true })).toBeVisible();
    return body.data.result;
  };
  const openTransfers = async (targetPage, all = false) => {
    await targetPage.waitForFunction(() => typeof globalThis.workbench?.commands?.executeCommand === "function");
    await targetPage.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.transfers.focus"));
    const panel = targetPage.locator(".backyard-file-transfers");
    await expect(panel).toBeVisible();
    if (all) {
      const selector = targetPage.getByRole("toolbar", { name: "文件传输操作" }).locator('[data-scope-command$=".product.transferScope"]');
      await selector.click();
      await targetPage.locator(".backyard-search-dropdown .search-dropdown-fixed")
        .getByRole("option", { name: "所有在线工作区", exact: true }).click();
      await expect(selector).toHaveText("所有在线工作区");
    }
    return panel;
  };
  const controlledContext = await browser.newContext({ viewport: { width: 1200, height: 920 } });
  scope.addCleanup("独立传输观察上下文", () => controlledContext.close());
  const observerPage = await controlledContext.newPage();
  trackBusinessRequests(observerPage, "first-observer");
  const observerSockets = [];
  await observerPage.routeWebSocket("**/api/gateway/realtime", connection => {
    observerSockets.push(connection);
    connection.connectToServer();
  });
  await observerPage.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: "domcontentloaded" });
  await expect(observerPage.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 20_000 });
  const observer = await openTransfers(observerPage, true);
  const panel = await openTransfers(page);
  const transferRequests = [];
  for (const observedPage of [page, observerPage]) {
    observedPage.on("request", request => {
      const url = new URL(request.url());
      if (url.pathname.startsWith(transferRoot)) transferRequests.push(request.method() + " " + url.pathname);
    });
  }

  result.stage = "first-upload";
  const longName = "部署检查清单-预发布环境验证及异常回滚指引.txt";
  const firstPayload = Buffer.concat([Buffer.alloc(1024 * 1024, 65), Buffer.alloc(1024 * 1024, 66)]);
  const chunkRoute = /\/api\/v1\/workspace\/files\/transfers\/op_[^/]+\/parts\/0\/chunk$/;
  const nextChunk = Promise.withResolvers();
  let chunks = 0;
  await page.route(chunkRoute, async route => {
    if (++chunks === 2) await nextChunk.promise;
    await route.continue();
  });
  const firstUpload = selectFile(longName, firstPayload);
  void firstUpload.catch(() => {});
  try {
    const observedRow = observer.locator(".transfer-row").filter({ hasText: longName });
    await expect(observedRow.getByRole("progressbar")).toBeVisible({ timeout: 10_000 });
    await expect(panel.locator(".transfer-row").filter({ hasText: longName }).getByRole("progressbar")).toBeVisible();
    await expect(composer.locator('[role="progressbar"]:not([aria-valuenow="0"], [aria-valuenow="100"])')).toBeVisible();
    await expect(composer.locator(".composer-attachments .attachment-file-icon")).toHaveCount(0);
    await composer.screenshot({ path: join(screenshotDir, "composer-attachment-upload-progress.png") });
    result.stage = "observer-recovery";
    await observerSockets.at(-1).close({ code: 1012, reason: "验收断线恢复" });
    await expect.poll(() => observerSockets.length).toBeGreaterThan(1);
    await expect(observedRow).toBeVisible();
    await observerPage.close();
  } finally {
    nextChunk.resolve();
    await page.unrouteAll({ behavior: "wait" });
  }
  result.stage = "first-upload-completion";
  const first = await firstUpload;
  await expect(panel.locator(".transfer-row").filter({ hasText: longName })).toContainText("已完成");
  result.stage = "expanded-batch";
  // 实际清单超过列表单项预算，展开一次后每个进度事件只更新已确认字节。
  const transferApi = async (path, data, headers = {}) => {
    const response = await context.request.fetch(new URL(path, process.env.BACKYARD_BROWSER_BASE_URL).href, {
      method: data === undefined ? "GET" : "POST", headers: { ...ownerHeaders, ...headers }, data,
    });
    assert.ok(response.ok(), await response.text());
    return (await response.json()).data;
  };
  const listing = await transferApi("/api/v1/workspace/files");
  const batch = "op_" + randomUUID().replaceAll("-", "");
  const operation = transferRoot + "/" + batch;
  const clientId = await page.evaluate(() => sessionStorage.getItem("backyard.file-transfer-client"));
  const directory = "progress-batch/" + ("a".repeat(170) + "/").repeat(4);
  const chunksByIndex = Array.from({ length: 100 }, (_, i) => Buffer.from([i]));
  const manifest = { client_id: clientId, files: chunksByIndex.map((chunk, i) => ({
    path: directory + i + ".txt", size: chunk.length,
    hashes: [createHash("sha512").update(chunk).digest().subarray(0, 33).toString("base64url")],
  })) };
  await transferApi(transferRoot, { ...manifest, intent: {
    client_operation_id: batch, client_sequence: 1, directory_key: listing.directory_key,
    expected_directory_revision: listing.directory_revision,
  } });
  const sender = (await transferApi(operation + "/claim", manifest)).sender;
  const batchRow = panel.locator(".transfer-entry").filter({ hasText: "progress-batch" });
  const detailReads = () => transferRequests.filter(path => path === "GET " + operation + "/details").length;
  await batchRow.locator("button.transfer-file").click();
  await expect(batchRow.locator(".transfer-detail-item").first()).toBeVisible();
  assert.equal(detailReads(), 1);
  const senderHeaders = { "X-Backyard-Upload-Sender": sender };
  for (const index of [0, 1, 2]) {
    const part = operation + "/parts/" + index;
    const handshake = await transferApi(part + "/handshake", {}, senderHeaders);
    assert.deepEqual(handshake.missing, manifest.files[index].hashes);
    await transferApi(part + "/chunk", chunksByIndex[index], {
      ...senderHeaders, "X-Backyard-Upload-Hash": handshake.missing[0], "Content-Type": "application/octet-stream",
    });
    await expect(batchRow.locator("progress")).toHaveAttribute("value", String(index + 1));
    await expect(batchRow.locator(".transfer-detail-item").nth(index)).not.toContainText("0 B /");
    assert.equal(detailReads(), 1);
  }
  result.progress = { batch, detailReads: detailReads(), confirmed: 3 };
  await panel.screenshot({ path: join(screenshotDir, "expanded-batch.png") });
  assert.equal((await transferApi(operation + "/cancel", {})).state, "cancelled");
  await expect(batchRow.locator(".transfer-status")).toHaveText("已取消");
  await expect(batchRow.locator(".transfer-detail-item").first()).toBeVisible();
  assert.equal(detailReads(), 2, "终态须按原操作补读一次明细");
  const otherId = "op_" + randomUUID().replaceAll("-", "");
  await transferApi(transferRoot, { client_id: clientId, files: [{ path: "separate.txt", size: 0, hashes: [] }],
    intent: { client_operation_id: otherId, client_sequence: 2, directory_key: listing.directory_key,
      expected_directory_revision: listing.directory_revision } });
  assert.equal((await transferApi(transferRoot + "/" + otherId + "/cancel", {})).state, "cancelled");
  await expect(panel.locator(".transfer-row").filter({ hasText: "separate.txt" })).toContainText("已取消");
  assert.equal(detailReads(), 2, "其他任务的变化不得重复读取已结算明细");
  await batchRow.locator("button.transfer-file").click();
  const beforeIdle = transferRequests.length;
  await new Promise(resolve => setTimeout(resolve, 2500));
  assert.deepEqual(transferRequests.slice(beforeIdle), [], "稳定空闲不发送业务 HTTP");
  result.transferRequests = transferRequests;
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closePanel"));
  const fileCard = composer.locator(".composer-attachment").filter({ hasText: longName });
  const fileBounds = await fileCard.boundingBox();
  assert.equal(fileBounds.width, fileBounds.height);
  await expect(fileCard.locator(".codicon-file-text")).toBeVisible();
  await expect(fileCard).not.toContainText("浏览器直接上传原始字节");
  const removeLongFile = composer.getByRole("button", { name: `移除 ${longName}`, exact: true });
  const pdfName = "发布手册.pdf";
  const pdf = await selectFile(pdfName, Buffer.from("%PDF-1.4\n%%EOF\n"), { mimeType: "application/pdf" });
  const pdfCard = composer.locator(".composer-attachment").filter({ hasText: pdfName });
  await expect(pdfCard.locator(".codicon-file-pdf")).toBeVisible();
  const pdfBounds = await pdfCard.boundingBox();
  assert.equal(pdfBounds.width, fileBounds.width);
  assert.equal(pdfBounds.height, fileBounds.height);
  await expect(removeLongFile).toHaveCSS("opacity", "0");
  await composer.screenshot({ path: join(screenshotDir, "composer-attachment-file-icons.png") });
  await fileCard.hover();
  await expect(removeLongFile).toHaveCSS("opacity", "1");
  await expect(page.getByRole("tooltip").filter({ hasText: longName })).toContainText("text/plain");
  await page.screenshot({ path: join(screenshotDir, "composer-attachment-square-hover.png") });
  await pdfCard.hover();
  const deletePdf = page.waitForResponse(response => new URL(response.url()).searchParams.get("file_id") === pdf.file_id
    && response.request().method() === "DELETE");
  await composer.getByRole("button", { name: `移除 ${pdfName}`, exact: true }).click();
  const pdfDeleted = await deletePdf;
  assert.equal(pdfDeleted.status(), 200, await pdfDeleted.text());
  // 上传不应触发模型执行；关闭页面不删除草稿，刷新后直接使用后端引用。
  result.stage = "reload";
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(workbench).toBeVisible({ timeout: 20_000 });
  await expect(thread.locator(".composer-attachment-name")).toHaveText(longName, { timeout: 30_000 });
  assert.equal(uploads.length, 2);
  result.restored = true;
  result.stage = "remove";
  const deletion = page.waitForResponse(response => new URL(response.url()).pathname === endpoint && response.request().method() === "DELETE");
  await fileCard.hover();
  await removeLongFile.click();
  const removed = await deletion;
  assert.equal(removed.status(), 200, await removed.text());
  assert.equal(new URL(removed.url()).searchParams.get("file_id"), first.file_id);
  await expect(thread.locator(".composer-attachment")).toHaveCount(0);
  result.removed = true;
  result.stage = "send";
  const second = await selectFile();
  const messageResponse = () => page.waitForResponse(response =>
    new URL(response.url()).pathname.endsWith(`/threads/${fixture.threadId}/messages`) && response.request().method() === "POST");
  const sending = messageResponse();
  await thread.getByTestId("composer-input").fill("请读取附件");
  await expectAttachmentBelowText(composer);
  await composer.screenshot({ path: join(screenshotDir, "composer-attachment-below-text.png") });
  await thread.getByTestId("composer-send").click();
  const sent = await sending;
  assert.equal(sent.status(), 200, await sent.text());
  const payload = sent.request().postDataJSON();
  assert.equal(payload.message.attachments.length, 1);
  assert.equal(payload.message.attachments[0].file_id, second.file_id);
  assert.equal(payload.message.attachments[0].directory_uri, second.directory_uri);
  assert.equal(payload.message.attachments[0].data_url, undefined);
  // 首轮会冷初始化 Agent（已有日志约 8 秒），与普通上传的等待分开。
  await expect(thread.getByText("附件已通过独立上传进入消息。", { exact: true })).toBeVisible({ timeout: 30_000 });
  const firstTurn = (await sent.json()).data.turn_id;
  const later = await selectFile("later.txt");
  // 回复可见早于调度收尾，等待主按钮恢复为发送再点击。
  await expect(thread.locator("#interruptButton")).toHaveCount(0, { timeout: 15_000 });
  const composerInput = thread.getByTestId("composer-input");
  await composerInput.fill("这部分稍后会从上下文回退");
  const secondSend = messageResponse();
  await thread.getByTestId("composer-send").click();
  const secondResponse = await secondSend;
  assert.equal(secondResponse.status(), 200, await secondResponse.text());
  const secondJob = (await secondResponse.json()).data.job_id;
  await expect(thread.getByText("第二轮附件已收到。", { exact: true })).toBeVisible({ timeout: 30_000 });
  // 正文可早于 Job 结算。菜单打开时会冻结这一刻的可用状态。
  await expect.poll(async () => {
    const response = await context.request.get(new URL(`/api/v1/jobs/${secondJob}`, process.env.BACKYARD_BROWSER_BASE_URL).href,
      { headers: ownerHeaders });
    assert.equal(response.status(), 200);
    return (await response.json()).data.status;
  }, { timeout: 15_000 }).toBe("completed");
  await expect(thread.locator("#interruptButton")).toHaveCount(0, { timeout: 15_000 });

  result.stage = "cancel-replay-edit";
  const nextDraft = "保留的底部草稿";
  await composerInput.fill(nextDraft);
  const turn = thread.locator(`.chat-turn[data-turn-id="${firstTurn}"]`);
  const form = turn.locator(".chat-request-edit-form");
  const openEdit = async () => {
    const priorDeletions = deletions.slice();
    await turn.locator(".chat-user-bubble").click({ button: "right" });
    await page.getByRole("menuitem", { name: "编辑并从此处继续", exact: true }).click({ delay: 120 });
    await expect(form.locator(".composer-attachment-name")).toHaveText("source.txt");
    await form.locator(".composer-attachment").hover();
    await form.getByRole("button", { name: "移除 source.txt", exact: true }).click();
    assert.deepEqual(deletions, priorDeletions);
  };
  await openEdit();
  const text = form.getByRole("textbox", { name: "编辑用户消息" });
  const addImage = async (name, event) => {
    const uploaded = uploadResponse();
    await text.evaluate((node, { name, event, image }) => {
      const files = new DataTransfer();
      files.items.add(new File([Uint8Array.from(atob(image), char => char.charCodeAt(0))], name, { type: "image/jpeg" }));
      node.dispatchEvent(event === "drop"
        ? new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: files })
        : new ClipboardEvent("paste", { bubbles: true, cancelable: true, clipboardData: files }));
    }, { name, event, image });
    const response = await uploaded;
    assert.equal(response.status(), 200, await response.text());
    const thumbnail = form.locator("img.composer-attachment-thumb");
    await expect(thumbnail).toBeVisible();
    await expect.poll(() => thumbnail.evaluate(node => node.naturalWidth)).toBe(512);
    await expect(form.getByRole("progressbar")).toHaveCount(0);
    const imageBounds = await form.locator(".composer-attachment").boundingBox();
    assert.equal(imageBounds.width, fileBounds.width);
    assert.equal(imageBounds.height, fileBounds.height);
    return (await response.json()).data.result;
  };
  const temporary = await addImage("cancelled.jpg", "drop");
  await page.setViewportSize({ width: 760, height: 920 });
  await expect(form).toBeVisible();
  await page.screenshot({ path: join(screenshotDir, "replay-edit-narrow.png") });
  const cancelEdit = form.getByRole("button", { name: "取消", exact: true });
  await expect(cancelEdit).toHaveText("");
  await cancelEdit.hover();
  await expect(page.getByRole("tooltip").getByText("取消", { exact: true })).toBeVisible();
  const deleting = page.waitForResponse(response => new URL(response.url()).searchParams.get("file_id") === temporary.file_id
    && response.request().method() === "DELETE");
  await cancelEdit.click();
  const deleted = await deleting;
  assert.equal(deleted.status(), 200, await deleted.text());
  await expect(form).toHaveCount(0);
  await expect(composerInput).toHaveValue(nextDraft);

  result.stage = "submit-replay-edit";
  await page.setViewportSize({ width: 1400, height: 1000 });
  const theme = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
  const themePicker = page.locator(".quick-input-widget");
  await themePicker.locator("input").fill("Dark Modern");
  await themePicker.locator(".quick-input-list .monaco-list-row").filter({ hasText: "Dark Modern" }).first().click();
  await theme;
  await expect(workbench).toHaveClass(/\bvs-dark\b/);
  await openEdit();
  const selectionResponse = () => page.waitForResponse(response =>
    new URL(response.url()).pathname.endsWith(`/threads/${fixture.threadId}/selection`)
    && response.request().method() === "PATCH");
  const agentChange = selectionResponse();
  await form.locator(".composer-agent-button").click();
  await page.getByRole("button", { name: "Code Reviewer", exact: true }).click();
  const agentResponse = await agentChange;
  assert.equal(agentResponse.status(), 200, await agentResponse.text());
  assert.equal((await agentResponse.json()).data.agent_id, "reviewer");
  await expect(thread.locator("footer.composer .composer-agent-label")).toHaveText("Code Reviewer");
  const planChange = selectionResponse();
  await form.locator(".composer-model-pill").click();
  await page.locator(".backyard-search-dropdown").getByRole("option").filter({
    has: page.getByText("历史审查方案", { exact: true }),
  }).click();
  const planResponse = await planChange;
  assert.equal(planResponse.status(), 200, await planResponse.text());
  const changedSelection = (await planResponse.json()).data;
  assert.equal(changedSelection.model_plan_id, "replay");
  await expect(thread.locator("footer.composer .composer-model-label")).toHaveText("历史审查方案");
  const replacement = await addImage("replacement.jpg", "paste");
  await expectAttachmentBelowText(form);
  await form.screenshot({ path: join(screenshotDir, "replay-edit-dark.png") });
  await text.fill("");
  const continueEdit = form.getByRole("button", { name: "编辑并从此处继续", exact: true });
  await expect(continueEdit).toHaveText("");
  await continueEdit.hover();
  await expect(page.getByRole("tooltip").getByText("编辑并从此处继续", { exact: true })).toBeVisible();
  await page.screenshot({ path: join(screenshotDir, "replay-edit-tooltip.png") });
  const replayed = page.waitForResponse(response => new URL(response.url()).pathname.endsWith("/replay")
    && response.request().method() === "POST");
  await continueEdit.click();
  const replayResponse = await replayed;
  assert.equal(replayResponse.status(), 200, await replayResponse.text());
  assert.equal(replayResponse.request().postDataJSON().selection_revision, changedSelection.revision);
  assert.deepEqual(replayResponse.request().postDataJSON().attachment_selection.attachments.map(item => item.file_id),
    [replacement.file_id]);
  const accepted = (await replayResponse.json()).data;
  result.jobId = accepted.job_id;
  await expect(thread.getByText("替换的图片已收到。", { exact: true })).toBeVisible({ timeout: 30_000 });
  await expect(thread.getByText("第二轮附件已收到。", { exact: true })).toHaveCount(0);
  await expect(composerInput).toHaveValue(nextDraft);
  assert.deepEqual(deletions, [pdf.file_id, first.file_id, temporary.file_id]);
  for (const item of [second, later]) {
    const original = await readAttachment(item.file_id);
    assert.equal(original.status(), 200, await original.text());
    assert.deepEqual(await original.body(), bytes);
  }
  result.stage = "cross-client-control";
  const controllerPage = await controlledContext.newPage();
  trackBusinessRequests(controllerPage, "controller");
  await controllerPage.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: "domcontentloaded" });
  const controllerPanel = await openTransfers(controllerPage, true);
  const senderPanel = await openTransfers(page);
  const controlledFile = { name: "另一端控制上传.txt", mimeType: "text/plain", buffer: Buffer.concat(Array(140000).fill(bytes)) };
  const throttle = await context.newCDPSession(page);
  await throttle.send("Network.emulateNetworkConditions", {
    offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: 256 * 1024,
  });
  await composer.locator("input.composer-file-input").setInputFiles(controlledFile);
  const controlRow = controllerPanel.locator(".transfer-row").filter({ hasText: controlledFile.name });
  const senderRow = senderPanel.locator(".transfer-row").filter({ hasText: controlledFile.name });
  await controlRow.getByRole("button", { name: "暂停", exact: true }).click();
  await expect(controlRow.getByRole("button", { name: "选择源文件继续", exact: true })).toBeVisible({ timeout: 20_000 });
  await expect(senderRow.getByRole("button", { name: "选择源文件继续", exact: true })).toBeVisible();
  const openThread = (sessionId, threadId) => page.evaluate(resource =>
    globalThis.workbench.commands.executeCommand("_workbench.open", resource),
    `backyard://${fixture.gatewayId}/workspace/${fixture.workspaceId}/resources/session/${sessionId}/threads/${threadId}`);
  await openThread(fixture.otherSessionId, fixture.otherThreadId);
  const otherComposer = page.locator(`section.backyard-thread[data-thread-id="${fixture.otherThreadId}"] footer.composer`);
  await expect(otherComposer).toBeVisible();
  const resumed = controllerPage.waitForEvent("filechooser");
  await controlRow.getByRole("button", { name: "选择源文件继续", exact: true }).click();
  await (await resumed).setFiles(controlledFile);
  await expect(controlRow).toContainText("已完成", { timeout: 30_000 });
  await expect(senderRow).toContainText("已完成");
  await expect(otherComposer.locator(".composer-attachment")).toHaveCount(0);
  await openThread(fixture.sessionId, fixture.threadId);
  await expect(composer.getByText(controlledFile.name, { exact: true })).toBeVisible();
  result.sessionSwitchPreservedDraftOwner = true;
  const cancelName = "另一端取消附件.txt";
  await composer.locator("input.composer-file-input").setInputFiles({ ...controlledFile, name: cancelName });
  await controllerPanel.locator(".transfer-row").filter({ hasText: cancelName })
    .getByRole("button", { name: "取消", exact: true }).click();
  await expect(senderPanel.locator(".transfer-row").filter({ hasText: cancelName })).toContainText("已取消");
  result.stage = "workspace-file-transfer";
  const openFileTree = async targetThread => {
    const tree = targetThread.getByRole("tree", { name: "工作区文件树", exact: true });
    if (!(await tree.isVisible())) {
      const resources = targetThread.getByRole("button", { name: "切换会话资源", exact: true });
      if (await resources.getAttribute("aria-expanded") === "false") await resources.click();
      await targetThread.getByRole("tab", { name: "文件", exact: true }).click();
    }
    await expect(tree).toHaveAttribute("aria-busy", "false");
    return tree;
  };
  const tree = await openFileTree(thread);
  const ordinaryName = "工作区慢速上传.txt";
  const ordinaryText = "工作区普通文件原字节\n".repeat(30000);
  await tree.evaluate((element, { name, content }) => {
    const files = new DataTransfer();
    files.items.add(new File([content], name, { type: "text/plain" }));
    element.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: files }));
  }, { name: ordinaryName, content: ordinaryText });
  const ordinaryObserver = controllerPanel.locator(".transfer-row").filter({ hasText: ordinaryName });
  const ordinarySender = senderPanel.locator(".transfer-row").filter({ hasText: ordinaryName });
  await expect(ordinaryObserver.getByRole("progressbar")).toBeVisible();
  await expect(ordinarySender.getByRole("progressbar")).toBeVisible();
  await expect(ordinaryObserver).toContainText("已发布", { timeout: 30_000 });
  await expect(ordinarySender).toContainText("已发布");
  const raw = await context.request.get(new URL(`/api/v1/workspace/files/raw?${new URLSearchParams({ path: ordinaryName })}`,
    process.env.BACKYARD_BROWSER_BASE_URL).href, { headers: ownerHeaders });
  assert.equal(raw.status(), 200, await raw.text());
  assert.equal(await raw.text(), ordinaryText);
  result.workspaceFile = { bytes: (await raw.body()).length, requestId: raw.headers()["x-request-id"] };
  await throttle.detach();
  result.stage = "external-file-change";
  await controllerPage.evaluate(resource => globalThis.workbench.commands.executeCommand("_workbench.open", resource),
    `backyard://${fixture.gatewayId}/workspace/${fixture.workspaceId}/resources/session/${fixture.sessionId}/threads/${fixture.threadId}`);
  const secondTree = await openFileTree(controllerPage.locator(`section.backyard-thread[data-thread-id="${fixture.threadId}"]`));
  await expect(tree.getByText(ordinaryName, { exact: true })).toBeVisible();
  await expect(secondTree.getByText(ordinaryName, { exact: true })).toBeVisible();
  const externalName = "外部直接写入.txt";
  await writeFile(join(process.env.BACKYARD_BROWSER_WORKSPACE, externalName), "由目标机器直接写入\n", { flag: "wx" });
  for (const fileTree of [tree, secondTree]) await expect(fileTree.getByText(externalName, { exact: true })).toBeVisible();

  // 等外部变化和打开第二个目录触发的补读结束后，测量稳定空闲。
  await new Promise(resolve => setTimeout(resolve, 2000));
  result.stage = "both-clients-idle";
  const started = performance.now();
  await new Promise(resolve => setTimeout(resolve, 61_000));
  result.idle = { ms: performance.now() - started, externalName };
  assert.deepEqual(businessRequests.filter(request => request.phase === result.stage), [], "两个客户端空闲期间不发业务 HTTP");
  assert.deepEqual(subscriptions.filter(request => request.phase === result.stage), [], "两个客户端空闲期间不重建逻辑订阅");
  result.crossClientControl = { reconnects: observerSockets.length - 1, paused: true, resumed: true, cancelled: true };
  result.replayed = true;
  assert.deepEqual(result.pageErrors, []);
  result.stage = "completed";
  await page.screenshot({ path: process.env.BACKYARD_BROWSER_SCREENSHOT_PATH });
} catch (error) {
  failure = error;
} finally {
  const errors = failure ? [failure] : [];
  try {
    if (page) await page.screenshot({ path: process.env.BACKYARD_BROWSER_SCREENSHOT_PATH });
    await writeFile(process.env.BACKYARD_BROWSER_RESULT_PATH, JSON.stringify(result, null, 2));
  } catch (error) { errors.push(error); }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, "附件预上传 Web 验收失败");
}
