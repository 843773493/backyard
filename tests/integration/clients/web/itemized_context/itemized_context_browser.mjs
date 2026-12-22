import assert from "node:assert/strict";
import { appendFileSync } from "node:fs";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../../harness/js/run-context.mjs";

function requiredEnvironment(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}

const baseUrl = requiredEnvironment("BACKYARD_BROWSER_BASE_URL");
const fixture = JSON.parse(requiredEnvironment("BACKYARD_BROWSER_FIXTURE"));
const artifacts = path.resolve(requiredEnvironment("BACKYARD_BROWSER_ARTIFACTS"));
const downloads = path.join(artifacts, "downloads");
await mkdir(downloads, { recursive: true });
// 同步记录阶段，驱动被信号中止时仍能定位最后完成的操作。
function recordStage(stage) {
  appendFileSync(path.join(artifacts, "browser-stages.jsonl"), `${JSON.stringify({
    stage, at: new Date().toISOString(), memory: process.memoryUsage(),
  })}\n`);
}
recordStage("driver-started");
const scope = TestRunContext.fromTestFile("tests/integration/clients/web/itemized_context/test_itemized_context_browser.py");
let browser;
let context;
let page;
let thread;
const pageErrors = [];
const contextRequests = [];
const pendingResponses = [];

async function waitUntil(predicate, label, timeout = 30000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 80));
  }
  throw new Error(`等待${label}超时`);
}

async function bootstrap() {
  recordStage("bootstrap-navigation");
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded" });
  recordStage("bootstrap-credentials");
  // 通过真实浏览器处理同源 cookie，不使用运行器自带的 HTTP 客户端。
  const catalog = await page.evaluate(async () => {
    const credential = await fetch("/api/gateway/auth/local-credential");
    if (!credential.ok) throw new Error(`读取本地凭证失败：${credential.status}`);
    const token = (await credential.json()).data.token;
    const workspaces = await fetch("/api/gateway/workspaces", { headers: { "X-Local-Token": token } });
    if (!workspaces.ok) throw new Error(`读取工作区失败：${workspaces.status}`);
    return (await workspaces.json()).data;
  });
  assert.deepEqual(catalog.active_workspace, { gateway_id: fixture.gateway_id, workspace_id: fixture.workspace_id });
  await page.reload({ waitUntil: "domcontentloaded" });
  recordStage("bootstrap-completed");
}

async function selectSession(sessionId) {
  const button = page.locator(`button[data-session-id="${sessionId}"]`);
  await button.waitFor({ state: "visible" });
  await button.dblclick();
  const threadId = sessionId === fixture.session_id ? fixture.thread_id : fixture.other_thread_id;
  thread = page.locator(`section.backyard-thread[data-workspace-id="${fixture.workspace_id}"][data-session-id="${sessionId}"][data-thread-id="${threadId}"]`);
  await expect(thread).toBeVisible();
}

async function chooseView(name) {
  await thread.locator("#viewModeButton").click();
  await thread.getByRole("menuitemradio", { name: new RegExp(`^${name}`) }).click();
}

async function openFrozen(sessionId, expectedError = null) {
  await chooseView("上下文状态");
  await thread.getByRole("button", { name: "冻结请求", exact: true }).click();
  const inspector = thread.getByRole("region", { name: "冻结请求上下文" });
  await inspector.waitFor({ state: "visible" });
  await waitUntil(async () => await inspector.getAttribute("data-owner-session-id") === sessionId, "检查面 session owner");
  await waitUntil(async () => !(await inspector.getByText("正在读取封存请求…", { exact: true }).count()), "请求列表");
  await expect(inspector.getByRole("alert")).toHaveCount(expectedError ? 1 : 0);
  if (expectedError) assert.ok((await inspector.getByRole("alert").innerText()).includes(expectedError));
  return inspector;
}

async function waitProjection(inspector, id) {
  const projection = inspector.locator(`.context-projection[data-assembly-id="${id}"]`);
  await waitUntil(async () => await projection.locator(".context-inspection-items > li").count() > 0, "冻结首屏");
  await waitUntil(async () => !(await projection.getByText("正在读取冻结上下文…", { exact: true }).count()), "冻结分页响应");
  assert.equal(await projection.getByRole("alert").count(), 0);
  return projection;
}

