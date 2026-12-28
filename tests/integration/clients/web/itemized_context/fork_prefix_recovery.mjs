import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { mkdtemp, readFile, rename, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../../harness/js/run-context.mjs";
import { webSelectors } from "../../../../clients/selectors/web-selectors.mjs";
import { beginForkOperationDeadline, beginForkSubmissionDeadline, bindForkOperationDeadline,
  closeForkDeadlineWatchdog, planChatCalls, testControl,
  waitForForkOperation } from "../../../../support/e2e_control/browser_client.mjs";
import { openWorkbench, selectThread } from "../persistent_tasks/workbench.mjs";
import { openSessionThreads } from "../../../../support/workbench/session-navigation.mjs";

function requiredEnvironment(name) {
  const value = process.env[name];
  assert(value, `缺少环境变量 ${name}`);
  return value;
}

const baseUrl = requiredEnvironment("BACKYARD_BROWSER_BASE_URL");
const artifacts = requiredEnvironment("BACKYARD_BROWSER_ARTIFACT_ROOT");
const interactions = JSON.parse(requiredEnvironment("BACKYARD_BROWSER_MODEL_CASSETTES")).map(cassette => cassette.interactions[0]);
const prompts = ["较早提问：读取 README.md，保留完整工具上下文。", "后续提问：再次读取 README.md，供前缀排除核验。",
  "分支提问：仅沿用较早回答的上下文继续。"];
const replies = ["较早回答：保留这次工具结果。", "后续回答：不应进入较早分支。", "分支续聊：只使用较早的完整工具历史。"];
const resources = TestRunContext.fromTestFile(requiredEnvironment("BACKYARD_BROWSER_TEST_OWNER"));
const facts = { phase: "setup", prompts, modelCalls: [], sourceTurnIds: [], pageErrors: [], responses: [] };
let page;
let token;
let executionError;

async function responseBody(pathname, owner, data, method = data === undefined ? "GET" : "POST") {
  const sentRequestId = randomUUID();
  // 测试探针之间可能跨页面交互和 Backend 换代，每次主动释放探针自己的连接。
  const response = await page.request.fetch(new URL(pathname, baseUrl).href, {
    method,
    headers: { "X-Local-Token": token, "X-Request-ID": sentRequestId, Connection: "close",
      ...(owner ? { "X-Backyard-Target-Gateway-Id": owner.gatewayId, "X-Backyard-Workspace-Id": owner.workspaceId } : {}) },
    ...(data === undefined ? {} : { data }), timeout: 60_000,
  });
  try {
    const body = await response.json();
    const requestId = response.headers()["x-request-id"];
    assert.equal(requestId, sentRequestId);
    facts.responses.push({ path: pathname, status: response.status(), requestId });
    assert.equal(response.status(), 200, JSON.stringify(body));
    return { body, requestId };
  } finally { await response.dispose(); }
}

async function api(...args) {
  const { body, requestId } = await responseBody(...args);
  assert.equal(body.request_id, requestId);
  return body.data;
}

async function history(owner) {
  const data = await api(`/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/history`, owner, {
    direction: "tail", turns: 10, include: ["user", "text", "reasoning_detail", "tool_call", "tool_result", "final_response"],
  });
  assert.equal(data.thread_id, owner.threadId);
  assert.equal(data.has_more, false);
  assert(data.items.every(turn => turn.session_id === owner.sessionId
    && turn.source_view_id === data.source_view_id && turn.source_view_revision === data.source_view_revision));
  return data;
}

async function verifyVirtualBlankMenu(workspaceOwner, forkActions) {
  const created = await api("/api/v1/sessions", workspaceOwner, { title: "检查历史占位", agent_id: "default" });
  const owner = { ...workspaceOwner, sessionId: created.session_id, threadId: created.initial_thread_selection.thread_id };
  const prefix = `/api/v1/sessions/${owner.sessionId}`;
  const threadPath = `${prefix}/threads/${owner.threadId}`;
  // 首尾相隔足够多的已测量行，让第一轮确实离开正文保留范围。
  const messages = Array.from({ length: 9 }, (_, index) => ({
    label: `virtual-fork-${index}`,
    text: Array.from({ length: 18 }, (_, line) => `第 ${index + 1} 轮的正文段落 ${line + 1}。`).join("\n\n"),
  }));
  await planChatCalls(owner.sessionId, owner.threadId, messages, "browser-chat-tool-loop-stub",
    requiredEnvironment("BACKYARD_PREFIX_ENDPOINT"));
  const turns = [];
  for (const { label } of messages) {
    const accepted = await api(`${threadPath}/messages`, owner, {
      operation_id: `op_${randomUUID().replaceAll("-", "")}`, message: { content: label }, run: {},
    });
    assert(accepted.job_id, JSON.stringify(accepted));
    await expect.poll(async () => (await api(`/api/v1/jobs/${accepted.job_id}`, owner)).status,
      { timeout: 30_000 }).toBe("completed");
    turns.push(accepted);
  }

  const firstId = turns[0].turn_id;
  const viewport = page.viewportSize();
  await page.setViewportSize({ ...viewport, height: 620 });
  const thread = await selectThread(page, owner, 0);
  const transcript = thread.locator(".chat-transcript");
  const placeholder = thread.locator(`.chat-virtual-item[data-turn-id="${firstId}"][aria-busy="true"]`);
  const firstTurn = thread.locator(`.chat-turn[data-turn-id="${firstId}"]`);
  await expect(thread.locator(`.chat-turn[data-turn-id="${turns.at(-1).turn_id}"]`)).toBeVisible();
  const shell = thread.locator(".chat-stream-virtual-shell");

  const scrollTo = async top => {
    // 触发实际滚轮输入，让工作台退出自动跟随并建立用户的阅读位置。
    await transcript.hover();
    await page.mouse.wheel(0, top ? -6000 : 6000);
  };
  await expect(async () => {
    await scrollTo(true);
    await expect(firstTurn).toBeInViewport({ timeout: 800 });
  }).toPass({ timeout: 10_000 });
  await expect(shell).toHaveAttribute("data-turn-count", String(turns.length));
  await expect(shell).toHaveAttribute("data-first-turn-id", firstId);
  await expect(async () => {
    await scrollTo(false);
    await expect(firstTurn).toHaveCount(0, { timeout: 800 });
  }).toPass({ timeout: 10_000 });

  // 保留真实 HTTP 请求，只延后把该页正文交给消费者；不会改写其他历史请求。
  const historyGate = await page.evaluateHandle(({ path, turnId }) => {
    const original = window.fetch;
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    window.fetch = async (resource, options) => {
      const url = new URL(resource instanceof Request ? resource.url : resource, location.href);
      const response = await original.call(window, resource, options);
      if (url.pathname === path && typeof options?.body === "string") {
        const input = JSON.parse(options.body);
        if (input.direction === "around" && input.turn_ids?.includes(turnId)) await gate;
      }
      return response;
    };
    return () => { window.fetch = original; release(); };
  }, { path: `${threadPath}/history`, turnId: firstId });
  const firstBodyResponse = page.waitForResponse(response => {
    const request = response.request();
    if (request.method() !== "POST" || new URL(request.url()).pathname !== `${threadPath}/history`) return false;
    const input = request.postDataJSON();
    return input.direction === "around" && input.turn_ids?.includes(firstId);
  });
  // 场景中途失败时仍由浏览器上下文关闭来结束等待。
  firstBodyResponse.catch(() => {});
  const forkRequests = [];
  const noteFork = request => {
    if (new URL(request.url()).pathname.startsWith(`${prefix}/fork-`)) forkRequests.push(request.url());
  };
  page.on("request", noteFork);
  const readViewport = () => transcript.evaluate(element => ({
    top: element.scrollTop, height: element.clientHeight, scrollHeight: element.scrollHeight,
    rows: Array.from(element.querySelectorAll(".chat-virtual-item[data-turn-id]"), row => ({
      id: row.getAttribute("data-turn-id"), busy: row.getAttribute("aria-busy"),
    })),
  }));
  try {
    let bounds;
    await expect(async () => {
      await scrollTo(true);
      await expect.poll(() => transcript.evaluate(element => element.scrollTop), { timeout: 800 })
        .toBeLessThan(1);
      await expect(placeholder).toBeInViewport({ timeout: 800 });
      bounds = await placeholder.boundingBox({ timeout: 800 });
      const viewportBounds = await transcript.boundingBox({ timeout: 800 });
      assert(bounds?.height > 0 && viewportBounds?.height > 0);
      const top = Math.max(bounds.y, viewportBounds.y);
      const bottom = Math.min(bounds.y + bounds.height, viewportBounds.y + viewportBounds.height);
      assert(bottom > top);
      // 使用当前可见区域，避免 Playwright 为整个占位行重新滚动虚拟列表。
      await page.mouse.click(bounds.x + 4, top + Math.min((bottom - top) / 2, 12), { button: "right" });
      await expect(forkActions[0]).toBeDisabled({ timeout: 800 });
    }).toPass({ timeout: 10_000 });
    for (const action of forkActions) await expect(action).toBeDisabled();
    facts.virtualBlankViewportBeforeRelease = await readViewport();
    const response = await firstBodyResponse;
    assert(response.ok(), `历史补读失败：${response.status()}`);
    const data = (await response.json()).data;
    assert(data.items.some(turn => turn.turn_id === firstId));
    await historyGate.evaluate(release => release());
    // 正文补齐不会改写已经打开的菜单上界。
    for (const action of forkActions) await expect(action).toBeDisabled();
    await page.keyboard.press("Escape");
    await expect(async () => {
      await scrollTo(true);
      await expect(firstTurn).toBeInViewport({ timeout: 800 });
    }).toPass({ timeout: 10_000 });
    assert.deepEqual(forkRequests, []);
    return { firstId, bounds, turnCount: turns.length, forkRequestCount: forkRequests.length };
  } finally {
    facts.virtualBlankViewportAfterRelease = await readViewport();
    await historyGate.evaluate(release => release());
    await historyGate.dispose();
    page.off("request", noteFork);
    await page.keyboard.press("Escape");
    await page.setViewportSize(viewport);
  }
}

async function send(owner, thread, index, responses) {
  facts.modelCalls.push(...await testControl({ action: "plan_model", session_id: owner.sessionId,
    thread_id: owner.threadId, interactions: responses }));
  const responsePromise = page.waitForResponse(response => response.request().method() === "POST"
    && new URL(response.url()).pathname === `/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/messages`
    && response.request().headers()["x-backyard-workspace-id"] === owner.workspaceId);
  await thread.locator(webSelectors.composer).fill(prompts[index]);
  if (index === 2) await testControl({ action: "phase", operation_id: facts.modelCalls.at(-1),
    phase: "browser.successor.before_send" });
  await thread.locator(webSelectors.sendButton).click();
  const response = await responsePromise;
  const accepted = await response.json();
  assert.equal(response.status(), 200, JSON.stringify(accepted));
  assert.equal(response.headers()["x-request-id"], accepted.request_id);
  assert.equal(accepted.data.thread_id, owner.threadId);
  assert.equal(response.request().postDataJSON().message.content, prompts[index]);
  if (index === 2) facts.successorSendRequestId = accepted.request_id;
  const turn = thread.locator(`.chat-turn[data-turn-id="${accepted.data.turn_id}"]`);
  await expect(turn.getByText(replies[index], { exact: true })).toBeVisible({ timeout: 30_000 });
  await expect.poll(async () => (await api(`/api/v1/jobs/${accepted.data.job_id}`, owner)).status,
    { timeout: 30_000 }).toBe("completed");
  return accepted.data.turn_id;
}

async function openChild(owner) {
  await selectThread(page, facts.source, 0);
  const threads = await openSessionThreads(page, facts.source);
  await threads.locator(`.child-thread-item[data-thread-id="${owner.threadId}"] .child-thread-main`).click();
  const child = page.locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
  await expect(child.locator(webSelectors.composer)).toBeVisible();
  return child;
}

async function assertPrefixVisible(thread, turnId) {
  await expect(thread.locator(`.chat-turn[data-turn-id="${turnId}"]`).getByText(replies[0], { exact: true })).toBeVisible();
  await expect(thread.locator(`.chat-turn[data-turn-id="${facts.sourceTurnIds[1]}"]`)).toHaveCount(0);
  await expect(thread.getByText(replies[1], { exact: true })).toHaveCount(0);
}

async function verifyRunningToolForks(workspaceOwner, checkMenuThemes) {
  const created = await api("/api/v1/sessions", workspaceOwner, { title: "运行中工具分支", agent_id: "default" });
  const source = { ...workspaceOwner, sessionId: created.session_id, threadId: created.initial_thread_selection.thread_id };
  const section = owner => page.locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
  const sendMessage = async (owner, prompt) => {
    const pending = page.waitForResponse(response => response.request().method() === "POST"
      && new URL(response.url()).pathname === `/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/messages`);
    await section(owner).locator(webSelectors.composer).fill(prompt);
    await section(owner).locator(webSelectors.sendButton).click();
    const response = await pending;
    const payload = await response.json();
    assert.equal(response.status(), 200, JSON.stringify(payload));
    return payload.data;
  };
  const plan = (owner, responses) => planChatCalls(owner.sessionId, owner.threadId, responses,
    "browser-chat-tool-loop-stub", requiredEnvironment("BACKYARD_PREFIX_ENDPOINT"));
  const calls = ["running-b", "running-c"];
  const [model] = await plan(source, [
    { label: "running-tool-batch", calls: calls.map(id => ({ id, name: "read_file", arguments: { path: "README.md" } })) },
    { label: "running-tool-finished", text: "源工具批次已结算。" },
  ]);
  const gates = [
    { operation_id: `${model}:tool-call:${calls[0]}`, phase: "canonical.tool_result.before_commit" },
    { operation_id: `${model}:tool-call:${calls[1]}`, phase: "agent.tool.before_invoke" },
  ];
  const children = [];
  await page.reload({ waitUntil: "domcontentloaded" });
  await selectThread(page, source, 0);
  for (const gate of gates) await testControl({ action: "arm", ...gate });
  let sourceRun;
  try {
    sourceRun = await sendMessage(source, "并发读两次，接着等待分支。");
    await testControl({ action: "acknowledged", ...gates[1] });
    await testControl({ action: "acknowledged", ...gates[0] });
    const turn = section(source).locator(`.chat-turn[data-turn-id="${sourceRun.turn_id}"]`);
    const live = await api(`/api/v1/sessions/${source.sessionId}/turns/${sourceRun.turn_id}/message-stream/snapshot?thread_id=${source.threadId}`, source);
    const argumentIds = calls.map(call => {
      const itemId = live.tool_calls.find(tool => tool.tool_call_id === `${model}:tool-call:${call}`)?.arguments_anchor?.item_id;
      assert(itemId, `缺少工具 ${call} 的已提交参数 Item`);
      return itemId;
    });
    for (const [index, mode] of ["tool_call", "group", "blank", "tool_result"].entries()) {
      if (index) {
        await selectThread(page, source, 0);
        // 已挂载的历史会先显示；可编辑的 Composer 确认当前 Thread 的读写准入已恢复。
        await expect(section(source).locator(webSelectors.composer)).toBeEditable();
      }
      if (mode === "blank") {
        await testControl({ action: "release", ...gates[0] });
      }
      const toggle = turn.locator(".chat-turn-activity > .chat-process-header > .chat-thinking-toggle");
      if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
      const selectedCall = mode === "group" ? "running-c" : "running-b";
      const selectedItem = argumentIds[calls.indexOf(selectedCall)];
      const groupToggle = turn.locator(`.chat-activity-group > button[data-transcript-members*="${selectedItem}"]`);
      await expect(groupToggle).toBeVisible();
      const row = turn.locator(`.chat-tool-row[data-response-sources*="${selectedCall}"]`);
      const kind = mode === "tool_result" ? mode : "tool_call";
      const slot = kind === "tool_call" ? "tool_input" : "tool_output";
      const target = row.locator(`[data-transcript-node*='"slot":"${slot}"']`);
      const references = async () => JSON.parse(await row.getAttribute("data-response-sources") ?? "[]");
      let item, groupTail;
      if (mode === "group") {
        // 组标题和后端快照应引用相同的参数 Item，并保持并发组的调用顺序。
        const members = JSON.parse(await groupToggle.getAttribute("data-transcript-members"));
        const inputs = members.filter(member => member.slot === "tool_input");
        assert.deepEqual(inputs.map(({ source_ref }) => source_ref.id), argumentIds);
        groupTail = inputs.at(-1).source_ref.id;
      } else {
        await groupToggle.evaluate(button => {
          if (button.getAttribute("aria-expanded") === "false") button.click();
        });
        await expect.poll(async () => {
          const data = await row.evaluateAll(rows => rows[0]?.getAttribute("data-response-sources"));
          item = JSON.parse(data ?? "[]").find(part => part.kind === kind);
          return item?.source.fork_point?.view_id;
        }, { message: `等待 ${mode} 的已提交来源坐标` }).toBeTruthy();
      }
      if (!index) assert(!(await references()).some(part => part.kind === "tool_result"));
      const action = page.getByRole("menuitem", { name: mode === "group" ? "整组参数 · 分支到子线程" : "分支到子线程", exact: true });
      if (mode === "group") {
        await checkMenuThemes("fork-group", async () => {
          await groupToggle.focus();
          await expect(groupToggle).toBeFocused();
          await page.keyboard.press("Shift+F10");
          await expect(action).toBeEnabled();
        });
      } else if (mode === "blank") {
        // B 的结果已经归入同一张卡，侧边留白仍应以 B 的调用为上界。
        await expect.poll(async () => (await references()).some(part => part.kind === "tool_result")).toBe(true);
        const heading = row.locator(".chat-tool-summary");
        await heading.scrollIntoViewIfNeeded();
        const bounds = await heading.boundingBox();
        assert(bounds);
        const left = await section(source).locator(".chat-transcript").evaluate(element =>
          element.getBoundingClientRect().left + element.clientLeft);
        assert(left + 8 < bounds.x, "工具行左侧需要有留白");
        await page.mouse.click(left + 8, bounds.y + bounds.height / 2, { button: "right" });
      } else {
        if (await target.count() === 0) await row.locator(".chat-tool-summary").click();
        if (mode === "tool_result") {
          await target.focus();
          await expect(target).toBeFocused();
          await target.press("Shift+F10");
        } else await target.click({ button: "right" });
      }
      await expect(action, `分支菜单 ${mode} · ${JSON.stringify((await references()).map(({ kind, source }) => ({ kind, source }))) }`).toBeEnabled();
      let deadline, submitted;
      const forkPath = `/api/v1/sessions/${source.sessionId}/fork-context`;
      const isCreate = response => new URL(response.url()).pathname === forkPath;
      await page.route(url => url.pathname === forkPath, async route => {
        submitted = route.request().postDataJSON();
        deadline = await beginForkOperationDeadline({
          target: JSON.stringify([source.gatewayId, source.workspaceId, source.sessionId]),
          operationKey: submitted.idempotency_key,
        });
        await route.continue();
      }, { times: 1 });
      let fork;
      try {
        const [response] = await Promise.all([page.waitForResponse(isCreate, { timeout: 60_000 }), action.click({ delay: 120 })]);
        assert(deadline);
        const payload = await waitForForkOperation(response.json(), deadline, "运行中工具 Item 分支");
        assert.equal(response.status(), 200, JSON.stringify(payload));
        fork = payload.data;
      } finally { await deadline?.complete(); }
      assert.equal(fork.anchor_item_id, groupTail ?? item.source.item_id);
      assert.equal(fork.source_view_id, mode === "group" ? submitted.source_view_id : item.source.fork_point.view_id);
      const child = { ...source, threadId: fork.thread_id };
      if (!(await section(child).locator(webSelectors.composer).isVisible())) {
        const list = await openSessionThreads(page, source);
        await list.locator(`.child-thread-item[data-thread-id="${child.threadId}"] .child-thread-main`).click();
      }
      const frozenTurn = section(child).locator('.chat-turn-activity[data-status-kind="truncated"]');
      const inspectFrozenTurn = async () => {
        await expect(frozenTurn.getByText("本轮保留到分支点", { exact: true })).toBeVisible();
        await expect(frozenTurn.locator(".chat-activity-duration")).toHaveCount(0);
      };
      if (!index) await checkMenuThemes("fork-truncated-turn", inspectFrozenTurn,
        ".backyard-react-surface >> .chat-turn-activity[data-status-kind=truncated]");
      else await inspectFrozenTurn();
      const [call] = await plan(child, [{ label: `running-tool-child-${index}`, text: "分支回复完成。" }]);
      const run = await sendMessage(child, "沿截点继续。");
      await Promise.all([
        expect(section(child).getByText("分支回复完成。", { exact: true })).toBeVisible({ timeout: 30_000 }),
        expect.poll(async () => (await api(`/api/v1/jobs/${run.job_id}`, child)).status,
          { timeout: 30_000 }).toBe("completed"),
      ]);
      const snapshot = await history(child);
      const projected = snapshot.items[0].response_items;
      const resultCount = Number(mode === "tool_result");
      const results = projected.filter(part => part.kind === "tool_result");
      assert.equal(results.length, resultCount);
      if (resultCount) assert(results[0].result?.includes("# 统一测试工作区"));
      assert.equal(projected.filter(part => part.kind === "tool_call").length, mode === "group" ? 2 : resultCount + 1);
      assert.equal((await api(`/api/v1/jobs/${sourceRun.job_id}`, source)).status, "running");
      children.push({ child, call, snapshot });
    }
  } finally {
    for (const gate of gates) await testControl({ action: "release", ...gate });
  }
  await expect.poll(async () => (await api(`/api/v1/jobs/${sourceRun.job_id}`, source)).status,
    { timeout: 45_000 }).toBe("completed");
  await page.reload({ waitUntil: "domcontentloaded" });
  for (const { child, snapshot } of children) {
    await selectThread(page, source, 0);
    const list = await openSessionThreads(page, source);
    await list.locator(`.child-thread-item[data-thread-id="${child.threadId}"] .child-thread-main`).click();
    await expect(section(child).getByText("分支回复完成。", { exact: true })).toBeVisible();
    const inherited = (await history(child)).items[0];
    assert.equal(inherited.status, "truncated");
    assert.deepEqual(inherited.response_items, snapshot.items[0].response_items);
  }
  return children.map(({ call }) => call);
}

async function createBranch(source, parentId, anchorItemId, relationship) {
  const forkSourcePath = `/api/v1/sessions/${source.sessionId}/fork-source-point`;
  const forkCreatePath = `/api/v1/sessions/${source.sessionId}/fork-context`;
  const forkDestination = JSON.stringify([source.gatewayId, source.workspaceId, source.sessionId]);
  const query = new URLSearchParams({ thread_id: parentId, item_id: anchorItemId, quick: "true" });
  const point = await api(`${forkSourcePath}?${query}`, source);
  const idempotency_key = randomUUID();
  const deadline = await beginForkOperationDeadline({ target: forkDestination, operationKey: idempotency_key });
  try {
    return await waitForForkOperation(api(forkCreatePath, source, {
      idempotency_key, mode: "view_prefix_fork", title: "同名分支",
      source_uri: point.source_uri, target_container_uri: point.child_container_uri,
      source_view_id: point.source_view_id, anchor_item_id: point.anchor_item_id,
      ...(relationship ? { relationship } : {}),
    }), deadline, "创建删除验收分支");
  } finally { await deadline.complete(); }
}

async function verifySharedForkDeletion(source, earlier, anchorItemId, completedAnchorItemId, checkMenuThemes) {
  facts.phase = "delete-shared-fork-tree";
  const forkBranch = (threadId, relationship) => createBranch(source, threadId, anchorItemId, relationship);
  const forkCreatePath = `/api/v1/sessions/${source.sessionId}/fork-context`;
  const forkDestination = JSON.stringify([source.gatewayId, source.workspaceId, source.sessionId]);
  const isForkCreate = response => new URL(response.url()).pathname === forkCreatePath;
  const editor = await selectThread(page, source, 0);
  const bubble = editor.locator(`.chat-turn[data-turn-id="${earlier.turn_id}"] .chat-response-bubble`)
    .filter({ hasText: replies[0] });
  await expect.poll(async () => {
    const refs = await bubble.getAttribute("data-response-sources");
    return refs ? JSON.parse(refs).map(part => part.source.item_id) : [];
  }).toContain(anchorItemId);
  const customFork = page.getByRole("menuitem", { name: "分支选项…", exact: true });
  const forkDialog = page.getByRole("dialog", { name: "创建上下文分支" });
  const openCompletedRange = async () => {
    await expect(async () => {
      await bubble.click({ button: "right", timeout: 800 });
      await expect(customFork).toBeEnabled({ timeout: 800 });
    }).toPass({ timeout: 10_000 });
    await customFork.click({ delay: 120 });
    await forkDialog.getByRole("combobox", { name: "复制范围" }).selectOption("last_completed_turn_fork");
    await expect(forkDialog.getByText(/复制的历史可能再次发给模型.*不会继承原线程的团队权限/)).toBeVisible();
    await forkDialog.locator("summary").filter({ hasText: "高级" }).click();
    await expect(forkDialog.getByRole("checkbox", { name: "创建独立副本" })).not.toBeChecked();
    await expect(forkDialog.getByRole("button", { name: "创建分支", exact: true })).toBeEnabled();
  };
  await checkMenuThemes("fork-completed-range", openCompletedRange,
    ".backyard-react-surface >> .session-context-fork-dialog", () => page.keyboard.press("Escape"));
  await forkDialog.getByLabel("目标名称", { exact: true }).fill("同名分支");
  let rootDeadline = await beginForkSubmissionDeadline({ target: forkDestination });
  await page.route(url => url.pathname === forkCreatePath, async route => {
    const request = route.request().postDataJSON();
    assert.equal(request.mode, "last_completed_turn_fork");
    assert.equal(request.relationship, undefined);
    rootDeadline = await bindForkOperationDeadline(rootDeadline, request.idempotency_key);
    await route.continue();
  }, { times: 1 });
  let root;
  try {
    const [response] = await waitForForkOperation(Promise.all([
      page.waitForResponse(isForkCreate),
      forkDialog.getByRole("button", { name: "创建分支", exact: true }).click(),
    ]), rootDeadline, "高级入口共享最近完成轮");
    const payload = await response.json();
    assert.equal(response.status(), 200, JSON.stringify(payload));
    assert.equal(payload.data.anchor_item_id, completedAnchorItemId);
    root = payload.data;
  } finally {
    await rootDeadline.complete();
  }
  const middle = await forkBranch(root.thread_id);
  const leaf = await forkBranch(middle.thread_id);
  const detached = await forkBranch(source.threadId, "detached");
  const route = threadId => `/api/v1/sessions/${source.sessionId}/threads/${threadId}`;
  const leafSelection = await api(`${route(leaf.thread_id)}/selection`, source);
  await api(`${route(leaf.thread_id)}/archival`, source, {
    archived: true, operation_id: `op_${randomUUID().replaceAll("-", "")}`,
    expected_session_node_revision: leafSelection.session_node_revision,
    expected_thread_catalog_revision: leafSelection.thread_catalog_revision,
  }, "PUT");
  // 留在主 Thread 的列表上，删除分支时它自己的资源区会切换到已删除状态。
  await selectThread(page, source, 0);
  const panel = await openSessionThreads(page, source);
  const row = threadId => panel.locator(`article[data-thread-id="${threadId}"] .child-thread-main`);
  const deletion = page.getByRole("menuitem", { name: "删除线程", exact: true });
  const dialog = page.getByRole("dialog", { name: "删除以下依赖此线程历史的分支？" });
  const cancel = () => dialog.getByRole("button", { name: "取消", exact: true }).click();
  const submitDelete = (trigger, threadId = root.thread_id) => Promise.all([
    page.waitForResponse(response => response.request().method() === "PUT"
      && new URL(response.url()).pathname === `${route(threadId)}/deletion`),
    trigger(),
  ]).then(async ([response]) => {
    const receipt = await response.json();
    assert.equal(response.status(), 200, JSON.stringify(receipt));
    assert.equal(response.headers()["x-request-id"], receipt.request_id);
    return receipt;
  });
  const deleteFromMenu = async threadId => {
    await row(threadId).press("Shift+F10");
    await expect(deletion).toBeVisible();
    await page.keyboard.press("End");
    await expect(deletion).toBeFocused();
    return submitDelete(() => page.keyboard.press("Enter"), threadId);
  };
  const waitForDeleteCompletion = async receipt => {
    const { thread_id, operation_id } = receipt.data;
    await expect.poll(async () => (await api(
      `${route(thread_id)}/deletion?operation_id=${operation_id}`, source,
    )).state).toBe("completed");
    await expect(panel.getByRole("status").filter({ hasText: "线程已删除" })).toBeVisible();
  };
  const preview = async () => {
    const { request_id, data } = await deleteFromMenu(root.thread_id);
    assert.equal(data.state, "confirmation_required");
    assert.deepEqual(data.impact_tree.map(node => [node.thread_id, node.parent_thread_id]), [
      [root.thread_id, null], [middle.thread_id, root.thread_id], [leaf.thread_id, middle.thread_id],
    ]);
    await expect(dialog.locator("li")).toHaveCount(3);
    await expect(dialog.locator("li > ul > li > ul > li")).toContainText("同名分支");
    return { request_id, data };
  };
  await checkMenuThemes("fork-delete-tree", preview, ".backyard-react-surface >> .workspace-action-dialog[open]", cancel);
  await cancel();
  await expect(row(root.thread_id)).toBeVisible();
  await expect(row(middle.thread_id)).toBeVisible();
  const confirmedPreview = await preview();
  const rootSelection = await api(`${route(root.thread_id)}/selection`, source);
  const tokenFile = requiredEnvironment("BACKYARD_PREFIX_TEST_TOKEN_FILE");
  const originalToken = await readFile(tokenFile);
  const temporaryTokenFile = `${tokenFile}.${randomUUID()}`;
  const replaceToken = async content => {
    await writeFile(temporaryTokenFile, content, { mode: 0o600, flag: "wx" });
    await rename(temporaryTokenFile, tokenFile);
  };
  const revokedOperation = `op_${randomUUID().replaceAll("-", "")}`;
  const revokedRequestId = randomUUID();
  await replaceToken(`${randomUUID()}\n`);
  try {
    const denied = await page.request.put(new URL(`${route(root.thread_id)}/deletion`, baseUrl).href, {
      headers: { "X-Local-Token": token, "X-Request-ID": revokedRequestId, Connection: "close",
        "X-Backyard-Target-Gateway-Id": source.gatewayId, "X-Backyard-Workspace-Id": source.workspaceId },
      data: { operation_id: revokedOperation, preview_operation_id: confirmedPreview.data.operation_id,
        expected_session_node_revision: rootSelection.session_node_revision,
        expected_thread_catalog_revision: rootSelection.thread_catalog_revision },
    });
    assert.equal(denied.status(), 401);
    assert.equal(denied.headers()["x-request-id"], revokedRequestId);
    await denied.dispose();
  } finally {
    await replaceToken(originalToken);
  }
  assert.equal(await api(`${route(root.thread_id)}/deletion?operation_id=${revokedOperation}`, source), null);

  const added = await forkBranch(middle.thread_id);
  const confirmDelete = () => dialog.getByRole("button", { name: "删除线程", exact: true }).click();
  const changed = await submitDelete(confirmDelete);
  assert.equal(changed.data.state, "confirmation_required");
  assert.equal(changed.data.impact_tree.length, 4);
  assert.equal(changed.data.impact_tree.find(node => node.thread_id === added.thread_id)?.parent_thread_id, middle.thread_id);
  await expect(dialog.locator("li")).toHaveCount(4);
  await expect(row(root.thread_id)).toBeVisible();
  const receipt = await submitDelete(confirmDelete);
  assert.equal(receipt.data.state, "deleting");
  await expect(row(root.thread_id)).toHaveCount(0);
  await expect(row(middle.thread_id)).toHaveCount(0);
  await expect(row(detached.thread_id)).toBeVisible();
  await waitForDeleteCompletion(receipt);
  const detachedHistory = await history({ ...source, threadId: detached.thread_id });
  assert.equal(detachedHistory.items[0].turn_id, earlier.turn_id);
  const cascade = facts.cascadeDeletion = { preview: confirmedPreview, revokedRequestId, changed, receipt,
    detachedThreadId: detached.thread_id };
  facts.phase = "block-shared-fork-deletion";
  const blockedRoot = await forkBranch(source.threadId);
  const blockedChild = await forkBranch(blockedRoot.thread_id);
  const pinned = await forkBranch(blockedChild.thread_id, "pinned");
  const blocked = cascade.blocked = await deleteFromMenu(blockedRoot.thread_id);
  assert.equal(blocked.data.state, "rejected");
  assert.equal(blocked.data.error_code, "fork_retention");
  await expect(panel.getByRole("alert").filter({ hasText: "仍被 Fork 保留" })).toBeVisible();
  await expect(row(blockedRoot.thread_id)).toBeVisible();
  await expect(row(blockedChild.thread_id)).toBeVisible();
  assert.equal((await history({ ...source, threadId: pinned.thread_id })).items[0].turn_id, earlier.turn_id);
  facts.phase = "release-shared-fork-retention";
  const removedPinned = cascade.removedPinned = await deleteFromMenu(pinned.thread_id);
  assert.equal(removedPinned.data.state, "deleting");
  await waitForDeleteCompletion(removedPinned);
  await expect(row(pinned.thread_id)).toHaveCount(0);
  const unblocked = cascade.unblocked = await deleteFromMenu(blockedRoot.thread_id);
  assert.equal(unblocked.data.state, "confirmation_required");
  assert.deepEqual(unblocked.data.impact_tree.map(node => node.thread_id), [blockedRoot.thread_id, blockedChild.thread_id]);
  const released = cascade.released = await submitDelete(confirmDelete, blockedRoot.thread_id);
  assert.equal(released.data.state, "deleting");
  await waitForDeleteCompletion(released);
  await expect(row(blockedRoot.thread_id)).toHaveCount(0);
  await expect(row(blockedChild.thread_id)).toHaveCount(0);
}

try {
  const profile = await mkdtemp(join(tmpdir(), "fork-prefix-"));
  const context = await chromium.launchPersistentContext(profile, {
    executablePath: requiredEnvironment("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
    headless: true, viewport: { width: 1600, height: 1100 }, args: ["--remote-debugging-port=0"],
  });
  resources.addCleanup("前缀分支 context", () => context.close());
  resources.addCleanup("fork 监督器", () => closeForkDeadlineWatchdog());
  await context.tracing.start({ screenshots: true, snapshots: false, sources: false });
  resources.addCleanup("前缀分支 trace", () => context.tracing.stop({ path: join(artifacts, "browser-trace.zip") }));
  page = context.pages()[0];
  page.on("pageerror", error => facts.pageErrors.push(String(error)));
  await openWorkbench(page, baseUrl);
  token = await page.evaluate(async () => {
    const response = await fetch('/api/gateway/auth/local-credential');
    if (!response.ok) throw new Error(`本机凭据读取失败：${response.status}`);
    return (await response.json()).data.token;
  });
  const registry = await api("/api/gateway/workspaces");
  const active = registry.active_workspace;
  const workspaceOwner = { gatewayId: active.gateway_id, workspaceId: active.workspace_id };
  assert.equal((await api("/api/gateway/health")).gateway_id, workspaceOwner.gatewayId);
  const [cdpPort] = (await readFile(join(profile, "DevToolsActivePort"), "utf8")).split("\n");
  const checkMenuThemes = async (name, openMenu, selector = ".monaco-menu", closeMenu = () => page.keyboard.press("Escape")) => {
    const dark = () => page.locator(".monaco-workbench").first().evaluate(element => element.classList.contains("vs-dark"));
    let currentDark = await dark();
    for (let index = 0; index < 2; index += 1) {
      await openMenu();
      const { stdout, stderr } = await promisify(execFile)("bun", [
        "run", "check:theme-contrast", "--", page.url(), "--cdp", `http://127.0.0.1:${cdpPort}`,
        "--selector", selector,
      ], { timeout: 25_000 });
      await writeFile(join(artifacts, `${name}-menu-contrast-${currentDark ? "dark" : "light"}.log`), stdout + stderr);
      if (index === 0) {
        await closeMenu();
        await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.toggleLightDarkThemes"));
        await expect.poll(dark).toBe(!currentDark);
        currentDark = !currentDark;
      }
    }
  };
  const forkAction = page.getByRole("menuitem", { name: "分支到子线程", exact: true });
  const sessionForkAction = page.getByRole("menuitem", { name: "分支到子会话", exact: true });
  const deletionOnly = process.argv[2] === "deletion";
  if (!deletionOnly) {
    facts.phase = "virtual-history-blank";
    facts.virtualBlankMenu = await verifyVirtualBlankMenu(workspaceOwner, [forkAction, sessionForkAction]);
  }
  const workspace = await api("/api/v1/workspace", workspaceOwner);
  const created = await api("/api/v1/sessions", workspaceOwner, { title: "较早工具回答的前缀分支", agent_id: "default" });
  assert.equal(created.workspace_id, workspaceOwner.workspaceId);
  const main = created.initial_thread_selection;
  assert.equal(main.model_plan_id, "default");
  const source = { ...workspaceOwner, sessionId: created.session_id, threadId: main.thread_id };
  assert.equal(workspace.workspace_id, source.workspaceId);
  facts.source = source;
  facts.phase = "source-product-turns";
  await page.reload({ waitUntil: "domcontentloaded" });
  let thread = await selectThread(page, source, 0);
  facts.sourceTurnIds.push(await send(source, thread, 0, interactions.slice(0, 2)));
  const singleTurnHistory = await history(source);
  assert.deepEqual(singleTurnHistory.items.map(turn => turn.turn_id), facts.sourceTurnIds);
  const earlier = singleTurnHistory.items[0];
  const finalPart = earlier.response_items.find(part => part.kind === "final_text" && part.final);
  assert(finalPart?.source.item_id, "较早回答必须有来自真实执行的稳定 canonical item");
  const forkSourcePath = `/api/v1/sessions/${source.sessionId}/fork-source-point`;
  if (deletionOnly) {
    facts.sourceTurnIds.push(await send(source, thread, 1, interactions.slice(2, 4)));
    const tail = (await history(source)).items.at(-1);
    const completedAnchor = tail.response_items.find(part => part.kind === "final_text" && part.final);
    assert(completedAnchor?.source.item_id);
    await page.reload({ waitUntil: "domcontentloaded" });
    await verifySharedForkDeletion(source, earlier, finalPart.source.item_id, completedAnchor.source.item_id, checkMenuThemes);
  } else {
    await verifyPrefixRecovery({ source, workspaceOwner, thread, singleTurnHistory, earlier, finalPart,
      forkSourcePath, forkAction, sessionForkAction, checkMenuThemes });
  }
  assert.deepEqual(facts.pageErrors, []);
  facts.phase = "complete";
} catch (error) {
  executionError = error;
  facts.error = String(error);
  if (page) {
    try { await page.screenshot({ path: join(artifacts, "fork-prefix-failure.png"), fullPage: true }); }
    catch (diagnosticError) { executionError = new AggregateError([error, diagnosticError], "前缀分支执行及截图均失败"); }
  }
} finally {
  const failures = executionError ? [executionError] : [];
  try { await resources.close(); } catch (error) { failures.push(error); }
  try { await writeFile(join(artifacts, "fork-prefix-result.json"), JSON.stringify(facts, null, 2)); }
  catch (error) { failures.push(error); }
  if (failures.length) throw new AggregateError(failures, "前缀分支验收失败，详见原始回执");
}

async function verifyPrefixRecovery({ source, workspaceOwner, thread, singleTurnHistory, earlier, finalPart,
  forkSourcePath, forkAction, sessionForkAction, checkMenuThemes }) {
  const preflightSamples = async (sourceHistory) => {
    const query = new URLSearchParams({
      thread_id: source.threadId, source_view_id: earlier.source_view_id,
      source_view_revision: String(earlier.source_view_revision),
      upper_bound_item_id: finalPart.source.item_id, quick: "true",
    });
    const sample = async () => {
      const start = performance.now();
      const { body, requestId } = await responseBody(`${forkSourcePath}?${query}`, source);
      assert.equal(body.request_id, requestId);
      assert.equal(body.data.anchor_item_id, finalPart.source.item_id);
      assert.equal(body.data.source_view_id, earlier.source_view_id);
      return { ms: performance.now() - start, requestId };
    };
    const warmup = await sample();
    const samples = [];
    for (let i = 0; i < 20; i += 1) samples.push(await sample());
    const sorted = samples.map(sample => sample.ms).sort((a, b) => a - b);
    return { turns: sourceHistory.items.length, warmup, samples, p95Ms: sorted[18], maxMs: sorted[19] };
  };
  facts.forkTiming = { beforeAppend: await preflightSamples(singleTurnHistory) };
  facts.phase = "earlier-prefix-fork";
  // 重开线程让界面读取这次验收所固定的历史视图。实时响应可来自同一
  // 修订下更早的已提交 view，单独读取最新历史不能证明它当时展示的 view。
  await page.reload({ waitUntil: "domcontentloaded" });
  thread = await selectThread(page, source, 0);
  const forkCreatePath = `/api/v1/sessions/${source.sessionId}/fork-context`;
  const reads = facts.forkSourceRequests = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname === forkSourcePath) reads.push(url.search);
  });
  const earlierTurn = thread.locator(`.chat-turn[data-turn-id="${earlier.turn_id}"]`);
  const bubble = earlierTurn.locator(".chat-response-bubble")
    .filter({ hasText: replies[0] });
  const customFork = page.getByRole("menuitem", { name: "分支选项…", exact: true });
  await expect.poll(async () => {
    const refs = await bubble.getAttribute("data-response-sources");
    return refs ? JSON.parse(refs).map(part => part.source.item_id) : [];
  }).toContain(finalPart.source.item_id);
  await expect(bubble).toHaveAttribute("aria-haspopup", "menu");
  await expect(async () => {
    await bubble.focus({ timeout: 800 });
    await expect(bubble).toBeFocused({ timeout: 800 });
    await page.keyboard.press("Shift+F10");
    await expect(customFork).toBeEnabled({ timeout: 800 });
  }).toPass({ timeout: 10_000 });
  await page.keyboard.press("Escape");
  const activity = earlierTurn.locator(".chat-turn-activity");
  const toggle = activity.locator(":scope > .chat-process-header > .chat-thinking-toggle");
  if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
  for (const group of await activity.locator(".chat-activity-group > button").all()) {
    if (await group.getAttribute("aria-expanded") === "false") await group.click();
  }
  await activity.locator(".chat-tool-row.is-complete").click({ button: "right" });
  await expect(customFork).toBeVisible();
  await page.keyboard.press("Escape");
  const clickTranscriptBlank = async (y, beforeX = Infinity) => {
    const bounds = await thread.locator(".chat-transcript").evaluate((element, point) => {
      const rect = element.getBoundingClientRect();
      const top = rect.top + element.clientTop;
      const left = rect.left + element.clientLeft;
      const innerRight = left + element.clientWidth;
      const x = point.beforeX === null ? left + 2 : (left + Math.min(point.beforeX, innerRight)) / 2;
      const hit = element.getRootNode().elementFromPoint(x, point.y);
      return { x, left, top, bottom: top + element.clientHeight,
        blank: !!hit && element.contains(hit) && !hit.closest("[data-transcript-node]") };
    }, { y, beforeX: Number.isFinite(beforeX) ? beforeX : null });
    assert(y >= bounds.top && y < bounds.bottom && bounds.x > bounds.left && bounds.x < beforeX && bounds.blank,
      JSON.stringify({ y, beforeX, bounds }));
    await page.mouse.click(bounds.x, y, { button: "right" });
  };
  const openBlankMenu = () => expect(async () => {
    // Locator 的 actionability 会在历史重挂载时重试；坐标保持在正文同一行的侧边留白。
    await bubble.click({ trial: true, timeout: 800 });
    const textRect = await bubble.boundingBox();
    assert(textRect);
    await clickTranscriptBlank(textRect.y + textRect.height / 2, textRect.x);
    await expect(forkAction).toBeEnabled({ timeout: 800 });
    await expect(sessionForkAction).toBeEnabled({ timeout: 800 });
    await expect(customFork).toHaveCount(0);
  }).toPass({ timeout: 10_000 });
  await checkMenuThemes("fork", openBlankMenu);
  assert.equal(reads.length, 0, "只打开菜单不请求来源预检");
  const isForkSource = value => new URL(value.url()).pathname === forkSourcePath;
  const isForkCreate = value => new URL(value.url()).pathname === forkCreatePath;
  const unexpectedCreates = [];
  const recordCreate = request => { if (isForkCreate(request)) unexpectedCreates.push(request.url()); };
  page.on("request", recordCreate);
  await page.route(url => url.pathname === forkSourcePath, async route => {
    const url = new URL(route.request().url());
    assert.equal(url.searchParams.get("upper_bound_item_id"), finalPart.source.item_id);
    url.searchParams.set("upper_bound_item_id", "missing-fork-boundary");
    await route.continue({ url: url.href });
  }, { times: 1 });
  const [rejected] = await Promise.all([
    page.waitForResponse(isForkSource),
    forkAction.click({ delay: 120 }),
  ]);
  const rejection = await rejected.json();
  assert.equal(rejected.status(), 400, JSON.stringify(rejection));
  const rejectionToast = page.locator(".notifications-toasts .notification-toast")
    .filter({ hasText: "空白处上界不属于实际展示的来源 view" });
  await expect(rejectionToast).toBeVisible();
  assert.deepEqual(unexpectedCreates, []);
  page.off("request", recordCreate);
  facts.rejectedUpperBound = { status: rejected.status(), requestId: rejected.headers()["x-request-id"], body: rejection };
  // 负例的错误通知会常驻右上角，关闭已核对的这一条，避免挡住后续会话资源按钮。
  await rejectionToast.hover();
  await rejectionToast.locator(".codicon-notifications-clear").click();
  await expect(rejectionToast).toBeHidden();
  const viewport = page.viewportSize();
  await page.setViewportSize({ ...viewport, height: 540 });
  await openBlankMenu();
  // 另一端经同一 Gateway 追加完整一轮，不碰当前 Workbench 焦点。
  facts.modelCalls.push(...await testControl({ action: "plan_model", session_id: source.sessionId,
    thread_id: source.threadId, interactions: interactions.slice(2, 4) }));
  const appended = await api(`/api/v1/sessions/${source.sessionId}/threads/${source.threadId}/messages`, source, {
    operation_id: `op_${randomUUID().replaceAll("-", "")}`, message: { content: prompts[1] }, run: {},
  });
  facts.sourceTurnIds.push(appended.turn_id);
  await expect(thread.locator(`.chat-turn[data-turn-id="${appended.turn_id}"]`))
    .toContainText(replies[1], { timeout: 30_000 });
  await expect.poll(async () => (await api(`/api/v1/jobs/${appended.job_id}`, source)).status,
    { timeout: 30_000 }).toBe("completed");
  const before = await history(source);
  assert.deepEqual(before.items.map(turn => turn.turn_id), facts.sourceTurnIds);
  assert.notEqual(before.source_view_id, singleTurnHistory.source_view_id);
  facts.forkTiming.afterAppend = await preflightSamples(before);
  const transcript = thread.locator(".chat-transcript");
  await expect.poll(() => transcript.evaluate(element => element.scrollHeight - element.clientHeight))
    .toBeGreaterThan(1);
  const scroll = await transcript.evaluate(element => {
    const before = element.scrollTop;
    const limit = element.scrollHeight - element.clientHeight;
    const target = before < limit / 2 ? limit : 0;
    element.scrollTo({ top: target, behavior: "instant" });
    return { before, target, limit };
  });
  await expect.poll(() => transcript.evaluate(element => element.scrollTop))
    .not.toBe(scroll.before);
  facts.openMenuScroll = { ...scroll, after: await transcript.evaluate(element => element.scrollTop) };
  await expect(forkAction).toBeEnabled();
  facts.sourceHistory = before;
  let deadline;
  await page.route(url => url.pathname === forkCreatePath, async route => {
    facts.forkRequest = route.request().postDataJSON();
    deadline = await beginForkOperationDeadline({ target: JSON.stringify([source.gatewayId, source.workspaceId, source.sessionId]),
      operationKey: facts.forkRequest.idempotency_key });
    await route.continue();
  }, { times: 1 });
  const response = page.waitForResponse(isForkCreate, { timeout: 60_000 });
  let fork;
  const forkConfirmedAt = performance.now();
  try {
    // 原生 Workbench 菜单打开后延迟绑定 mouseup，防止打开它的右键误触发。
    const [created, preflight] = await Promise.all([
      response,
      page.waitForResponse(isForkSource).then(async value => {
        const payload = await value.json();
        assert.equal(value.status(), 200, JSON.stringify(payload));
        return {
          ...payload.data,
          timing: {
            ms: performance.timeOrigin + performance.now() - value.request().timing().startTime,
            requestId: payload.request_id,
          },
        };
      }),
      forkAction.click({ delay: 120 }),
    ]);
    assert(deadline);
    const payload = await waitForForkOperation(created.json(), deadline, "较早回答前缀发布");
    facts.forkTiming.createToPublished = {
      ms: performance.now() - forkConfirmedAt, requestId: payload.request_id,
      preflightMs: preflight.timing.ms, preflightRequestId: preflight.timing.requestId,
    };
    assert.equal(created.status(), 200, JSON.stringify(payload));
    assert.equal(created.headers()["x-request-id"], payload.request_id);
    fork = payload.data;
    const request = facts.forkRequest;
    assert.equal(reads.length, 2);
    const query = new URLSearchParams(reads[1]);
    assert.equal(query.get("thread_id"), source.threadId);
    assert.equal(query.get("source_view_id"), earlier.source_view_id);
    assert.equal(query.get("upper_bound_item_id"), finalPart.source.item_id);
    facts.forkPreflight = preflight;
    assert.deepEqual([request.source_view_id, request.anchor_item_id, request.anchor_mode],
      [preflight.source_view_id, preflight.anchor_item_id, preflight.resource_anchor_mode]);
    assert.equal(fork.anchor_item_id, finalPart.source.item_id);
    assert.deepEqual([fork.mode, fork.creation_kind, fork.source_view_id, fork.source_view_revision],
      [request.mode, request.creation_kind, request.source_view_id, request.source_view_revision]);
    assert.equal(fork.session.session_id, source.sessionId);
    assert.notEqual(fork.thread_id, source.threadId);
    const targetComposer = page.locator(`section.backyard-thread[data-session-id="${source.sessionId}"][data-thread-id="${fork.thread_id}"]`)
      .locator(webSelectors.composer);
    await expect(targetComposer).toBeEditable();
    facts.forkTiming.createToComposerMs = performance.now() - forkConfirmedAt;
  } finally { await deadline?.complete(); }
  await page.setViewportSize(viewport);
  facts.fork = fork;
  await expect(page.getByText(`已创建分支，历史包含截至「${facts.forkPreflight.anchor_preview}」的内容。`,
    { exact: true })).toBeVisible();
  const child = { ...source, threadId: fork.thread_id };
  facts.child = child;
  const imported = await history(child);
  assert.deepEqual(imported.items.map(turn => turn.turn_id), [earlier.turn_id]);
  assert.deepEqual(imported.items[0].response_items, earlier.response_items);
  facts.importedHistory = imported;
  await assertPrefixVisible(await openChild(child), earlier.turn_id);
  assert.deepEqual(await history(source), before, "分支发布与页面打开不能改写 source 历史");
  facts.phase = "refresh-prefix";
  // 真实刷新，不预写展示态或调用关闭 flush，也不以手工 checkpoint 帮助产品恢复。
  await page.reload({ waitUntil: "domcontentloaded" });
  const refreshedThread = await openChild(child);
  await assertPrefixVisible(refreshedThread, earlier.turn_id);
  facts.refreshedHistory = await history(child);
  assert.deepEqual(facts.refreshedHistory, imported);
  facts.phase = "backend-hard-exit";
  // health 沿用平铺响应；普通业务 API 继续严格核对 APIResponse 的 request_id。
  const beforeCrash = (await responseBody("/api/v1/health", source)).body;
  const registered = (await api("/api/gateway/workspaces")).items.find(item => item.gateway_id === source.gatewayId && item.workspace_id === source.workspaceId);
  assert(registered?.managed);
  assert.equal(registered.workspace_id, source.workspaceId);
  assert.equal(typeof registered.backend_generation, "string");
  // 离开真实页面关闭 SSE；首次正常关闭之前强杀，不让 shutdown 帮产品落盘。
  await page.goto("about:blank");
  // 原生强杀只作用于本次 Gateway 的测试 Backend；不调用 shutdown 帮产品保存恢复状态。
  const gatewayIdentity = JSON.parse(requiredEnvironment("BACKYARD_PREFIX_GATEWAY"));
  const killed = await promisify(execFile)(requiredEnvironment("BACKYARD_PREFIX_PYTHON"), [
    "-m", "tests.integration.clients.web.itemized_context.fork_backend_crash",
    String(beforeCrash.process_id), String(gatewayIdentity.pid), String(gatewayIdentity.created_at),
  ], { timeout: 10_000, maxBuffer: 64 * 1024 });
  assert.equal(killed.stderr, "");
  const termination = JSON.parse(killed.stdout);
  assert.equal(termination.pid, beforeCrash.process_id);
  assert.equal(termination.alive, false);
  facts.backendCrash = { before: beforeCrash, termination, previousGeneration: registered.backend_generation };
  // 崩溃后的完整组恢复仍由公开 Gateway start 执行，保留原 generation 和成员前置条件。
  const started = await api(`/api/gateway/workspaces/${source.workspaceId}/runtime/start`, source, {
    expected_backend_generation: registered.backend_generation,
    expected_workspace_ids: registered.affected_workspace_ids,
  });
  assert.equal(started.status, "started");
  assert.deepEqual(started.blockers, []);
  assert.deepEqual(started.affected_workspace_ids, registered.affected_workspace_ids);
  assert.notEqual(started.backend_generation, registered.backend_generation);
  const afterCrash = (await responseBody("/api/v1/health", source)).body;
  assert.equal(beforeCrash.workspace_id, source.workspaceId);
  assert.equal(afterCrash.workspace_id, source.workspaceId);
  assert.equal(afterCrash.backend_generation, started.backend_generation);
  assert.notEqual(afterCrash.process_id, beforeCrash.process_id);
  Object.assign(facts.backendCrash, { receipt: started, after: afterCrash });
  facts.hardRestartedHistory = await history(child);
  assert.deepEqual(facts.hardRestartedHistory, imported);
  assert.deepEqual(await history(source), before, "Backend 硬退出恢复不能改写 source 历史");
  facts.phase = "backend-restart";
  // 再保留原安全重启回归，完整组前置条件不能因硬退出补验而被删去。
  const restart = await api(`/api/gateway/workspaces/${source.workspaceId}/runtime/restart-safe`, source, {
    expected_backend_generation: started.backend_generation,
    expected_workspace_ids: started.affected_workspace_ids,
  });
  assert.equal(restart.status, "restarted");
  assert.deepEqual(restart.blockers, []);
  assert.notEqual(restart.backend_generation, started.backend_generation);
  const afterRestart = (await responseBody("/api/v1/health", source)).body;
  assert.equal(afterRestart.workspace_id, source.workspaceId);
  assert.equal(afterRestart.backend_generation, restart.backend_generation);
  assert.notEqual(afterCrash.process_id, afterRestart.process_id, "必须真正更换 Backend 进程");
  facts.backendRestart = { before: afterCrash, after: afterRestart, receipt: restart,
    previousGeneration: started.backend_generation };
  // 新 Backend 冷读必须由原产品 owner 完成，不能借页面缓存或手工恢复数据通过。
  facts.restartedHistory = await history(child);
  assert.deepEqual(facts.restartedHistory, imported);
  assert.deepEqual(await history(source), before, "Backend 重启不能改写 source 历史");
  await openWorkbench(page, baseUrl);
  const restartedThread = await openChild(child);
  await assertPrefixVisible(restartedThread, earlier.turn_id);
  facts.phase = "child-successor";
  facts.successorTurnId = await send(child, restartedThread, 2, interactions.slice(4));
  const modelCallId = facts.modelCalls.at(-1);
  const modelPhases = (await testControl({ action: "events" })).filter(event => event.operation_id === modelCallId);
  const sent = modelPhases.find(event => event.phase === "browser.successor.before_send");
  const received = modelPhases.find(event => event.phase === "model.request_received");
  const ready = modelPhases.find(event => event.phase === "model.response_ready");
  const firstFrame = modelPhases.find(event => event.phase === "model.response_frame/0");
  assert(sent && received && ready && firstFrame && sent.at <= received.at && received.at <= ready.at && ready.at <= firstFrame.at);
  facts.forkTiming.successor = {
    requestId: facts.successorSendRequestId, modelCallId,
    sentAt: sent.at, providerRequestAt: received.at, responseReadyAt: ready.at, firstFrameAt: firstFrame.at,
    sendToProviderRequestMs: 1000 * (received.at - sent.at),
    providerRequestToFirstFrameMs: 1000 * (firstFrame.at - received.at),
  };
  const continued = await history(child);
  assert.deepEqual(continued.items.map(turn => turn.turn_id), [earlier.turn_id, facts.successorTurnId]);
  assert.deepEqual(await history(source), before, "child 续聊不能修改 source 历史");

  facts.phase = "tail-session-fork";
  // 切回原编辑器时先等本场景展开过的工具行恢复，再测量回答、行间和尾部的空白处。
  const reopenSource = async () => {
    const selected = await selectThread(page, source, 0);
    await expect(activity.locator(".chat-tool-row.is-complete")).toBeVisible();
    return selected;
  };
  thread = await reopenSource();
  const earlierRow = thread.locator(`.chat-virtual-item[data-turn-id="${earlier.turn_id}"]`);
  const nextRow = thread.locator(`.chat-virtual-item[data-turn-id="${before.items[1].turn_id}"]`);
  await earlierRow.scrollIntoViewIfNeeded();
  const rowGap = await earlierRow.evaluate((element) => {
    const row = element.getBoundingClientRect();
    const content = element.firstElementChild.getBoundingClientRect();
    return { start: content.bottom, end: row.bottom };
  });
  assert(rowGap.end > rowGap.start, JSON.stringify(rowGap));
  await expect(nextRow).toBeAttached();
  facts.betweenRowsGeometry = await thread.locator(".chat-transcript").evaluate(element => ({
    rows: Array.from(element.querySelectorAll("[data-index]"), node => ({
      index: node.dataset.index, top: node.getBoundingClientRect().top, bottom: node.getBoundingClientRect().bottom,
    })),
    nodes: Array.from(element.querySelectorAll("[data-transcript-node], .chat-virtual-item[aria-busy=true]"), node => ({
      key: node.dataset.transcriptNode,
      turn: node.closest("[data-turn-id]")?.dataset.turnId,
      top: node.getBoundingClientRect().top,
      bottom: node.getBoundingClientRect().bottom,
    })),
  }));
  facts.betweenRowsGeometry.gap = rowGap;
  await clickTranscriptBlank((rowGap.start + rowGap.end) / 2);
  await expect(sessionForkAction).toBeEnabled();
  const [gapPreflight, gapCreated] = await Promise.all([
    page.waitForResponse(isForkSource),
    page.waitForResponse(isForkCreate),
    sessionForkAction.click({ delay: 120 }),
  ]);
  const gapPoint = await gapPreflight.json();
  assert.equal(gapPreflight.status(), 200, JSON.stringify(gapPoint));
  assert.equal(new URL(gapPreflight.url()).searchParams.get("upper_bound_item_id"), finalPart.source.item_id);
  assert.equal(gapPoint.data.anchor_item_id, finalPart.source.item_id);
  const gapFork = await gapCreated.json();
  assert.equal(gapCreated.status(), 200, JSON.stringify(gapFork));
  assert.equal(gapFork.data.creation_kind, "new_session_main");
  const gapHistory = await history({ ...source, sessionId: gapFork.data.session.session_id, threadId: gapFork.data.thread_id });
  assert.deepEqual(gapHistory.items.map(turn => turn.turn_id), [earlier.turn_id]);
  facts.betweenRowsFork = { requestId: gapFork.request_id, preflightRequestId: gapPoint.request_id, rowGap };
  thread = await reopenSource();
  const later = before.items[1];
  const tailPart = later.response_items.find(part => part.kind === "final_text" && part.final);
  assert(tailPart?.source.item_id);
  const tail = thread.locator(`.chat-turn[data-turn-id="${later.turn_id}"] .chat-response-bubble`)
    .filter({ hasText: replies[1] });
  await tail.click({ trial: true });
  const shell = thread.locator(".chat-stream-virtual-shell");
  await shell.focus();
  await expect(shell).toBeFocused();
  await shell.press("Shift+F10");
  facts.keyboardBlankViewport = await shell.locator(".chat-transcript").evaluate(element => ({
    scrollTop: element.scrollTop, scrollHeight: element.scrollHeight, height: element.clientHeight,
    top: element.getBoundingClientRect().top,
    nodes: Array.from(element.querySelectorAll("[data-transcript-node]"), node => ({
      key: node.dataset.transcriptNode, top: node.getBoundingClientRect().top, bottom: node.getBoundingClientRect().bottom,
    })),
  }));
  await expect(sessionForkAction).toBeEnabled();
  await page.keyboard.press("Escape");
  const tailRect = await tail.boundingBox();
  assert(tailRect);
  await clickTranscriptBlank(tailRect.y + tailRect.height + 8);
  await expect(sessionForkAction).toBeEnabled();
  assert.equal(reads.length, 3, "用键盘和鼠标打开菜单均不做额外预检");

  let sessionDeadline;
  await page.route(url => url.pathname === forkCreatePath, async route => {
    facts.sessionForkRequest = route.request().postDataJSON();
    sessionDeadline = await beginForkOperationDeadline({ target: JSON.stringify([source.gatewayId, source.workspaceId, source.sessionId]),
      operationKey: facts.sessionForkRequest.idempotency_key });
    await route.continue();
  }, { times: 1 });
  try {
    const [created] = await Promise.all([
      page.waitForResponse(isForkCreate, { timeout: 60_000 }),
      sessionForkAction.click({ delay: 120 }),
    ]);
    assert(sessionDeadline);
    const payload = await waitForForkOperation(created.json(), sessionDeadline, "尾部留白分支到子会话");
    assert.equal(created.status(), 200, JSON.stringify(payload));
    assert.equal(created.headers()["x-request-id"], payload.request_id);
    assert.equal(reads.length, 4);
    assert.equal(new URLSearchParams(reads[3]).get("upper_bound_item_id"), tailPart.source.item_id);
    assert.equal(facts.sessionForkRequest.target_container_uri, facts.forkPreflight.child_container_uri);
    assert.equal(payload.data.creation_kind, "new_session_main");
    assert.equal(payload.data.anchor_item_id, tailPart.source.item_id);
    assert.notEqual(payload.data.session.session_id, source.sessionId);
    assert.notEqual(payload.data.thread_id, source.threadId);
    const sessionOwner = { ...source, sessionId: payload.data.session.session_id, threadId: payload.data.thread_id };
    const sessionThread = page.locator(`section.backyard-thread[data-session-id="${sessionOwner.sessionId}"][data-thread-id="${sessionOwner.threadId}"]`);
    await expect(sessionThread.locator(webSelectors.composer)).toBeEditable();
    const sessionHistory = await history(sessionOwner);
    assert.deepEqual(sessionHistory.items.map(turn => turn.turn_id), facts.sourceTurnIds);
    facts.sessionFork = payload.data;
  } finally { await sessionDeadline?.complete(); }
  facts.phase = "no-fork-position";
  const emptySession = await api("/api/v1/sessions", workspaceOwner, { title: "无历史可分支", agent_id: "default" });
  thread = await selectThread(page, {
    ...workspaceOwner, sessionId: emptySession.session_id, threadId: emptySession.initial_thread_selection.thread_id,
  }, 0);
  const emptyComposer = thread.locator(webSelectors.composer);
  await expect(emptyComposer).toBeEditable();
  const requestsBeforeEmptyMenu = reads.length;
  const emptyShell = thread.locator(".chat-stream-virtual-shell");
  await emptyShell.focus();
  await expect(emptyShell).toBeFocused();
  await emptyShell.press("Shift+F10");
  await expect(forkAction).toBeDisabled();
  await expect(sessionForkAction).toBeDisabled();
  await page.keyboard.press("Escape");
  assert.equal(reads.length, requestsBeforeEmptyMenu);
  facts.emptyForkMenu = { requestCount: reads.length - requestsBeforeEmptyMenu };

  facts.phase = "warm-quick-forks";
  const samples = facts.forkTiming.warmCreates = [];
  const forkDestination = JSON.stringify([source.gatewayId, source.workspaceId, source.sessionId]);
  for (let index = 0; index < 21; index += 1) {
    thread = await reopenSource();
    await openBlankMenu();
    let budget = await beginForkSubmissionDeadline({ target: forkDestination });
    await page.route(url => url.pathname === forkCreatePath, async route => {
      budget = await bindForkOperationDeadline(budget, route.request().postDataJSON().idempotency_key);
      await route.continue();
    }, { times: 1 });
    const activation = `fork-confirmation-${index}`;
    await forkAction.evaluate((item, name) => {
      item.addEventListener("mouseup", () => performance.mark(name), { capture: true, once: true });
    }, activation);
    try {
      const [preflight, published] = await waitForForkOperation(Promise.all([
        page.waitForResponse(isForkSource),
        page.waitForResponse(isForkCreate),
        forkAction.click({ delay: 120 }),
      ]), budget, "暖分支预检与发布");
      const [point, receipt] = await Promise.all([preflight.json(), published.json()]);
      const publishedAt = performance.timeOrigin + performance.now();
      assert.equal(preflight.status(), 200, JSON.stringify(point));
      assert.equal(published.status(), 200, JSON.stringify(receipt));
      assert.equal(preflight.headers()["x-request-id"], point.request_id);
      assert.equal(published.headers()["x-request-id"], receipt.request_id);
      assert.equal(new URL(preflight.url()).searchParams.get("upper_bound_item_id"), finalPart.source.item_id);
      assert.equal(point.data.anchor_item_id, finalPart.source.item_id);
      assert.equal(receipt.data.anchor_item_id, point.data.anchor_item_id);
      const target = `section.backyard-thread[data-session-id="${source.sessionId}"][data-thread-id="${receipt.data.thread_id}"]`;
      // 用浏览器帧采样可输入状态，避免把自动重试断言的轮询间隔计入产品耗时。
      const timing = await waitForForkOperation(page.waitForFunction(({ target, composer, activation }) => {
        const editor = document.querySelector(target)?.querySelector(".backyard-react-surface")
          ?.shadowRoot?.querySelector(composer);
        if (!(editor instanceof HTMLTextAreaElement) || editor.matches(":disabled") || editor.readOnly
          || !editor.getClientRects().length || getComputedStyle(editor).visibility !== "visible") return null;
        const [mark] = performance.getEntriesByName(activation, "mark");
        if (!mark) throw new Error("缺少菜单确认事件");
        return {
          confirmAt: performance.timeOrigin + mark.startTime,
          composerAt: performance.timeOrigin + performance.now(),
        };
      }, { target, composer: webSelectors.composer, activation }), budget, "等待目标 Composer 可输入");
      const { confirmAt, composerAt } = await timing.jsonValue();
      await timing.dispose();
      const preflightTiming = preflight.request().timing();
      const sample = {
        operationKey: budget.operationKey,
        threadId: receipt.data.thread_id,
        preflightRequestId: point.request_id,
        requestId: receipt.request_id,
        confirmToPublishedMs: publishedAt - confirmAt,
        publishedToComposerMs: composerAt - publishedAt,
        confirmToComposerMs: composerAt - confirmAt,
        preflightMs: preflightTiming.responseEnd,
      };
      if (index === 0) facts.forkTiming.createWarmup = sample;
      else samples.push(sample);
    } finally {
      await budget.complete();
    }
  }
  const phases = await testControl({ action: "events" });
  for (const sample of [facts.forkTiming.createWarmup, ...samples]) {
    const creationKey = "fork-" + createHash("sha256").update(sample.operationKey).digest("hex");
    sample.creationKey = creationKey;
    sample.capturePhases = phases.filter(event => event.operation_id === creationKey && event.phase.startsWith("copy."));
    const phase = name => {
      const event = sample.capturePhases.find(event => event.phase === name);
      assert(event, `缺少 ${creationKey} 的 ${name} 观测`);
      return event.at;
    };
    const captured = phase("copy.source.captured");
    sample.freezeMs = 1000 * (captured - phase("copy.source.local_capture_authorized"));
    sample.capturedToPublishMs = 1000 * (phase("copy.target.published") - captured);
  }
  facts.forkTiming.warmCreateSummary = Object.fromEntries([
    "preflightMs", "freezeMs", "capturedToPublishMs", "confirmToPublishedMs",
    "publishedToComposerMs", "confirmToComposerMs",
  ].map(key => {
    const ordered = samples.map(sample => sample[key]).sort((left, right) => left - right);
    return [key, { p95Ms: ordered[18], maxMs: ordered[19] }];
  }));
  const detached = await createBranch(source, source.threadId, finalPart.source.item_id, "detached");
  facts.detachedThreadId = detached.thread_id;
  facts.phase = "running-tool-forks";
  facts.runningToolForkCalls = await verifyRunningToolForks(workspaceOwner, checkMenuThemes);
  const { preflightMs, confirmToComposerMs } = facts.forkTiming.warmCreateSummary;
  assert(preflightMs.p95Ms <= 500 && preflightMs.maxMs <= 1500, JSON.stringify(preflightMs));
  assert(confirmToComposerMs.maxMs <= 2000, JSON.stringify(confirmToComposerMs));
}
