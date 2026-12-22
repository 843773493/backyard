import { chromium } from 'playwright';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { runDeletedThreadHistory } from '../../../../support/workbench/scenarios/deleted_thread_history.mjs';

const required = name => { const value = process.env[name]; if (!value) throw new Error(`已删历史验收缺少 ${name}`); return value; };

async function launchChromium({ run, usePage }) {
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'), headless: true,
    args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('已删历史 Chromium', () => browser.close());
  const page = await browser.newPage({ viewport: { width: 1700, height: 1000 } });
  usePage(page);
  await page.goto(required('BACKYARD_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
  return { async reload() {
    await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
    await page.reload({ waitUntil: 'domcontentloaded' });
  } };
}

await runDeletedThreadHistory({
  run: TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_recent_history.py'), launch: launchChromium,
});