async function inspectAssembly(inspector, expected, label) {
  recordStage(`${label}-inspection-started`);
  await inspector.getByRole("button", { name: "选择冻结 assembly" }).click();
  await page.locator(".backyard-search-dropdown").getByText(expected.assembly_id, { exact: true }).click();
  const projection = await waitProjection(inspector, expected.assembly_id);
  let pages = 1;
  while (await projection.getByRole("button", { name: "加载下一页上下文", exact: true }).count()) {
    const responsePromise = page.waitForResponse((response) => {
      if (new URL(response.url()).pathname !== "/api/v1/context/read") return false;
      const body = response.request().postDataJSON();
      return body?.assembly_ref === expected.assembly_ref && body?.cursor;
    });
    await projection.getByRole("button", { name: "加载下一页上下文", exact: true }).click();
    const response = await responsePromise;
    assert.equal(response.status(), 200, await response.text());
    await waitProjection(inspector, expected.assembly_id);
    pages += 1;
    assert.ok(pages < 30, "分页必须收敛");
  }
  const selectionDetails = projection.locator(".context-selection-entry details");
  await expect(selectionDetails).toHaveCount(expected.selection.length);
  // manifest 正文按用户展开才物化，先操作真实折叠项，再核对完整封存数据。
  for (const detail of await selectionDetails.all()) await detail.locator("summary").click();
  await expect(projection.locator(".context-selection-entry pre")).toHaveCount(expected.selection.length);
  const manifest = await projection.locator(".context-selection-entry pre").allTextContents();
  assert.deepEqual(manifest.map((text) => JSON.parse(text)), expected.selection);
  const rows = await projection.locator(".context-selection-entry").evaluateAll((elements) => elements.map((element) => ({
    ordinal: Number(element.dataset.planOrdinal), ref: element.dataset.refId, included: element.dataset.included === "true",
  })));
  assert.deepEqual(rows, expected.selection.map((entry) => ({ ordinal: entry.plan_ordinal, ref: entry.ref.ref_id, included: entry.included })));
  const resources = await projection.locator('[aria-label="封存资源来源"] > li').evaluateAll((elements) => elements.map((element) => ({
    ref: element.dataset.provenanceRef, text: element.textContent,
  })));
  assert.deepEqual(resources.map((row) => row.ref), expected.resource_refs.map((resource) => resource.provenance_ref.token));
  for (const [index, resource] of expected.resource_refs.entries()) {
    assert.ok(resources[index].text.includes(resource.display_uri ?? "内部语义资源"));
    for (const field of ["resource_kind", "owner_scope", "facet", "availability", "revision"]) {
      assert.ok(resources[index].text.includes(resource[field]));
    }
  }
  const history = await projection.locator(".context-history-message").evaluateAll((elements) => elements.map((element) => ({
    id: element.dataset.messageId, text: element.querySelector("p")?.textContent ?? "",
  })));
  assert.deepEqual(history, expected.history);
  assert.deepEqual(await projection.locator(".context-capability-loss p").allTextContents(), expected.losses);
  const visibleText = await inspector.innerText();
  for (const secret of ["BROWSER_PRIVATE_REQUEST_BODY", "c2VjcmV0", "HTTP overlay base", "HTTP overlay delta", "INSPECTION_PRIVATE_REVISION", "INSPECTION_PRIVATE_RESOURCE_BODY", "INSPECTION_PRIVATE_LINEAGE"]) {
    assert.ok(!visibleText.includes(secret), `检查面泄漏 ${secret}`);
  }
  assert.equal(await inspector.evaluate((element) => getComputedStyle(element).overflowY), "auto");
  recordStage(`${label}-projection-verified`);
  // 完整 manifest 已核对；恢复默认折叠状态，再验证检查区自身的滚动。
  for (const detail of await selectionDetails.all()) await detail.locator("summary").click();
  await inspector.hover();
  const scrollLayout = await inspector.evaluate(element => ({
    top: element.scrollTop, height: element.clientHeight, scrollHeight: element.scrollHeight,
    rect: element.getBoundingClientRect().toJSON(),
  }));
  await writeFile(path.join(artifacts, `${label}-scroll-layout.json`), JSON.stringify(scrollLayout, null, 2));
  await page.mouse.wheel(0, -10000);
  await waitUntil(async () => await inspector.evaluate((element) => element.scrollTop) === 0, "检查区滚动到顶部");
  await page.mouse.wheel(0, 600);
  await waitUntil(async () => await inspector.evaluate((element) => element.scrollTop) > 0, "鼠标滚轮访问后续上下文");
  const firstManifest = projection.locator(".context-selection-entry details").first();
  await firstManifest.locator("summary").click();
  await firstManifest.scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(artifacts, `${label}-selection.png`) });
  recordStage(`${label}-selection-captured`);
  if (expected.losses.length) {
    await projection.locator(".context-capability-loss").last().scrollIntoViewIfNeeded();
    await page.screenshot({ path: path.join(artifacts, `${label}-loss.png`) });
  }
  return { pages, rows, history, loss: expected.losses };
}

