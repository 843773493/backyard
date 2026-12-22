import { spawnSync } from "node:child_process";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { loadRuntimeManifest, resolveNodeExecutable } from "../../../packages/launcher/src/configuration/runtime-manifest.mjs";

const marker = "BACKYARD_INSTALLED_PROCESS_RUNTIME";
const pipeCommand = `print("${marker}"); raise SystemExit(37)`;
const ptyProbe = `
import assert from "node:assert/strict";
import { finished } from "node:stream/promises";
const [moduleUrl, root, python, marker] = process.argv.slice(1);
const { spawnOwnedProcess, processSupervisorPath } = await import(moduleUrl);
const child = await spawnOwnedProcess(processSupervisorPath(root),
  [python, "-I", "-c", "import os; assert os.isatty(0) and os.isatty(1); print(" +
    JSON.stringify(marker) + "); raise SystemExit(37)"],
  { pty: { cols: 80, rows: 24 }, stderr: "inherit", startupTimeout: 5000 });
let output = "";
child.stdout.setEncoding("utf8");
child.stdout.on("data", chunk => { output += chunk; });
try {
  const [result] = await Promise.all([child.exited, finished(child.stdout, { writable: false, cleanup: true })]);
  if (result.error) throw result.error;
  assert.equal(result.code, 37, output);
  assert.ok(output.includes(marker), output);
} finally {
  child.closeOwner();
}
`;

export function verifyInstalledProcessRuntime(manifestPath, environment) {
  const runtime = loadRuntimeManifest(manifestPath);
  const root = runtime.applicationRoot;
  const python = runtime.pythonExecutable;
  // Windows 的 PATH 键不区分大小写，保留系统目录等环境，移除所有 PATH 来源。
  const env = Object.fromEntries(Object.entries(environment).filter(([key]) => key.toUpperCase() !== "PATH"));
  const options = { cwd: runtime.runtimeRoot, env: { ...env, PATH: "" }, encoding: "utf8", timeout: 15000, windowsHide: true };
  const pipe = spawnSync(python, ["-I", path.join(root, "backyard_process_runtime.py"),
    "--runtime-root", root, "--timeout-seconds", "5", "--", python, "-I", "-c", pipeCommand], options);
  if (pipe.error) throw pipe.error;
  if (pipe.status !== 37 || pipe.stdout.trim() !== marker) {
    throw new Error(`安装运行时管道回执失败: exit=${pipe.status}, stdout=${pipe.stdout}, stderr=${pipe.stderr}`);
  }
  const binding = pathToFileURL(path.join(root, "packages/process-runtime/bindings/node/process-runtime.mjs")).href;
  const pty = spawnSync(resolveNodeExecutable(runtime), ["--input-type=module", "-e", ptyProbe,
    binding, root, python, marker], options);
  if (pty.error) throw pty.error;
  if (pty.status !== 0) throw new Error(`安装运行时 PTY 回执失败: exit=${pty.status}, stderr=${pty.stderr}`);
}
