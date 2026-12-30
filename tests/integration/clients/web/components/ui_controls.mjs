import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { configureChromiumTemporaryDirectory } from '../workspace_files/chromium-temporary-directory.mjs';

const scope = await TestRunContext.fromTestFile(fileURLToPath(import.meta.url)).prepare();
try {
  scope.addCleanup('临时目录', await configureChromiumTemporaryDirectory(scope.runtimeDir));
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  scope.addCleanup('浏览器', () => browser.close());
  const context = await browser.newContext();
  scope.addCleanup('窗口', () => context.close());
  const page = await context.newPage();
  const source = await Bun.file(join(scope.projectRoot, 'src/clients/workbench/src/settings/uiControls.ts')).text();
  const script = new Bun.Transpiler({ loader: 'ts' }).transformSync(source);
  await page.route('http://localhost/**', route => route.request().url().endsWith('/controls.js')
    ? route.fulfill({ contentType: 'text/javascript', body: script })
    : route.fulfill({ contentType: 'text/html', body: '<!doctype html><main></main>' }));
  await page.goto('http://localhost/');
  const evidence = await page.evaluate(async () => {
    const { UiControls } = await import('/controls.js');
    const root = document.querySelector('main');
    const ui = new UiControls(root);
    root.innerHTML = `<button>Same</button><button>Same</button><button disabled>Disabled</button>
      <label>Public<input type="text"><span data-user-only>SECRET</span></label>
      <input type="password" value="SECRET"><button data-user-only>SECRET</button>
      <a href="command:never"><button>SECRET</button></a><iframe srcdoc="<button>SECRET</button>"></iframe>
      <select aria-label="Which"><option value="A">First</option>
      <optgroup disabled><option value="B">Disabled</option></optgroup><option value="C">Last</option></select>
      <div style="height:30px;overflow:auto"><button>First row</button><div style="height:100px"></div><button>Last row</button></div>`;
    const snapshot = () => ui.snapshot().items;
    const find = name => snapshot().find(item => item.name === name);
    const act = async (item, extra = {}, begin = async () => {}, valid = () => true) =>
      (await ui.act({ action: 'click', control_ref: item.control_ref, ...extra }, begin, valid)).state;
    const clicks = [];
    root.addEventListener('click', event => clicks.push(event.target.textContent));
    const initial = snapshot();
    const same = initial.filter(item => item.name === 'Same');
    const clicked = await act(same[1]);
    const old = find('Same');
    root.firstChild.textContent = 'Reused';
    const recycled = await act(old);
    const changed = await act(find('Reused'), {}, async () => { root.firstChild.disabled = true; });
    let active = true;
    const revoked = await act(find('Same'), {}, async () => { active = false; }, () => active);
    const choose = value => act(find('Which'), { action: 'select', value });
    const disabled = await choose('B'), selected = await choose('C');
    await act(snapshot().find(item => item.role === 'scroll'), { action: 'scroll', delta: 160 });
    const scrolled = !!find('Last row') && !find('First row');
    const stale = find('Same');
    const dialog = document.createElement('dialog');
    dialog.innerHTML = '<button>Dialog only</button>';
    root.append(dialog);
    dialog.showModal();
    const covered = await act(stale), modal = snapshot().map(item => item.name);
    dialog.close();
    const secret = JSON.stringify(initial).includes('SECRET');
    root.innerHTML = '<button>x</button>'.repeat(90);
    const count = ui.snapshot();
    root.innerHTML = ('<input type="text" data-public-value value="' + '测'.repeat(2048) + '">').repeat(8);
    const budget = ui.snapshot();
    ui.dispose();
    return { clicks, clicked, recycled, changed, revoked, disabled, selected, scrolled, covered, modal, secret,
      disabledRef: !!initial.find(item => item.name === 'Disabled')?.control_ref,
      distinct: same.length === 2 && same[0].control_ref !== same[1].control_ref,
      count: count.items.length, truncated: count.truncated && budget.truncated, bytes: new TextEncoder().encode(JSON.stringify(budget)).length };
  });
  const { bytes, ...states } = evidence;
  assert.deepEqual(states, { clicks: ['Same'], clicked: 'dispatched', recycled: 'expired_control', changed: 'expired_control',
    revoked: 'expired_control', disabled: 'unsupported', selected: 'dispatched', scrolled: true, covered: 'expired_control',
    modal: ['Dialog only'], secret: false, disabledRef: false, distinct: true, count: 64, truncated: true });
  assert.ok(bytes > 6000 && bytes <= 12288);
  await scope.writeResult('passed', evidence);
} finally { await scope.close(); }
