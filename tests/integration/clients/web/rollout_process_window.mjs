import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

const environment = process.env;
const root = environment.BACKYARD_BROWSER_BASE_URL;
const output = environment.BACKYARD_BROWSER_RESULT_PATH;
const { gatewayId, workspaceId } = JSON.parse(environment.BACKYARD_BROWSER_OWNER);
const { sessionId, threadId } = JSON.parse(environment.BACKYARD_BROWSER_INTERNAL_OWNER);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_rollout_history_progressive_loading.py');
const history = `/api/v1/sessions/${sessionId}/threads/${threadId}/history`;
const receipt = { stage: 'opening', pageErrors: [], historyRequests: [], pages: [], samples: [] };
let page;

try {
  const browser = await chromium.launch({ executablePath: environment.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  run.addCleanup('长过程 Chromium', () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });
  run.addCleanup('长过程浏览器上下文', () => context.close());
  page = await context.newPage();
  page.on('pageerror', error => receipt.pageErrors.push(String(error)));
  page.on('request', request => {
    if (request.method() !== 'POST' || new URL(request.url()).pathname !== history) return;
    const query = request.postDataJSON();
    receipt.historyRequests.push({ direction: query.direction, executionId: query.execution_id,
      itemIds: query.item_ids, anchorItem: query.anchor_item_id, cursor: Boolean(query.cursor) });
  });
  const pending = [];
  page.on('response', response => {
    const request = response.request();
    if (request.method() !== 'POST' || new URL(response.url()).pathname !== history) return;
    const query = request.postDataJSON();
    if (!query.execution_id && !query.cursor) return;
    pending.push((async () => {
      const { data, request_id: requestId } = await response.json();
      expect(requestId).toBe(response.headers()['x-request-id']);
      expect(response.status()).toBe(200);
      const parts = data.internal_executions.flatMap(execution => execution.response_items);
      const ids = [...new Set(parts.map(part => part.source.item_id))];
      const bytes = Buffer.byteLength(JSON.stringify(parts));
      if (!query.item_ids) {
        expect(ids.length).toBeLessThanOrEqual(100);
        expect(bytes).toBeLessThanOrEqual(512 * 1024);
      }
      receipt.pages.push({ direction: query.direction, anchorItem: query.anchor_item_id, requestId, ids, bytes });
    })());
    void pending.at(-1).catch(() => {});
  });
  await page.goto(root, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.gettingStartedContainer:visible')).toBeVisible({ timeout: 30_000 });
  await page.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri),
    `backyard-thread://${gatewayId}/${workspaceId}/${sessionId}/${threadId}`);
  const pane = page.locator(`section.backyard-thread[data-thread-id="${threadId}"]:visible`);
  await expect(pane.locator('textarea')).toBeEditable();
  const process = pane.locator('[data-execution-id="internal-browser-execution"] .chat-turn-activity').last();
  const toggle = process.locator(':scope > .chat-process-header > button.chat-thinking-toggle');
  const body = process.locator(':scope > .chat-thinking-body');
  const rows = body.locator('.chat-activity-item');
  const viewport = pane.locator('.chat-transcript');
  const cdp = await context.newCDPSession(page);
  run.addCleanup('长过程 Chromium 采样', () => cdp.detach());

  const measure = async stage => {
    const mountedRows = await rows.count();
    const retained = await pane.evaluate(element => {
      const mount = element.querySelector('.backyard-react-surface').shadowRoot.querySelector('.react-session-content');
      const root = Object.keys(mount).find(key => key.startsWith('__reactContainer$'));
      const find = fiber => {
        if (!fiber) return;
        for (let hook = fiber.memoizedState; hook && 'memoizedState' in hook; hook = hook.next) {
          const state = hook.memoizedState;
          if (state?.turnTimelinesByThreadScope instanceof Map) return state.turnTimelinesByThreadScope;
        }
        return find(fiber.child) ?? find(fiber.sibling);
      };
      const timelines = find(mount[root].stateNode.current);
      const execution = [...timelines.values()].flatMap(timeline => timeline.internalExecutions)
        .find(value => value.execution_id === 'internal-browser-execution');
      const items = new Set(), bodies = new Set();
      const encoder = new TextEncoder();
      let bodyBytes = 0;
      for (const part of execution.response_items) {
        const { item_id: itemId } = part.source;
        if (!itemId || part.kind === 'context_notice') continue;
        items.add(itemId);
        const payload = [part.text, part.content, part.arguments, part.result];
        if (part.bodyEvicted || payload.every(value => value == null || value === '')) continue;
        bodies.add(itemId);
        bodyBytes += encoder.encode(JSON.stringify(payload)).byteLength;
      }
      return { outlineItems: items.size, bodyItems: bodies.size, bodyBytes };
    });
    receipt.samples.push({ stage, mountedRows, ...retained, heap: await cdp.send('Runtime.getHeapUsage') });
    expect(mountedRows).toBeLessThan(100);
    expect(retained.bodyItems).toBeLessThanOrEqual(400);
    expect(retained.bodyBytes).toBeLessThanOrEqual(8 * 1024 * 1024);
    return retained;
  };
  const visibleReadingPoint = () => rows.evaluateAll(elements => {
    const view = elements[0]?.closest('.chat-transcript')?.getBoundingClientRect();
    if (!view) return null;
    const visible = [];
    for (const row of elements) {
      const header = row.querySelector('[data-transcript-node]');
      const bounds = header?.getBoundingClientRect();
      if (bounds && bounds.bottom > view.top && bounds.top < view.bottom) {
        visible.push({ key: header.dataset.transcriptNode, offset: bounds.top - view.top });
      }
    }
    return visible.findLast(point => point.offset <= 1) ?? visible[0] ?? null;
  });
  const restoreReadingPoint = point => toggle.evaluate((button, target) => {
    const scroller = button.closest('.chat-transcript');
    const started = performance.now();
    button.click();
    return new Promise((resolve, reject) => {
      let stableFrames = 0;
      const layout = [];
      const sample = () => {
        const node = [...scroller.querySelectorAll('.chat-thinking-body [data-transcript-node]')]
          .find(part => part.dataset.transcriptNode === target.key);
        const elapsedMs = performance.now() - started;
        const view = scroller.getBoundingClientRect(), position = node?.getBoundingClientRect();
        const displacementPx = position && Math.abs(position.top - view.top - target.offset);
        const visible = position && position.bottom > view.top && position.top < view.bottom;
        const geometry = [scroller.scrollTop, scroller.scrollHeight, displacementPx ?? null];
        if (geometry.some((value, index) => value !== layout.at(-1)?.geometry[index])) {
          layout.push({ elapsedMs, geometry });
        }
        stableFrames = visible && displacementPx < 2 ? stableFrames + 1 : 0;
        if (stableFrames >= 3) resolve({ elapsedMs, displacementPx, layout });
        else if (elapsedMs > 5000) reject(new Error(`原阅读位置未恢复：${target.key}，位移 ${displacementPx}px`));
        else requestAnimationFrame(sample);
      };
      requestAnimationFrame(sample);
    });
  }, point);

  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(body).toHaveCount(0);
  await toggle.click();
  await expect.poll(() => receipt.pages.filter(part => part.direction === 'tail').length).toBe(1);
  await body.locator('.chat-activity-group > button').first().click();
  await expect(rows.first()).toBeVisible();
  await measure('tail');

  receipt.stage = 'paging';
  for (const direction of ['before', 'before', 'after']) {
    const edge = body.locator(`[data-process-history-edge="${direction}"]`);
    await expect(edge).toBeAttached();
    const count = receipt.pages.length;
    const distance = await viewport.evaluate(element => element.scrollHeight);
    await viewport.hover({ position: { x: 24, y: 120 } });
    await page.mouse.wheel(0, direction === 'before' ? -distance : distance);
    await expect.poll(() => receipt.pages.length).toBe(count + 1);
    expect(receipt.pages.at(-1).direction).toBe(direction);
    await expect(toggle).toHaveAttribute('aria-busy', 'false');
    await measure(direction);
  }

  receipt.stage = 'collapse-and-restore';
  await viewport.evaluate(element => { element.scrollTop = Math.floor((element.scrollHeight - element.clientHeight) / 2); });
  await expect.poll(visibleReadingPoint).not.toBeNull();
  const point = await visibleReadingPoint();
  const detail = rows.locator(`[data-transcript-node=${JSON.stringify(point.key)}]`);
  await detail.click();
  await expect(detail).toHaveAttribute('aria-expanded', 'true');
  await expect(detail.locator('..')).toContainText(/内部执行思考正文 \d+/);
  await detail.click();
  const loaded = await measure('before-collapse');
  expect(loaded.bodyItems).toBeGreaterThan(0);
  const beforeFold = await visibleReadingPoint();
  const pagesBeforeFold = receipt.pages.length;
  await toggle.evaluate(element => element.click());
  await expect(body).toHaveCount(0);
  expect((await measure('collapsed-within-grace')).bodyItems).toBe(loaded.bodyItems);
  receipt.warmRestore = await restoreReadingPoint(beforeFold);
  expect(receipt.warmRestore.elapsedMs).toBeLessThanOrEqual(200);
  expect(receipt.pages.length).toBe(pagesBeforeFold);

  // 从刚恢复的阅读位置收起，并用真实计时等待正文释放。
  const anchor = await visibleReadingPoint();
  expect(anchor).not.toBeNull();
  await toggle.evaluate(element => element.click());
  await expect(body).toHaveCount(0);
  await new Promise(resolve => setTimeout(resolve, 60_100));
  expect((await measure('collapsed-after-expiry')).bodyItems).toBe(0);
  receipt.restored = { anchor, ...await restoreReadingPoint(anchor) };
  expect(receipt.restored.elapsedMs).toBeLessThanOrEqual(1500);
  await expect.poll(() => receipt.pages.length).toBe(pagesBeforeFold + 1);
  const anchorItem = JSON.parse(anchor.key).source_ref.id;
  expect(receipt.pages.at(-1)).toMatchObject({ direction: 'around', anchorItem });
  await measure('restored');
  receipt.stage = 'jump-to-latest';
  const beforeJump = receipt.pages.length;
  const requestsBeforeJump = receipt.historyRequests.length;
  await pane.getByRole('button', { name: '跳到最新消息', exact: true }).click();
  await expect.poll(() => receipt.pages.length).toBe(beforeJump + 1);
  const latestKey = JSON.stringify({ source_ref: { kind: 'item', id: 'internal-browser-9999' }, slot: 'header' });
  await expect(rows.locator(`[data-transcript-node=${JSON.stringify(latestKey)}]`)).toBeInViewport();
  expect(receipt.pages.slice(beforeJump).map(page => page.direction)).toEqual(['tail']);
  expect(receipt.historyRequests.slice(requestsBeforeJump).map(request => request.direction)).toEqual(['tail']);
  await measure('jumped-to-latest');
  await Promise.all(pending);

  receipt.stage = 'ordinary-turn-pages';
  const ordinary = JSON.parse(environment.BACKYARD_BROWSER_LONG_TURN_OWNER);
  const turnId = 'long-process-turn';
  const turnHistory = `/api/v1/sessions/${ordinary.sessionId}/threads/${ordinary.threadId}/history`;
  const ordinaryPane = page.locator(`section.backyard-thread[data-thread-id="${ordinary.threadId}"]:visible`);
  const turn = ordinaryPane.locator(`.chat-turn[data-turn-id="${turnId}"]`);
  const ordinaryToggle = turn.locator('.chat-process-header > button.chat-thinking-toggle');
  const ordinaryBody = turn.locator('.chat-turn-activity > .chat-thinking-body');
  const ordinaryViewport = ordinaryPane.locator('.chat-transcript');
  const readOrdinary = async (direction, action) => {
    const responsePromise = page.waitForResponse(response => {
      const request = response.request();
      if (request.method() !== 'POST' || new URL(response.url()).pathname !== turnHistory) return false;
      const query = request.postDataJSON();
      return query.direction === direction && query.turn_ids?.[0] === turnId && query.include?.includes('activity_outline');
    });
    await action();
    const response = await responsePromise;
    const { request_id: requestId, data } = await response.json();
    expect(response.status()).toBe(200);
    expect(requestId).toBe(response.headers()['x-request-id']);
    const parts = data.items[0].response_items;
    const positions = [...new Set(parts.map(part => part.source.logical_item_ordinal))];
    const bytes = Buffer.byteLength(JSON.stringify(parts));
    expect(positions.length).toBeGreaterThan(0);
    expect(positions.length).toBeLessThanOrEqual(100);
    expect(bytes).toBeLessThanOrEqual(512 * 1024);
    await expect(ordinaryToggle).toHaveAttribute('aria-busy', 'false');
    return { direction, requestId, bytes, first: Math.min(...positions), last: Math.max(...positions) };
  };
  await page.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri),
    `backyard-thread://${gatewayId}/${workspaceId}/${ordinary.sessionId}/${ordinary.threadId}`);
  await expect(turn.getByText('单轮跨页用户消息', { exact: true })).toBeVisible();
  const finalReply = turn.getByText('单轮跨页最终答复', { exact: true });
  await expect(finalReply).toBeVisible();
  receipt.ordinaryTurnPages = [await readOrdinary('tail', () => ordinaryToggle.click())];
  await ordinaryBody.locator('.chat-activity-group > button').first().click();
  const ordinaryRows = ordinaryBody.locator('.chat-activity-item');
  await expect(ordinaryRows.first()).toBeVisible();
  for (const direction of ['before', 'before', 'after']) {
    await expect(ordinaryBody.locator(`[data-process-history-edge="${direction}"]`)).toBeAttached();
    const next = await readOrdinary(direction, async () => {
      const distance = await ordinaryViewport.evaluate(element => element.scrollHeight);
      await ordinaryViewport.hover({ position: { x: 24, y: 120 } });
      await page.mouse.wheel(0, direction === 'before' ? -distance : distance);
    });
    const previous = receipt.ordinaryTurnPages.at(-1);
    if (direction === 'before') expect(next.last).toBeLessThan(previous.first);
    else expect(next.first).toBeGreaterThan(previous.last);
    receipt.ordinaryTurnPages.push(next);
    expect(await ordinaryRows.count()).toBeLessThan(100);
    await expect(finalReply).toBeVisible();
  }
  receipt.stage = 'long-process-complete';
} catch (error) {
  receipt.failure = String(error.stack ?? error);
  if (page) {
    receipt.viewport = await page.locator(`section.backyard-thread[data-thread-id="${threadId}"]:visible .chat-transcript`)
      .evaluateAll(elements => elements.map(element => {
        const bounds = element.getBoundingClientRect();
        return { scrollTop: element.scrollTop, scrollHeight: element.scrollHeight, height: element.clientHeight,
          edges: [...element.querySelectorAll('[data-process-history-edge]')].map(edge => ({
            direction: edge.dataset.processHistoryEdge, offset: edge.getBoundingClientRect().top - bounds.top,
          })) };
      }));
    await page.screenshot({ path: environment.BACKYARD_BROWSER_SCREENSHOT_PATH })
      .catch(screenshotError => { receipt.screenshotError = String(screenshotError); });
  }
  throw error;
} finally {
  try { await writeFile(output, JSON.stringify(receipt, null, 2) + '\n'); }
  finally { await run.close(); }
}
