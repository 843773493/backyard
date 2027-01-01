import { expect } from 'playwright/test';

export async function verifyToolNetwork({ page, send, evidence, command, owner, sourceRead, extension, checkThemes, artifact }) {
  const base = process.env.BACKYARD_TEST_NETWORK_URL;
  const shell = (id, cmd) => ({ label: id, calls: [{ id, name: 'exec_command', arguments: { cmd, tty: true, yield_time_ms: 500 } }] });
  const complete = text => ({ label: 'done', text });
  evidence.phase = 'old-terminal';
  const old = await send('启动一条等待工作区设置变化的终端命令。', [
    shell('old', 'curl -fsS ' + base + '/old/start && curl -fsS ' + base + '/old/after'), complete('已启动终端。'),
  ]);
  await expect(old.thread.getByText('已启动终端。', { exact: true })).toBeVisible({ timeout: 30000 });
  evidence.phase = 'open-network';
  const scope = { workspace_id: owner.workspace_id, source_key: 'workspace_root_mutable_override' };
  const open = () => command('backyard.settings.openTarget', undefined, scope, { settingsCategory: 'network' });
  const form = page.locator('.settings-tool-network:visible');
  const select = tool => form.locator('[data-network-tool="' + tool + '"]');
  const measurements = evidence.settings = [];
  const reads = [];
  page.on('response', response => {
    if (response.request().method() === 'GET' && new URL(response.url()).pathname.endsWith('/config/sources/' + scope.source_key))
      reads.push(response.headers()['x-request-id']);
  });
  for (let index = 0; index < 21; index++) {
    if (index) {
      await page.locator('.settings-toc-entry').filter({hasText: /^模型方案$/}).click();
      await expect(form).toHaveCount(0);
    }
    const previous = reads.length;
    const start = performance.now();
    if (!index) await open();
    else await page.locator('.settings-toc-entry').filter({hasText: /^网络$/}).click();
    await expect(select('web_search')).toBeEnabled({ timeout: 15000 });
    measurements.push({ ms: performance.now() - start, request_ids: reads.slice(previous) });

  }
  const sorted = measurements.slice(1).map(entry => entry.ms).sort((a, b) => a - b);
  evidence.settingsP50 = sorted[9];
  evidence.settingsP95 = sorted[18];
  evidence.settingsMax = sorted[19];
  // 独立记录完全销毁并重新打开 Settings Pane 的成本，包含来源读取和插件声明订阅。
  evidence.reopen = [];
  for (let i = 0; i < 20; i++) {
    await command('workbench.action.closeActiveEditor');
    await expect(form).toHaveCount(0);
    const previous = reads.length;
    const start = performance.now();
    await open();
    const commandMs = performance.now() - start;
    await select('web_search').waitFor({ state: 'visible', timeout: 15000 });
    await expect(select('web_search')).toBeEnabled({timeout:15000});
    evidence.reopen.push({ ms: performance.now() - start, commandMs, request_ids: reads.slice(previous) });
  }
  evidence.controls = await form.locator('select:enabled').count();
  evidence.phase = 'edit-network';
  await form.locator('summary').filter({hasText: '新增出口'}).press('Enter');
  const input = form.getByRole('textbox', { name: '出口 ID' });
  await input.fill('office');
  await form.getByRole('button', { name: '新增出口' }).press('Enter');
  const profile = form.locator('details[data-network-profile="office"]');
  await profile.locator('summary').press('Enter');
  await profile.locator('select').selectOption('explicit');
  await profile.locator('[data-proxy-field=url]').fill(base);
  await select('web_search').selectOption('office');
  await select('fetch_webpage').selectOption('direct');
  await select('openBrowserPage').selectOption('office');
  const save = async () => {
    const written = page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname.endsWith('/config/sources/' + scope.source_key), {timeout:15000});
    await command('workbench.action.files.save');
    const response = await written;
    expect(response.ok(), await response.text()).toBe(true);
    return (await response.json()).data;
  };
  const saved = await save();
  expect(saved.tool_network.defaults).toEqual({web_search:'office', fetch_webpage:'direct', openBrowserPage:'office'});
  evidence.save = { revision: saved.active_revision, pending: saved.status.pending_revision, state: saved.status.state, profile: saved.tool_network.profiles.office };
  if (saved.status.state === 'active') await expect(form.getByText('有配置尚待生效')).toHaveCount(0);
  await fetch(base + '/resume');
  await input.fill('offline');
  await form.getByRole('button', { name: '新增出口' }).press('Enter');
  const offline = form.locator('details[data-network-profile="offline"]');
  await offline.locator('summary').press('Enter');
  await offline.locator('select').selectOption('explicit');
  await offline.locator('[data-proxy-field=url]').fill('http://127.0.0.1:0');
  await save();
  await offline.locator('summary').press('Enter');
  await profile.locator('summary').press('Enter');
  await checkThemes(page, 'network', '.settings-management-body .backyard-react-surface >> .settings-tool-network');
  await page.setViewportSize({ width: 720, height: 920 });
  await select('web_search').focus();
  await page.keyboard.press('Tab');
  await expect(select('fetch_webpage')).toBeFocused();
  await page.screenshot({ path: artifact('network-narrow.png') });
  expect(await form.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
  await page.setViewportSize({ width: 1280, height: 860 });
  await command('workbench.action.closeActiveEditor');

  evidence.phase = 'real-tools';
  const program = `
settings = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain":"field","identity":"/tooling/network"}})
selected = settings["result"]["items"][0]["tool_network"]["defaults"]["web_search"]
page = await call("invoke_extension_tool", {"tool_name":"fetch_webpage","arguments":{"urls":["${base}/ptc"],"network_profile":selected}})
{"selected":selected,"response":page["result"]["output"]}
`;
  const programCall = (id, code) => ({label:id, calls:[{id, name:'run_code', arguments:{code}}]});
  const {thread} = await send('查询工作区工具网络，分别验证网页、浏览器和终端。', [
    extension('find-routes','search_settings',{domain:'field',query:'工具网络'}),
    extension('read-routes','read_settings',{domain:'field', identity:'/tooling/network'}),
    extension('search','web_search',{query:'Python',max_results:1}),
    extension('fetch','fetch_webpage',{urls:[base + '/fetch']}),
    extension('once','fetch_webpage',{urls:[base + '/once'], network_profile:'office'}),
    extension('browser','openBrowserPage',{url:base + '/browser'}),
    extension('browser-direct','openBrowserPage',{url:base + '/browser-direct', network_profile:'direct'}),
    shell('new', 'curl -fsS ' + base + '/new && curl -fsS --noproxy "" -x ' + base + ' ' + base + '/shell'),
    programCall('ptc', program),
    extension('bad','fetch_webpage',{urls:[base + '/forbidden'], network_profile:'offline'}),
    programCall('ptc-bad', 'await call("invoke_extension_tool", {"tool_name":"fetch_webpage","arguments":{"urls":["' + base + '/forbidden"],"network_profile":"offline"}})'),
    complete('网络工具验收完成。'),
  ]);
  await expect(thread.getByText('网络工具验收完成。', {exact:true})).toBeVisible({ timeout: 80000 });
  evidence.phase = 'restore';
  await open();
  await select('web_search').selectOption('workspace');
  expect((await save()).tool_network.defaults.web_search).toBe('workspace');
  await select('web_search').selectOption('');
  await save();
  expect((await sourceRead()).data.effective.tooling.network.defaults.web_search).toBeUndefined();
  evidence.phase = 'done';
}
