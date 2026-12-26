import { appendFile, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { expect } from 'playwright/test';

export async function checkInstallation(page, submit) {
  const requests = [];
  page.on('request', request => {
    if (request.url().endsWith('/service-plugins/install')) requests.push(request.postDataJSON());
  });
  const find = { action: 'search_packages', query: 'proof-guide' };
  const found = await submit(page, 'find-skill', find, true);
  expect(found.items).toHaveLength(1);
  const [item] = found.items;
  expect(item).toMatchObject({ package_id: 'proof.workspace', plugin_id: 'guide', version: '1.0.0', source: 'runtime',
    installed: false, skills: ['proof-guide'] });
  expect(JSON.stringify(found)).not.toContain('FORGED_AUTHORIZATION');
  const install = { action: 'install_package', digest: item.digest };
  expect(await submit(page, 'stale-digest', { ...install, digest: 'sha256:' + '0'.repeat(64) })).toEqual({ state: 'conflict' });
  expect(await submit(page, 'reject-install', install)).toEqual({ state: 'cancelled' });
  expect(requests).toHaveLength(0);
  const endpoint = '**/service-plugins/install';
  await page.route(endpoint, route => route.fulfill({ status: 404, json: { detail: 'No installation API' } }), { times: 1 });
  expect(await submit(page, 'missing-api', install)).toEqual({ state: 'rejected' });
  // 在真实提交抵达 Gateway 前替换测试包内容，已确认的摘要必须失效。
  const archive = join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, 'proof.zip');
  const original = await readFile(archive);
  await page.route(endpoint, async route => {
    await appendFile(archive, 'changed');
    await route.continue();
  }, { times: 1 });
  try {
    const rejected = page.waitForResponse(r => r.url().endsWith('/service-plugins/install'));
    expect(await submit(page, 'changed-package', install)).toEqual({ state: 'rejected' });
    expect((await rejected).status()).toBe(422);
  } finally { await writeFile(archive, original); }
  expect(requests).toHaveLength(2);
  const preferences = await submit(page, 'read-theme', { action: 'read' });
  const value = preferences.theme.includes('Light') ? 'Dark Modern' : 'Light Modern';
  expect(await submit(page, 'switch-theme', { action: 'set', setting: 'theme', value })).toMatchObject({ state: 'applied' });
  await page.setViewportSize({ width: 840, height: 860 });
  expect(await submit(page, 'install-skill', install, true)).toMatchObject({ state: 'applied', installed: true,
    digest: item.digest, activation_requested: false });
  expect(requests.map(request => request.runtime_digest)).toEqual([item.digest, item.digest, item.digest]);
  const installed = await submit(page, 'installed-skill', find);
  expect(installed.items[0]).toMatchObject({ installed: true, enabled: false, digest: item.digest });
  const enable = { action: 'enable_plugin', plugin_id: 'guide', digest: item.digest };
  expect(await submit(page, 'unsupported-plugin', { ...enable, plugin_id: 'absent' })).toEqual({ state: 'unsupported' });
  expect(await submit(page, 'enable-skill', enable)).toMatchObject({ state: 'applied', enabled: true });
  const active = await submit(page, 'active-skill', find);
  expect(active.items[0]).toMatchObject({ installed: true, enabled: true, digest: item.digest });
}
