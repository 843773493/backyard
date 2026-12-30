import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { runFileCanonical } from '../../../../support/workbench/scenarios/file_canonical.mjs';

const required = name => { if (!process.env[name]) throw new Error(`文件身份验收缺少 ${name}`); return process.env[name]; };

async function launchChromium({ run, observe, usePage }) {
  const cdp = required('BACKYARD_BROWSER_CDP_PORT');
  const browser = await observe('browser.launch', () => chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-port=' + cdp] }));
  run.addCleanup('canonical-browser', () => observe('browser.close', () => browser.close()));
  const context = await observe('browser.newContext', () => browser.newContext({ viewport: { width: 1900, height: 1150 } }));
  run.addCleanup('canonical-context', () => observe('context.close', () => context.close()));
  const page = await observe('context.newPage', () => context.newPage());
  usePage(page);
  const baseUrl = required('BACKYARD_BROWSER_BASE_URL');
  const leave = async () => {
    await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
    await page.goto(new URL('/api/gateway/health', baseUrl).href);
  };
  return { baseUrl, leave,
    async dropTheme(name, theme) {
      const selecting = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
      const picker = page.locator('.quick-input-widget');
      await picker.locator('input').first().fill(name);
      await picker.locator('.monaco-list-row').filter({ hasText: name }).first().click();
      await selecting;
      await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + theme + '(?: |$)'));
    },
    async inspectDrop(kind) {
      const selectors = {
        tree: '.backyard-react-surface >> .files-tree-root',
        composer: '.backyard-react-surface >> footer.composer',
        browse: '.backyard-react-surface >> .browse-workspace-files .files-tree-root',
        menu: '.backyard-file-tree-menu',
      };
      const prefix = required('BACKYARD_BROWSER_RESULT_PATH') + '.' + kind;
      await page.screenshot({ path: prefix + '.png' });
      const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
        '--cdp', 'http://127.0.0.1:' + cdp, '--selector', selectors[kind]],
        { timeout: 25_000 });
      await writeFile(prefix + '.log', stdout + stderr);
      expect(stdout + stderr).not.toContain('[低对比度]');
    },
    async reload() {
      await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
      await page.reload({ waitUntil: 'domcontentloaded' });
    },
    async restore() { await page.goto(baseUrl, { waitUntil: 'domcontentloaded' }); },
  };
}

await runFileCanonical({ run: TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_file_canonical.py'), launch: launchChromium });
