import { existsSync } from "node:fs";

import { connectLauncher } from "./gateway/client.mjs";
import { processIsAlive, readLauncherLock } from "./instance-lock.mjs";
import { captureRuntimeCommand } from "./runtime-command.mjs";

export async function buildDoctorReport({ runtime, backyardHome }) {
  const { stdout } = await captureRuntimeCommand(
    [runtime.nodeExecutable, "--version"], { cwd: runtime.applicationRoot },
  );
  const nodeVersion = stdout.trim();
  if (!nodeVersion) {
    throw new Error(`Node --version 未返回版本: ${runtime.nodeExecutable}`);
  }
  const lock = readLauncherLock(backyardHome);
  const active = lock?.value;
  const connection = active?.npm_entry && processIsAlive(active.pid)
    ? await connectLauncher({ backyardHome, instance: active, timeoutMs: 5_000 }) : null;
  return {
    ok: !connection?.maintenance,
    ...(connection && { service: connection.maintenance ? "maintenance" : "ready", url: connection.url }),
    distribution: runtime.distribution,
    version: runtime.version,
    platform: process.platform,
    architecture: process.arch,
    backyard_home: backyardHome,
    manifest_path: runtime.manifestPath,
    runtime_root: runtime.runtimeRoot,
    python: {
      executable: runtime.pythonExecutable,
      exists: existsSync(runtime.pythonExecutable),
    },
    node: {
      source: runtime.node.source,
      executable: runtime.nodeExecutable,
      version: nodeVersion,
      exists: existsSync(runtime.nodeExecutable),
    },
    web_assets:
      runtime.webAssets === null
        ? null
        : {
            path: runtime.webAssets,
            exists: existsSync(runtime.webAssets),
          },
    chromium:
      runtime.chromiumExecutable === null
        ? null
        : {
            executable: runtime.chromiumExecutable,
            exists: existsSync(runtime.chromiumExecutable),
          },
    launcher_lock: lock,
  };
}

export function printDoctorReport(report, { json, stdout = process.stdout }) {
  if (json) {
    stdout.write(`${JSON.stringify(report, null, 2)}\n`);
    return;
  }
  stdout.write(`Backyard ${report.version} (${report.distribution})\n`);
  if (report.service) stdout.write(`服务: ${report.service} ${report.url}\n`);
  stdout.write(`平台: ${report.platform}-${report.architecture}\n`);
  stdout.write(`BACKYARD_HOME: ${report.backyard_home}\n`);
  stdout.write(`Manifest: ${report.manifest_path}\n`);
  stdout.write(`Python: ${report.python.executable}\n`);
  stdout.write(`Node: ${report.node.executable} ${report.node.version}\n`);
  stdout.write(
    `Launcher: ${
      report.launcher_lock === null
        ? "未运行"
        : `pid=${String(report.launcher_lock.value.pid)}`
    }\n`,
  );
}