async function expectAssemblyChoices(inspector, count) {
  await expect(inspector).toHaveAttribute("aria-busy", "false");
  await inspector.getByRole("button", { name: "选择冻结 assembly" }).click();
  await expect(page.locator(".backyard-search-dropdown").getByRole("option")).toHaveCount(count);
  await page.keyboard.press("Escape");
}

let result;
let failure;
try {
  recordStage("chromium-launch");
  browser = await chromium.launch({
    executablePath: requiredEnvironment("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
    headless: true, downloadsPath: downloads,
  });
  recordStage("chromium-launched");
  scope.addCleanup("上下文检查 Chromium", () => browser.close());
  context = await browser.newContext({ viewport: { width: 1600, height: 1000 }, acceptDownloads: true });
  scope.addCleanup("上下文检查 context", () => context.close());
  // Bun 1.3.11 在重复采集完整 Workbench 脚本响应时会 SIGABRT；保留操作、截图及下方独立网络证据。
  await context.tracing.start({ screenshots: true, snapshots: false, sources: true });
  recordStage("tracing-started");
  page = await context.newPage();
  recordStage("page-created");
  page.on("pageerror", error => pageErrors.push(String(error)));
  page.on("response", response => {
    if (new URL(response.url()).pathname !== "/api/v1/context/read") return;
    pendingResponses.push((async () => {
      const request = response.request();
      const headers = await request.allHeaders();
      contextRequests.push({ url: response.url(), request: request.postDataJSON(), status: response.status(),
        workspace_id: headers["x-backyard-workspace-id"], request_id: response.headers()["x-request-id"], response: await response.json() });
    })());
  });
  await bootstrap();
  await selectSession(fixture.session_id);
  recordStage("session-selected");
  await waitUntil(async () => (await thread.locator(".chat-stream-shell").innerText()).includes("native-http-result"), "active history 新输出");
  assert.equal(contextRequests.length, 0, "默认聊天不得加载 assembly 检查数据");
  const inspector = await openFrozen(fixture.session_id);
  recordStage("frozen-opened");
  await expectAssemblyChoices(inspector, 3);
  const rich = await inspectAssembly(inspector, fixture.rich, "rich");
  assert.ok(rich.pages > 1);
  assert.ok(rich.rows.some((entry) => !entry.included));
  assert.ok(fixture.rich.selection.some((entry) => entry.ref.ref_type === "tool_set"));
  assert.ok(fixture.rich.losses.includes("browser-opaque:reasoning/opaque"));
  const olderPromise = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/v1/context/read"
    && response.request().postDataJSON()?.view === "assemblies" && response.request().postDataJSON()?.cursor);
  await inspector.getByRole("button", { name: "加载更早请求", exact: true }).click();
  assert.equal((await olderPromise).status(), 200);
  await expectAssemblyChoices(inspector, 4);
  const first = await inspectAssembly(inspector, fixture.first, "first");
  assert.ok(!first.history.some((message) => message.text === "native-http-result"));
  await chooseView("默认视图");
  await waitUntil(async () => (await thread.locator(".chat-stream-shell").innerText()).includes("native-http-result"), "普通历史未被冻结 selection 裁剪");
  await page.screenshot({ path: path.join(artifacts, "active-history.png") });

  await page.reload({ waitUntil: "domcontentloaded" });
  await selectSession(fixture.session_id);
  const restoredInspector = await openFrozen(fixture.session_id);
  await expectAssemblyChoices(restoredInspector, 3);
  const restored = await inspectAssembly(restoredInspector, fixture.rich, "reloaded");
  assert.deepEqual(restored.rows, rich.rows);
  assert.deepEqual(restored.history, rich.history);

  await selectSession(fixture.other_session_id);
  // 尚未写入的会话明确报告未物化，不能伪装成已经读取过的空列表。
  await openFrozen(fixture.other_session_id, "rollout 尚未物化");
  assert.equal(await thread.locator(".context-selection-entry").count(), 0);
  assert.equal(await thread.locator(".context-projection").count(), 0);
  await page.screenshot({ path: path.join(artifacts, "session-isolation.png") });

  await Promise.all(pendingResponses);
  assert.ok(contextRequests.some((entry) => entry.request.view === "assembly" && entry.request.cursor));
  assert.ok(contextRequests.some((entry) => entry.request.view === "assemblies" && entry.request.cursor));
  for (const entry of contextRequests) {
    assert.equal(new URL(entry.url).origin, new URL(baseUrl).origin);
    assert.equal(entry.workspace_id, fixture.workspace_id);
    const unmaterialized = entry.request.resource_identity === fixture.other_session_resource.resource_identity;
    assert.equal(entry.status, unmaterialized ? 404 : 200);
    assert.ok(entry.request_id);
    assert.equal(entry.request_id, entry.response.request_id);
    const resource = [fixture.session_resource, fixture.other_session_resource].find(
      (candidate) => candidate.resource_identity === entry.request.resource_identity,
    );
    assert.ok(resource, "请求必须使用 Session API 返回的资源身份");
    assert.equal(entry.request.uri, resource.uri);
    assert.equal(entry.request.scope, resource.scope);
    if (unmaterialized) {
      assert.equal(entry.request.view, "assemblies");
      assert.ok(entry.response.detail.includes("rollout 尚未物化"));
      assert.ok(entry.response.detail.includes(fixture.other_session_id));
      assert.ok(!entry.response.detail.includes(".bkyd/"));
      continue;
    }
    for (const key of ["resource_identity", "uri", "scope"]) {
      assert.equal(entry.response.data[key], resource[key]);
    }
    assert.equal(entry.response.data.assembly_ref ?? null, entry.request.assembly_ref ?? null);
  }
  assert.deepEqual(pageErrors, []);
  result = { classification: "Integration", selection_order_equal: true, loss_equal: true,
    reloaded_same_assembly: true, active_history_preserved: true, session_isolation: true,
    network_routes_verified: true, page_errors: pageErrors, rich, first, restored };
  await writeFile(path.join(artifacts, "browser-result.json"), JSON.stringify(result, null, 2));
} catch (error) {
  recordStage("driver-failed");
  failure = error;
} finally {
  recordStage("cleanup-started");
  const errors = failure ? [failure] : [];
  const responses = await Promise.allSettled(pendingResponses);
  errors.push(...responses.filter(response => response.status === "rejected").map(response => response.reason));
  try {
    if (failure && page) {
      await page.screenshot({ path: path.join(artifacts, "failure.png"), fullPage: true });
      await writeFile(path.join(artifacts, "failure.html"), await page.content());
    }
    await writeFile(path.join(artifacts, "context-network.json"), JSON.stringify(contextRequests, null, 2));
    await writeFile(path.join(artifacts, "page-errors.json"), JSON.stringify(pageErrors, null, 2));
    if (context) await context.tracing.stop({ path: path.join(artifacts, "browser-trace.zip") });
  } catch (error) { errors.push(error); }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, "上下文检查浏览器验收失败");
}
