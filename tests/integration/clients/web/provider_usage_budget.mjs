import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const { base, artifacts, rows, gateway } = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const result = { rows, gateway, requests: [], samples: [], errors: [] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
let page;
try {
  page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.on('pageerror', error => result.errors.push(error.message));
  page.on('request', request => {
    if (request.url().includes('/provider-usage')) result.requests.push(request.url());
  });
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands &&
    performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length, undefined, { timeout: 45000 });
  await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('backyard.gateway.providerUsage'); });
  const panel = page.locator('.provider-usage');
  await expect(panel.locator('summary')).toContainText('1001 个来源', { timeout: 60000 });
  // 固定 2025 年的历史样本，先选 2026 年，再由实际按钮发起整年查询。
  const from = panel.getByLabel('开始日期');
  if (await from.inputValue() !== '2026-01-01') {
    await panel.getByLabel('结束日期').fill('2026-12-31');
    await from.fill('2026-01-01');
    await expect(panel.locator('h3').first()).toBeVisible();
  }
  const initial = result.requests.length;
  for (let index = 0; index < 21; index++) {
    const button = panel.getByRole('button', { name: index ? '刷新' : '上一年', exact: true });
    const response = page.waitForResponse(reply => reply.url().includes('/provider-usage?start_day=2025-01-01&end_day=2025-12-31'));
    // 记录浏览器实际事件时间，要求旧结果已卸载，完整趋势与可用控件均已绘制。
    await button.evaluate(element => {
      element.addEventListener('click', () => {
        const start = performance.now();
        const root = element.closest('main');
        const previous = root.querySelector('h3');
        globalThis.usagePaint = new Promise(resolve => {
          const frame = () => {
            if (previous.isConnected || root.querySelectorAll('.usage-day').length !== 122 ||
                !root.querySelector('nav button:enabled')?.getClientRects().length) return requestAnimationFrame(frame);
            requestAnimationFrame(() => resolve(performance.now() - start));
          };
          requestAnimationFrame(frame);
        });
      }, { once: true });
    });
    await button.click();
    const reply = await response;
    assert.equal(reply.status(), 200);
    const body = await reply.body();
    const { data, request_id } = JSON.parse(body);
    assert.equal(request_id, reply.headers()['x-request-id']);
    assert.equal(data.gateway_id, gateway);
    assert.equal(data.metrics.attempts, rows);
    assert.equal(data.sources.filter(source => source.removed).length, 1000);
    assert.equal(data.sources.length, 1001);
    assert.equal(data.providers.length, 24);
    assert.equal(data.models.length, 48);
    await expect(panel.locator('h3').first()).toHaveText(rows + ' 次请求');
    await expect(panel.locator('.usage-day')).toHaveCount(122);
    const ms = await page.evaluate(() => globalThis.usagePaint);
    result.samples.push({ ms, request_id, bytes: body.length });
  }
  await panel.getByRole('button', { name: '性能与稳定性' }).click();
  await expect(panel).toContainText('P95');
  await page.waitForTimeout(1500);
  assert.equal(result.requests.length - initial, 21);
  assert.deepEqual(result.errors, []);
  const warm = result.samples.slice(1).map(item => item.ms).sort((a, b) => a - b);
  result.warm_ms = { p50: warm[9], p95: warm[18], max: warm[19] };
  assert(result.samples.every(item => item.bytes <= 512 * 1024));
} finally {
  await writeFile(join(artifacts, 'browser-result.json'), JSON.stringify(result, null, 2));
  if (page) await page.screenshot({ path: join(artifacts, 'annual.png') });
  await browser.close();
}
