import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { planChatCalls, testControl } from "../../../../support/e2e_control/browser_client.mjs";
import { readSavedSettings, writeUserSettings } from "../../../../support/workbench/settings.mjs";

const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const base = process.env.BACKYARD_BROWSER_BASE_URL;
const cdpPort = process.env.BACKYARD_BROWSER_CDP_PORT;
const evidence = { calls: [], turns: [], history: [], contrast: [], pageErrors: [], stages: [] };
const stage = name => evidence.stages.push({ name, at: Date.now(), rss: process.memoryUsage().rss });
const browser = await chromium.launch({
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ["--no-sandbox", "--disable-dev-shm-usage", "--remote-debugging-port=" + cdpPort],
});
const clients = new Map();
const question = index => "历史问题第" + index + "轮";
const answer = index => "历史回答第" + index + "轮";
const missing = "损坏的思考原文";
const turn = (view, index) => view.locator('.chat-turn[data-turn-id="' + evidence.turns[index - 1].turn_id + '"]');
const processControl = (name, operation) => testControl({ action: "process", name, operation });

async function closeClient(name) {
  const page = clients.get(name);
  await page.context().tracing.stop({ path: artifact(name + ".zip") });
  await page.context().close();
  clients.delete(name);
}

async function openClient(name) {
  stage("open-" + name);
  const context = await browser.newContext({ viewport: { width: 1440, height: 850 }, permissions: ["clipboard-read", "clipboard-write"] });
  await context.tracing.start({ screenshots: true, snapshots: false, sources: false });
  const page = await context.newPage();
  clients.set(name, page);
  page.on("pageerror", error => evidence.pageErrors.push(String(error)));
  page.on("response", async response => {
    if (!new URL(response.url()).pathname.endsWith("/history") || response.request().method() !== "POST") return;
    const row = { name, selection: response.request().postDataJSON(), status: response.status(), requestId: response.headers()["x-request-id"] };
    evidence.history.push(row);
    if (response.ok()) {
      const body = await response.json();
      row.bodyId = body.request_id;
      row.gaps = body.data?.items?.flatMap(item => item.history_gaps ?? []);
    }
  });
  await page.goto(base, { waitUntil: "domcontentloaded" });
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => {
    await globalThis.workbench.commands.executeCommand(id, ...args);
  }, { id, args });
  const headers = {};
  const api = (path, data) => page.evaluate(async ({ path, headers, data }) => {
    const response = await fetch(path, {
      headers: { ...headers, "Content-Type": "application/json" },
      method: data ? "POST" : "GET", body: JSON.stringify(data),
    });
    const body = await response.json();
    if (!response.ok || body.code !== 0 || !body.request_id || body.request_id !== response.headers.get("x-request-id")) {
      throw new Error(JSON.stringify({ path, status: response.status, body }));
    }
    return body.data;
  }, { path, headers, data });
  await expect(page.locator(".native-session-navigation")).toBeVisible({ timeout: 30_000 });
  headers["X-Local-Token"] = (await api("/api/gateway/auth/local-credential")).token;
  const owner = (await api("/api/gateway/workspaces")).active_workspace;
  headers["X-Backyard-Workspace-Id"] = owner.workspace_id;
  headers["X-Backyard-Target-Gateway-Id"] = owner.gateway_id;
  if (!evidence.target) {
    const { session_id, thread_id } = await api("/api/v1/sessions", { agent_id: "default" });
    evidence.target = { ...owner, session_id, thread_id };
  }
  const { gateway_id, workspace_id, session_id, thread_id } = evidence.target;
  assert.equal(owner.workspace_id, workspace_id);
  assert.equal(owner.gateway_id, gateway_id);
  const view = page.locator(`section.backyard-thread[data-workspace-id="${workspace_id}"][data-session-id="${session_id}"][data-thread-id="${thread_id}"]`);
  await expect(page.locator(`.native-session-navigation button[data-session-id="${session_id}"]`)).toBeVisible({ timeout: 30_000 });
  await command("_workbench.open", `backyard://${gateway_id}/workspace/${workspace_id}/resources/session/${session_id}/threads/${thread_id}`);
  await expect(view.getByTestId("composer-input")).toBeEditable({ timeout: 30_000 });
  return { page, api, view, command, name };
}

async function send({ page, view, api }, index) {
  stage("send-" + index);
  const { session_id, thread_id } = evidence.target;
  const responses = [{ label: "done-" + index, text: answer(index) }];
  if (index === 1) responses.unshift({ label: "read", reasoning: missing,
    calls: [{ id: "read_first", name: "read_file", arguments: { path: "readable.txt" } }] });
  const calls = await planChatCalls(session_id, thread_id, responses, "browser-chat-tool-loop-stub", process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  evidence.calls.push(...calls);
  await view.getByTestId("composer-input").fill(question(index));
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request().method() === "POST" && new URL(r.url()).pathname === `/api/v1/sessions/${session_id}/threads/${thread_id}/messages`),
    view.getByTestId("composer-send").click(),
  ]);
  const { request_id, data } = await response.json();
  assert(response.ok() && request_id && data?.job_id && data.turn_id);
  assert.equal(request_id, response.headers()["x-request-id"]);
  assert.equal(data.thread_id, thread_id);
  evidence.turns.push({ request_id, turn_id: data.turn_id, job_id: data.job_id });
  await expect.poll(async () => {
    const job = await api("/api/v1/jobs/" + data.job_id);
    if (job.status === "failed") throw new Error(JSON.stringify(job));
    return job.status;
  }, { timeout: 60_000 }).toBe("completed");
  await inspectLatest(view, index);
}

