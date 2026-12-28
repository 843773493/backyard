import { planChatCalls } from '../../../support/e2e_control/browser_client.mjs';
import assert from 'node:assert/strict';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { webSelectors } from '../../../clients/selectors/web-selectors.mjs';

const { base, gateway, workspace, endpoint, sessions, mode, artifacts } = JSON.parse(process.env.BACKYARD_MEMORY_CASE);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
try {
  const clients = await Promise.all(sessions.map(async ({ session_id: session, thread_id: threadId }) => {
    const page = await browser.newPage();
    page.setDefaultTimeout(45000);
    await page.goto(base, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => !!globalThis.workbench?.commands);
    const calls = await planChatCalls(session, threadId, Array.from({ length: 21 }, (_, i) => ({ label: "reply-" + i, text: "已处理第" + i + "轮" })), "browser-chat-tool-loop-stub", endpoint);
    await page.getByTestId(`catalog-node-${JSON.stringify([gateway, workspace])}-${session}`)
      .locator(`button[data-session-id="${session}"]`).click();
    const thread = page.locator(`section.backyard-thread[data-session-id="${session}"]`);
    const composer = thread.locator(webSelectors.composer);
    await composer.waitFor();
    return async sample => {
      await composer.fill(`交互测量 ${sample}`);
      await expect(thread.locator(webSelectors.sendButton)).toHaveAccessibleName("发送消息");
      const reply = page.waitForResponse(r => r.request().method() === 'POST'
        && new URL(r.url()).pathname.startsWith(`/api/v1/sessions/${session}/`) && r.url().endsWith('/messages'));
      const start_ms = Date.now();
      const begin = performance.now();
      await thread.locator(webSelectors.sendButton).click();
      const response = await reply;
      await response.body();
      const api_ms = performance.now() - begin;
      assert.equal(response.status(), 200);
      await expect(thread.getByText(`已处理第${sample}轮`, { exact: true })).toBeVisible({ timeout: 45000 });
      await expect(composer).toBeEditable();
      await expect(thread.locator(webSelectors.sendButton)).toHaveAccessibleName("输入消息以启用发送", { timeout: 45000 });
      console.log(JSON.stringify({ session, sample, start_ms, call: calls[sample], request_id: response.headers()['x-request-id'],
        api_ms, interactive_ms: performance.now() - begin }));
    };
  }));
  for (let sample = 0; sample <= 20; sample++) await Promise.all(clients.map(send => send(sample)));
} catch (error) {
  for (const [index, context] of browser.contexts().entries()) {
    await context.pages()[0].screenshot({ path: `${artifacts}/${mode}-${index}.png` });
  }
  throw error;
} finally {
  await browser.close();
}
