import { mkdir } from 'node:fs/promises';
import { chromium } from 'playwright';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { runWebviewResourceCache } from '../../../../support/workbench/scenarios/webview_resource_cache.mjs';

const required = name => {
  if (!process.env[name]) throw new Error(`缺少环境变量 ${name}`);
  return process.env[name];
};

async function launchWeb({ run, result, usePage }) {
  const profile = required('BACKYARD_WEBVIEW_PROFILE');
  await mkdir(profile, { recursive: true });
  let context;
  const open = async () => {
    const instance = await chromium.launchPersistentContext(profile, {
      executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'),
      headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'],
    });
    context = instance;
    run.addCleanup('webview-persistent-browser', () => instance.close());
    usePage(instance.pages()[0] ?? await instance.newPage());
  };
  await open();
  result.boundary += '；独立 Web profile，正常关闭 Chromium 后同来源重启';
  return { baseUrl: required('BACKYARD_BROWSER_BASE_URL'),
    async reload() { await context.close(); await open(); },
  };
}

await runWebviewResourceCache({
  run: TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_webview_resource_cache.py'),
  launch: launchWeb,
});
