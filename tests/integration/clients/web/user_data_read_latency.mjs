import { userDataSelection } from './user_data_selection.mjs';
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const { baseUrl, gatewayId, remote } = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
const result = { phase: 'open', pageErrors: [], samples: [], stats: {} };
const page = await browser.newPage();
try {
  page.setDefaultTimeout(30000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands);
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  await command('backyard.settings.openTarget', undefined, { source_key: 'gateway_mutable_override' }, { settingsCategory: 'userData' });
  const form = page.locator('.settings-editor:visible .settings-user-data');
  const button = name => form.getByRole('button', { name, exact: true });
  const { choose, applied } = userDataSelection(page);
  const close = button('关闭并清除草稿');
  for (const target of [gatewayId, remote.gateway_id]) {
    if (target === remote.gateway_id) {
      await choose('开发机 B');
      await command('workbench.action.files.save');
    }
    await applied(target === gatewayId ? '本机' : '开发机 B');
    for (const [kind, label, marker] of [['memory', '查看个人记忆', 'memory-'], ['skills', '管理用户级 Skill', 'skill-'],
      ['instructions', '编辑用户级 AGENTS.md', 'instructions-']]) {
      const key = result.phase = (target === gatewayId ? 'local-' : 'remote-') + kind;
      const group = [];
      for (let index = 0; index <= 20; index++) {
        const pending = page.waitForResponse(r => {
          const url = new URL(r.url());
          return url.pathname === '/api/gateway/config/user-data/files' && url.searchParams.get('kind') === kind;
        });
        const start = performance.now();
        await button(label).click();
        const response = await pending;
        const body = await response.body();
        const api = performance.now() - start;
        const { data, request_id } = JSON.parse(body.toString());
        assert.equal(response.status(), 200);
        assert.equal(request_id, response.headers()['x-request-id']);
        assert.equal(data.target_gateway_id, target);
        assert.equal(data.gateway_id, gatewayId);
        assert.equal(data.files.length, kind === 'memory' ? 32 : 1);
        assert(data.files.every(file => file.text.includes(marker + target)));
        if (kind === 'memory') {
          await expect(form.locator('pre')).toHaveCount(32);
          await expect(form.locator('pre').last()).toContainText(marker + target);
        } else {
          const input = form.getByRole('textbox', { name: kind === 'skills' ? 'bench-example' : 'AGENTS.md' });
          await expect(input).toHaveValue(data.files[0].text);
          await expect(input).toBeEditable();
        }
        await close.click({ trial: true });
        const interactive = performance.now() - start;
        const row = { key, index, request_id, api, interactive, bytes: body.length, dom: await form.locator('*').count() };
        result.samples.push(row);
        group.push(row);
        await close.click();
        await expect(close).toHaveCount(0);
      }
      const summary = result.stats[key] = { cold: group[0] };
      for (const metric of ['api', 'interactive']) {
        const values = group.slice(1).map(row => row[metric]).sort((a, b) => a - b);
        summary[metric] = { p50: values[9], p95: values[18], max: values[19] };
      }
    }
  }
  result.phase = 'completed';
} catch (error) {
  await page.screenshot({ path: join(artifacts, 'failure.png') });
  throw error;
} finally {
  await browser.close();
  await writeFile(join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
}
