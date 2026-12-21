import { chromium } from 'playwright';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { runRecentHistory } from '../../../../support/workbench/scenarios/recent_history.mjs';

const required = name => { const value = process.env[name]; if (!value) throw new Error(`最近历史验收缺少 ${name}`); return value; };

async function launchChromium({ run, usePage }) {
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'), headless: true,
    args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('最近历史 Chromium', () => browser.close());
  const page = await browser.newPage({ viewport: { width: 1700, height: 1000 } });
  usePage(page);
  const baseUrl = required('BACKYARD_BROWSER_BASE_URL');
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  const save = () => page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  return { baseUrl, beforeStorageFault: save,
    async reload() { await save(); await page.reload({ waitUntil: 'domcontentloaded' }); },
    async restoreAfterFault() { await page.goto(baseUrl, { waitUntil: 'domcontentloaded' }); },
  };
}

await runRecentHistory({
  run: TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_recent_history.py'), launch: launchChromium,
});
