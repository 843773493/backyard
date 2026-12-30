import { testControl } from '../e2e_control/browser_client.mjs';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { _electron } from 'playwright';
import { expect } from 'playwright/test';

/** 同一组设置场景可以明确指定其中一端使用隔离的 Linux 原生应用。 */
export async function launchSettingsDesktop(url, register, evidence) {
  const home = process.env.BACKYARD_SETTINGS_TEST_HOME;
  await mkdir(home, { recursive: true });
  const app = await _electron.launch({
    executablePath: process.env.BACKYARD_TEST_PACKAGED_ELECTRON,
    args: ['--no-sandbox', '--gateway=' + new URL(url).origin],
    env: { ...process.env, BACKYARD_HOME: home }, timeout: 60000,
  });
  register(() => app.close());
  evidence.desktop = await app.evaluate(({ app }) => ({
    packaged: app.isPackaged, appPath: app.getAppPath(), userData: app.getPath('userData'),
  }));
  expect(evidence.desktop.packaged).toBe(true);
  expect(evidence.desktop.appPath).toMatch(/\/resources\/app\.asar$/);
  expect(evidence.desktop.userData).toBe(join(home, 'clients/electron'));
  const page = await app.firstWindow();
  await page.waitForURL(location => location.protocol === 'http:' && location.hostname === '127.0.0.1'
    && location.pathname === '/', { waitUntil: 'domcontentloaded' });
  return page;
}

/** 经真实定时器投递一次，走用户任务编辑器相同的创建 API。 */
export async function scheduleSettingsTask({ url, token, gateway, workspace, session, thread }, content) {
  const response = await fetch(new URL('/api/v1/persistent-tasks', url), { method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Local-Token': token,
      'X-Backyard-Target-Gateway-Id': gateway, 'X-Backyard-Workspace-Id': workspace },
    body: JSON.stringify({ idempotency_key: crypto.randomUUID(), configuration: {
      name: '定时检查工作台', trigger: { type_id: 'builtin.interval', version: '1', interval_seconds: 3, timezone: 'UTC' },
      condition: { type_id: 'builtin.always', version: '1' },
      context: { type_id: 'builtin.literal', version: '1', content, mode: 'event' },
      action: { type_id: 'builtin.runtime_source', version: '1', delivery_mode: 'queue',
        target_uri: 'backyard://' + gateway + '/workspace/' + workspace + '/resources/session/' + session + '/threads/' + thread },
      policies: { completion: 'after_delivery', misfire: 'skip', match_mode: 'each_match' },
    } }),
  });
  if (!response.ok) throw new Error(await response.text());
  // 与 SSE 回放共用的时钟默认冻结，只推进到第一次到期，调度和投递走原服务。
  await testControl({ action: 'advance_wait', seconds: 3 });
  return (await response.json()).data.task_id;
}
