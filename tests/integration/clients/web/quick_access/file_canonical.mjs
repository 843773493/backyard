import { chromium } from 'playwright';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { runFileCanonical } from '../../../../support/workbench/scenarios/file_canonical.mjs';

const required = name => { if (!process.env[name]) throw new Error(`文件身份验收缺少 ${name}`); return process.env[name]; };

async function launchChromium({ run, observe, usePage }) {
  const browser = await observe('browser.launch', () => chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] }));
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
    async reload() {
      await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
      await page.reload({ waitUntil: 'domcontentloaded' });
    },
    async restore() { await page.goto(baseUrl, { waitUntil: 'domcontentloaded' }); },
  };
}

await runFileCanonical({ run: TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_file_canonical.py'), launch: launchChromium });
