import { chromium } from 'playwright';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { runThreadCacheCleanup } from '../../../../support/workbench/scenarios/thread_cache_cleanup.mjs';

const required = name => { const value = process.env[name]; if (!value) throw new Error(`历史缓存验收缺少 ${name}`); return value; };

async function launchChromium({ run, usePage }) {
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'), headless: true,
    args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('历史缓存 Chromium', () => browser.close());
  const page = await browser.newPage({ viewport: { width: 1700, height: 1000 } });
  usePage(page);
  return { baseUrl: required('BACKYARD_BROWSER_BASE_URL'),
    async reload() { await page.reload({ waitUntil: 'domcontentloaded' }); },
  };
}

await runThreadCacheCleanup({ run: TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_recent_history.py'), launch: launchChromium });