async function inspectLatest(view, index) {
  // 向前翻页时虚拟列表保留阅读位置，先通过工作台原操作回到最新消息。
  const jump = view.locator(".chat-jump-to-latest");
  if (await jump.isVisible()) await jump.press("Enter");
  await expect(turn(view, index)).toContainText(answer(index), { timeout: 30_000 });
}

async function inspect({ page, view, name }) {
  stage("inspect-" + name);
  await page.bringToFront();
  const first = turn(view, 1);
  const note = first.locator("[data-history-gap]");
  await view.locator(".chat-stream").hover({ position: { x: 20, y: 20 } });
  await expect.poll(async () => {
    await page.mouse.wheel(0, -1_000_000);
    return note.count();
  }, { timeout: 20_000 }).toBe(1);
  await expect(note).toHaveText("部分历史记录无法读取，已保留其余内容");
  await expect(first).toContainText(question(1));
  await expect(first).toContainText(answer(1));
  await expect(turn(view, 2)).toContainText(answer(2));
  // 只计可读取的工具调用和结果，损坏的思考不参与统计。
  await expect(first.locator(".chat-turn-activity")).toHaveAttribute("data-item-count", "2");
  await expect(view.locator(".chat-stream-shell")).toHaveAttribute("aria-busy", "false");
  const toggle = first.locator(".chat-turn-activity > .chat-process-header > button.chat-thinking-toggle");
  await toggle.focus();
  await expect(toggle).toBeFocused();
  if (await toggle.getAttribute("aria-expanded") !== "true") await page.keyboard.press("Enter");
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(first.locator(".chat-activity-group")).toBeVisible();
  await expect(note).toHaveCount(1);
  await expect(first).not.toContainText(missing);
  assert(await first.evaluate(element => Boolean(element.querySelector("[data-history-gap]")
    .compareDocumentPosition(element.querySelector(".chat-activity-group")) & Node.DOCUMENT_POSITION_FOLLOWING)));
  await view.screenshot({ path: artifact(name + "-expanded.png") });
  await toggle.press("Enter");
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(note).toBeVisible();
  await expect(view.locator("[data-history-gap]")).toHaveCount(1);
  await expect.poll(() => evidence.history.some(row => row.name === name && row.selection.direction === "before" &&
    row.requestId && row.requestId === row.bodyId && row.gaps?.length === 1 && row.gaps[0].item_id === evidence.damage.item)).toBe(true);
  return note;
}

async function themes(client, note) {
  stage("themes");
  const { page, view } = client;
  const settings = JSON.parse((await readSavedSettings(page))["/User/settings.json"] ?? "{}");
  for (const [theme, className] of [["Dark Modern", "vs-dark"], ["Light Modern", "vs"]]) {
    await writeUserSettings(client, { ...settings, "workbench.colorTheme": theme });
    await expect(page.locator(".monaco-workbench")).toHaveClass(new RegExp(`(?:^| )${className}(?: |$)`));
    await note.scrollIntoViewIfNeeded();
    const receipt = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
      "--cdp", "http://127.0.0.1:" + cdpPort, "--selector", `.backyard-thread[data-session-id="${evidence.target.session_id}"] .backyard-react-surface >> [data-history-gap]`], { timeout: 25_000 });
    await view.screenshot({ path: artifact(className + ".png") });
    evidence.contrast.push({ theme, ...receipt });
  }
  await page.setViewportSize({ width: 800, height: 850 });
  await note.scrollIntoViewIfNeeded();
  await expect(note).toBeInViewport();
  assert(await note.evaluate(el => el.scrollWidth <= el.clientWidth));
  await view.screenshot({ path: artifact("narrow.png") });
  await page.setViewportSize({ width: 1440, height: 850 });
}

try {
  const seed = await openClient("seed");
  for (let n = 1; n <= 6; n++) await send(seed, n);
  await closeClient("seed");
  stage("offline-damage");
  evidence.stop = await processControl("chat_backend", "stop");
  evidence.damage = await processControl("damage", JSON.stringify({ ...evidence.target, turn_id: evidence.turns[0].turn_id }));
  evidence.start = await processControl("chat_backend", "start");
  assert.notEqual(evidence.stop.pid, evidence.start.pid);
  const a = await openClient("a");
  await themes(a, await inspect(a));
  const b = await openClient("b");
  await inspect(b);
  stage("refresh");
  const beforeReload = evidence.history.length;
  await a.page.reload({ waitUntil: "domcontentloaded" });
  await expect(a.view.getByTestId("composer-input")).toBeEditable({ timeout: 30_000 });
  // 等刷新后的权威重读，避免把缓存里先展示的缺口当成恢复完成。
  await expect.poll(() => evidence.history.slice(beforeReload).some(row => row.name === "a"
    && row.requestId && row.requestId === row.bodyId && row.gaps?.some(gap => gap.item_id === evidence.damage.item)),
  { timeout: 30_000 }).toBe(true);
  await inspect(a);
  await send(a, 7);
  await inspectLatest(b.view, 7);
  await closeClient("a");
  await inspect(b);
  assert.deepEqual(evidence.pageErrors, []);
  stage("complete");
} catch (error) {
  evidence.error = error.stack;
  for (const [name, page] of clients) if (!page.isClosed()) await page.screenshot({ path: artifact(name + "-failed.png") });
  throw error;
} finally {
  await writeFile(artifact("browser-result.json"), JSON.stringify(evidence, null, 2));
  for (const name of clients.keys()) await closeClient(name);
  await browser.close();
}
