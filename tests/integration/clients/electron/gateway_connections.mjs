import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { verifyConnectionThemes } from '../../../support/workbench/scenarios/gateway_connections.mjs';
import { launchElectron } from './launch.mjs';

const run = TestRunContext.fromTestFile('tests/integration/clients/electron/test_gateway_connections.py');
const artifacts = process.env.BACKYARD_ELECTRON_ARTIFACTS, port = process.env.BACKYARD_ELECTRON_CDP_PORT;
assert(artifacts && port);
const result = { phase: 'start', boundary: '双 Gateway、本机配对命令与 loopback 隧道', errors: [] };
let page;
try {
  const host = await launchElectron({ run, result, extraArgs: [`--remote-debugging-port=${port}`], usePage(value) {
    page = value;
    page.on('pageerror', error => result.errors.push(error.message));
  } });
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30000 });
  result.phase = 'connections';
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.gateway.connections'));
  await verifyConnectionThemes(page, artifacts, port, { sameOrigin: true });
  await host.leave();
  result.phase = 'complete';
} finally {
  try { await run.close(); }
  finally { await writeFile(path.join(artifacts, 'native-gateway.json'), JSON.stringify(result, null, 2) + '\n'); }
}
