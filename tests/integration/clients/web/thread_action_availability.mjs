import assert from "node:assert/strict";
import { expect } from "playwright/test";
import { testControl } from "../../../support/e2e_control/browser_client.mjs";

/** 只延迟真实选择帧，不伪造业务数据、不拦截其它逻辑订阅。 */
export async function observeThreadAvailabilityWire(page) {
  let filter = null;
  let held = [];
  let connections = 0;
  await page.routeWebSocket("**/api/gateway/realtime", browser => {
    connections++;
    const server = browser.connectToServer();
    server.onMessage(message => {
      const value = typeof message === "string" ? JSON.parse(message) : null;
      if (value?.event === "thread_selection" && filter?.(value.data)) {
        held.push(() => browser.send(message));
      } else browser.send(message);
    });
  });
  return {
    hold: predicate => { filter = predicate; },
    count: () => held.length,
    connections: () => connections,
    release: () => {
      filter = null;
      for (const deliver of held) deliver();
      held = [];
    },
  };
}

export async function verifyThreadActionAvailability({ page, first, owner, api, openThread, wire, interactions, local }) {
  const root = `/api/v1/sessions/${owner.sessionId}`;
  const main = owner.threadId;
  const source = "动作可用性的真实分支来源";
  await testControl({ action: "plan_model", session_id: owner.sessionId, thread_id: main, interactions });
  await first.getByTestId("composer-input").fill(source);
  await expect(first.getByTestId("composer-send")).toBeEnabled({ timeout: 15_000 });
  const [initialSend] = await Promise.all([
    page.waitForResponse(response => response.request().method() === "POST"
      && new URL(response.url()).pathname === `${root}/threads/${main}/messages`),
    first.getByTestId("composer-input").press("Enter"),
  ]);
  assert.equal(initialSend.status(), 200, await initialSend.text());
  const { job_id: job } = (await initialSend.json()).data;
  await expect.poll(async () => (await api(page, "/api/v1/jobs/" + job)).body.data.status, { timeout: 35_000 }).toBe("completed");
  await expect(first.getByText("原身份消息只执行一次。", { exact: true })).toBeVisible({ timeout: 35_000 });
  const point = (await api(page, root + "/fork-source-point")).body.data;
  const child = (await api(page, root + "/fork-context", { method: "POST", body: JSON.stringify({
    idempotency_key: "thread-availability-child", source_uri: point.source_uri, source_view_id: point.source_view_id,
    source_view_revision: point.source_view_revision, anchor_item_id: point.anchor_item_id,
    target_container_uri: point.child_container_uri, mode: "view_prefix_fork", creation_kind: "new_child_thread",
  }) })).body.data.thread_id;
  owner.threadId = child;
  const pane = await openThread(page);
  const composer = pane.getByTestId("composer-input");
  const send = pane.getByTestId("composer-send");
  const attach = pane.locator("input.composer-file-input");
  const unavailable = pane.locator('[data-status-section="availability"]:not(:has(.codicon-lock))');
  const lock = pane.locator('[data-status-section="availability"]:has(.codicon-lock)');
  const availabilityDetails = pane.locator('[data-status-panel="availability"]');
  const archive = pane.locator(`article[data-thread-id="${child}"] .child-thread-main`);
  const archiveMenu = page.getByRole("menuitem", { name: "归档线程", exact: true });
  const draft = "停机后保留并可编辑的独立草稿";
  await composer.fill("停机前的独立草稿");
  await expect(attach).toBeEnabled();
  const originalInput = await composer.elementHandle();
  const resources = pane.getByRole("button", { name: "切换会话资源", exact: true });
  if (await resources.getAttribute("aria-expanded") !== "true") await resources.click();
  await pane.getByRole("tab", { name: "线程", exact: true }).click();
  await archive.click({ button: "right" });
  await expect(archiveMenu).toBeVisible();

  const path = `${root}/threads/${child}`;
  const mutations = [];
  page.on("request", request => {
    const pathname = new URL(request.url()).pathname;
    if ((request.method() === "PUT" && pathname === path + "/archival") || (request.method() === "POST" && (
      pathname === path + "/messages" || pathname === "/api/v1/workspace/files/transfers/attachments"
      || pathname === "/api/v1/jobs/control"))) mutations.push(pathname);
  });
  const connectionCount = wire.connections();
  const killed = await testControl({ action: "process", name: "b", operation: "kill" });
  assert(killed.before_pid);
  await expect(unavailable).toHaveText("会话状态", { timeout: 25_000 });
  await expect(availabilityDetails.locator("p")).toContainText("仍可编辑草稿");
  await expect(lock).toHaveCount(0);
  await expect(composer).toBeEditable();
  await expect(composer).toHaveValue("停机前的独立草稿");
  await expect(send).toHaveAttribute("aria-disabled", "true");
  await expect(attach).toBeDisabled();
  // 宿主可能已收起菜单。仍可操作时实际触发旧动作，随后核对归档写入为零。
  const menuStillOpen = await archiveMenu.isVisible();
  if (menuStillOpen) {
    if (await archiveMenu.isEnabled()) await archiveMenu.click({ delay: 150 });
    else await page.keyboard.press("Escape");
  }
  await expect(archiveMenu).toBeHidden();
  await composer.fill(draft);
  await composer.press("Enter");
  await composer.press("Control+Enter");
  await expect(composer).toHaveValue(draft);

  const localHeaders = { "X-Backyard-Target-Gateway-Id": local.gatewayId, "X-Backyard-Workspace-Id": local.workspaceId };
  assert.equal((await api(page, "/api/gateway/health", { headers: localHeaders })).body.data.gateway_id, local.gatewayId);
  const independent = await api(page, "/api/v1/sessions", {
    method: "POST",
    headers: localHeaders,
    body: JSON.stringify({ title: "可用性不影响独立工作区" }),
  });
  assert.equal(independent.body.data.workspace_id, local.workspaceId);

  wire.hold(frame => frame.thread_id === child);
  try {
    const started = await testControl({ action: "process", name: "b", operation: "start" });
    assert.notEqual(started.after_pid, killed.before_pid);
    if (await unavailable.isVisible() && await unavailable.getAttribute("aria-expanded") === "false") await unavailable.click();
    const retry = availabilityDetails.getByRole("button", { name: "重试同步" });
    await expect.poll(async () => wire.count() > 0 || await retry.isVisible(), { timeout: 30_000 }).toBe(true);
    if (await retry.isVisible()) await retry.click();
    await expect.poll(wire.count, { timeout: 25_000 }).toBeGreaterThan(0);
    await expect(unavailable).toBeVisible();
    await expect(attach).toBeDisabled();
    await composer.press("Enter");
    await expect(composer).toHaveValue(draft);
    assert.deepEqual(mutations, []);
  } finally { wire.release(); }
  await expect(unavailable).toHaveCount(0);
  await expect(attach).toBeEnabled();
  await expect(composer).toHaveValue(draft);
  assert(await composer.evaluate((element, original) => element === original, originalInput));
  await originalInput.dispose();
  assert.equal(wire.connections(), connectionCount);
  assert.deepEqual(mutations, []);

  wire.hold(frame => frame.thread_id === child && frame.archived_at != null);
  try {
    await archive.click({ button: "right" });
    await expect(archiveMenu).toBeEnabled();
    const [response] = await Promise.all([
      page.waitForResponse(response => response.request().method() === "PUT" && new URL(response.url()).pathname === path + "/archival"),
      archiveMenu.click({ delay: 150 }),
    ]);
    assert.equal(response.status(), 200, await response.text());
    assert.equal((await response.json()).data.operation.state, "running");
    await expect(lock).toHaveText("会话状态");
    await expect(availabilityDetails.locator("p")).toContainText("正在停止并归档");
    await expect(composer).toBeHidden();
    await expect.poll(wire.count).toBeGreaterThan(0);
  } finally { wire.release(); }
  await expect(availabilityDetails.locator("p")).toContainText("线程已归档");
  await expect(composer).toBeHidden();
  if (await lock.getAttribute("aria-expanded") === "false") await lock.click();
  await availabilityDetails.getByRole("button", { name: "恢复线程", exact: true }).click();
  await expect(composer).toHaveValue(draft);
  await expect(send).toBeEnabled();

  // 切去可达工作区的冷 Thread：合法 URI 并不等于已确认身份。
  const { session_id: localSession, thread_id: localThread } = independent.body.data;
  assert(localSession && localThread);
  const localPath = url => url.pathname === `/api/v1/sessions/${localSession}`;
  let heldLocal = false;
  const localRead = Promise.withResolvers();
  const delayIdentity = async route => {
    const request = route.request();
    const headers = request.headers();
    if (request.method() === "GET" && headers["x-backyard-target-gateway-id"] === local.gatewayId
      && headers["x-backyard-workspace-id"] === local.workspaceId) {
      heldLocal = true;
      await localRead.promise;
    }
    await route.continue();
  };
  await page.route(localPath, delayIdentity);
  const localPane = page.locator(`section.backyard-thread[data-workspace-id="${local.workspaceId}"][data-session-id="${localSession}"][data-thread-id="${localThread}"]`);
  try {
    await page.evaluate(resource => globalThis.workbench.commands.executeCommand("_workbench.open", resource),
      `backyard://${local.gatewayId}/workspace/${local.workspaceId}/resources/session/${localSession}/threads/${localThread}`);
    await expect.poll(() => heldLocal).toBe(true);
    const status = localPane.locator('[data-status-section="availability"]');
    await expect(status).toHaveText("会话状态");
    await status.click();
    const details = localPane.locator('[data-status-panel="availability"]');
    await expect(details).toBeVisible();
    await expect(details).toHaveText("正在恢复会话…");
    await expect(localPane.getByTestId("composer-input")).toHaveCount(0);
  } finally {
    localRead.resolve();
    // 等待已放行的处理器结束，再关闭 Chromium 的 HTTP 拦截。
    await page.unrouteAll({ behavior: "wait" });
  }
  const localInput = localPane.getByTestId("composer-input");
  await expect(localInput).toHaveValue("");
  await localInput.fill("另一工作区的独立草稿");
  await expect(localPane.getByTestId("composer-send")).toBeEnabled();
  await openThread(page);
  await expect(composer).toHaveValue(draft);
  assert.deepEqual(mutations, [path + "/archival", path + "/archival"]);
  owner.threadId = main;
  await openThread(page);
  return { backendRestarted: true, staleMenuBlocked: true, menuStillOpen, heldConfirmationBlocked: true,
    draftPreserved: true, noReplay: true, archiveProgressAndRestore: true, coldIdentityAndTargetIsolation: true,
    independentWorkspace: independent.body.data.workspace_id, realtimeConnections: connectionCount };
}
