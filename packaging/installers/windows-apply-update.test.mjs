import { expect, test } from "bun:test";
import { randomUUID } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import path from "node:path";
import { build } from "esbuild";
import { waitForWindowsUpdateCommit } from "../../packages/launcher/src/configuration/windows-trial.mjs";

const python = path.resolve(".venv/bin/python");
const output = path.resolve("out/tests/packaging/installers/windows-apply-update");

test.skipIf(process.platform === "win32")("在线更新只读取当前用户对应该发行版的安装登记", async () => {
  const runId = randomUUID();
  const root = path.join(output, "workspace", runId);
  const artifacts = path.join(output, "artifacts", runId);
  const runtime = path.join(root, "runtime");
  const systemRoot = path.join(root, "windows");
  const shell = path.join(systemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
  const worker = path.join(root, "worker.mjs");
  const captured = path.join(artifacts, "registry-command.ps1");
  mkdirSync(runtime, { recursive: true });
  mkdirSync(path.dirname(shell), { recursive: true });
  mkdirSync(artifacts, { recursive: true });
  writeFileSync(shell, '#!/bin/sh\nprintf "%s" "$4" > "$BACKYARD_TEST_REGISTRY_COMMAND"\nprintf "%s" "$BACKYARD_TEST_INSTALLATION"\n', { mode: 0o700 });
  writeFileSync(path.join(runtime, ".backyard-components.ini"),
    `[installation]\ntarget=windows-x64\nprotocol=1\nversion=1.2.3\ncommit=${"a".repeat(40)}\ngeneration={${runId}}\n`);
  await build({
    entryPoints: ["packaging/installers/windows-apply-update.mjs"], outfile: worker,
    bundle: true, platform: "node", format: "esm", target: "node22",
    banner: { js: `Object.defineProperty(process, "execPath", { value: ${JSON.stringify(path.join(runtime, "node", "node.exe"))} });` },
  });
  for (const [edition, name] of [
    ["stable", "Backyard"],
    ["insiders", "Backyard Insiders"],
  ]) {
    writeFileSync(path.join(runtime, ".backyard-update-trust.json"), JSON.stringify({
      channel: edition, edition, protocol: 1, public_key: "unused", base_url: "https://example.test/",
    }));
    const result = Bun.spawnSync([process.execPath, worker, "invalid-plan", "--prepare"], {
      cwd: root, timeout: 10_000, env: { ...process.env, SystemRoot: systemRoot,
        BACKYARD_TEST_REGISTRY_COMMAND: captured,
        BACKYARD_TEST_INSTALLATION: JSON.stringify({ location: root, version: "1.2.3" }) },
    });
    const command = readFileSync(captured, "utf8");
    expect(command).toContain("OpenBaseKey('CurrentUser', 'Registry64')");
    expect(command).toContain(`OpenSubKey('SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\${name}')`);
    expect(result.stderr.toString()).toContain("更新缓存与当前安装的 Home 不一致");
  }
});

test.skipIf(process.platform === "win32" || !existsSync(python))(
  "在线更新预检允许受支持的升级，停写后复核并拒绝未知来源",
  async () => {
    const runId = randomUUID();
    const workspace = path.join(output, "workspace", runId);
    const artifacts = path.join(output, "artifacts", runId);
    const root = path.join(workspace, "Backyard");
    const backyardHome = path.join(workspace, "Home");
    const updates = path.join(root, ".backyard-updates");
    const id = randomUUID();
    const runRoot = path.join(updates, id);
    const incoming = path.join(root, ".backyard-incoming", "runtime");
    const installed = path.join(root, "runtime");
    const application = path.join(incoming, "application");
    const active = path.join(updates, "active.json");
    const source = path.join(backyardHome, "source.json");
    const worker = path.join(workspace, "update-worker.mjs");
    const from = "{" + randomUUID() + "}";
    function write(file, body, mode) {
      mkdirSync(path.dirname(file), { recursive: true });
      writeFileSync(file, body, { mode });
    }
    write(path.join(runRoot, "receipt-plan.json"), JSON.stringify({
      id, backyardHome, from, sourceVersion: "1.2.3", to: "1.2.4",
      sequence: 2, indexDigest: "a".repeat(64), expiresAt: Date.now() + 60_000,
    }));
    write(path.join(installed, ".backyard-components.ini"),
      `[installation]\ntarget=windows-x64\nprotocol=1\nversion=1.2.3\ncommit=${"a".repeat(40)}\ngeneration=${from}\n`);
    write(path.join(installed, ".backyard-update-trust.json"), JSON.stringify({
      channel: "test", protocol: 1, public_key: "unused", base_url: "https://example.test/",
    }));
    write(path.join(backyardHome, "state", "launcher.lock"), JSON.stringify({
      pid: 123, version: "1.2.3", manifest_path: path.join(installed, "runtime-manifest.json"),
    }));
    write(path.join(installed, "python", "Lib", "site-packages", "preview_owner.py"),
      'raise RuntimeError("误用了旧依赖")\n');
    write(path.join(incoming, "python", "Lib", "site-packages", "preview_owner.py"),
      'component = "candidate"\n');
    write(path.join(incoming, "runtime-manifest.json"), 'candidate-runtime');
    write(path.join(installed, "python", "python.exe"), '#!/bin/sh\nexit 98\n', 0o700);
    write(path.join(incoming, "python", "python.exe"), '#!/bin/sh\nexec "$BACKYARD_TEST_PYTHON" "$@"\n', 0o700);
    write(path.join(application, "configs", "cli.py"), `
import json
import os
from pathlib import Path
import sys
from preview_owner import component

def main():
    assert component == "candidate"
    assert sys.argv[1:] == ["migrate", "--preview", "--project-root", str(Path.cwd())]
    manifest = Path(os.environ["BACKYARD_RUNTIME_MANIFEST"])
    assert manifest == Path.cwd().parent / "runtime-manifest.json" and manifest.read_text() == "candidate-runtime"
    source = json.loads((Path(os.environ["BACKYARD_HOME"]) / "source.json").read_text())
    if source == "unknown":
        raise ValueError("来源版本未知，保留原件")
    print(json.dumps({"read_only": True, "upgrade_required": source == "old"}))
`);
    await build({ entryPoints: ["packaging/installers/windows-apply-update.mjs"], outfile: worker,
      bundle: true, platform: "node", format: "esm", target: "node22",
      banner: { js: "import { createRequire as createNativeRequire } from 'node:module'; const require = createNativeRequire(import.meta.url);" } });

    mkdirSync(artifacts, { recursive: true });
    function run(label, phase) {
      const log = path.join(artifacts, label + ".install.log");
      const cmd = [process.execPath, worker, "--worker", phase, root, runRoot, log];
      const result = Bun.spawnSync(cmd, { env: { ...process.env, BACKYARD_TEST_PYTHON: python }, timeout: 15_000 });
      const stdout = result.stdout.toString();
      const stderr = result.stderr.toString();
      write(path.join(artifacts, label + ".json"), JSON.stringify({ cmd, exitCode: result.exitCode, stdout, stderr }));
      return { status: result.exitCode, stdout, stderr };
    }
    write(source, '"unknown"');
    const rejected = run("unknown-before-stop", "accept");
    expect(rejected.status).not.toBe(0);
    expect(readFileSync(path.join(artifacts, "unknown-before-stop.install.log"), "utf16le")).toContain("来源版本未知");
    expect(existsSync(active)).toBe(false);
    expect(existsSync(path.join(updates, "accepted.json"))).toBe(false);
    expect(readFileSync(source, "utf8")).toBe('"unknown"');

    write(source, '"old"');
    expect(run("supported-before-stop", "accept").status).toBe(0);
    expect(JSON.parse(readFileSync(active, "utf8")).id).toBe(id);
    expect(run("migration-after-stop", "before-trial")).toEqual({ status: 10, stdout: "", stderr: "" });
    expect(readFileSync(source, "utf8")).toBe('"old"');

    write(source, '"current"');
    expect(run("compatible-after-stop", "before-trial")).toEqual({ status: 0, stdout: "", stderr: "" });
    renameSync(application, path.join(installed, "application"));
    renameSync(path.join(incoming, "runtime-manifest.json"), path.join(installed, "runtime-manifest.json"));
    expect(run("runtime-only-reuses-application", "before-trial")).toEqual({ status: 0, stdout: "", stderr: "" });
    write(source, '"unknown"');
    expect(run("unknown-after-stop", "before-trial").status).toBe(1);
    expect(JSON.parse(readFileSync(active, "utf8")).id).toBe(id);

    const trial = JSON.parse(readFileSync(active, "utf8"));
    write(trial.receipt, JSON.stringify({ id, version: trial.to, pid: 123, backyardHome,
      error: "候选工作台未能初始化 Gateway" }));
    const failure = run("trial-reports-startup-error", "ready");
    expect(failure.status).toBe(1);
    expect(readFileSync(path.join(artifacts, "trial-reports-startup-error.install.log"), "utf16le"))
      .toContain("试启动桌面失败：候选工作台未能初始化 Gateway");
    expect(existsSync(path.join(runRoot, "ready.json"))).toBe(false);
    expect(JSON.parse(readFileSync(active, "utf8")).id).toBe(id);

    const cache = path.join(backyardHome, "installations", "windows-update");
    const archive = path.join(cache, trial.indexDigest, "cached.tar.gz");
    const offline = path.join(cache, "Backyard-offline.exe");
    write(archive, "更新缓存");
    write(offline, "用户下载");
    const abandoned = path.join(updates, randomUUID(), "receipt-plan.json");
    write(abandoned, "未结算事务");
    const blocked = new AbortController();
    const pendingCommit = waitForWindowsUpdateCommit(root, trial, blocked.signal);
    blocked.abort();
    await expect(pendingCommit).rejects.toThrow();
    expect(existsSync(archive)).toBe(true);

    expect(run("rollback-keeps-cached-archives", "rollback").status).toBe(0);
    expect(await waitForWindowsUpdateCommit(root, trial)).toBeNull();
    expect(existsSync(archive)).toBe(true);
    const oldSettled = path.join(updates, randomUUID(), "committed");
    write(oldSettled, "{}");
    write(source, '"current"');
    expect(run("retry-reclaims-settled-staging", "accept").status).toBe(0);
    expect(existsSync(oldSettled)).toBe(false);
    expect(existsSync(abandoned)).toBe(true);

    const committed = waitForWindowsUpdateCommit(root, trial);
    expect(run("commit-releases-owned-download", "commit").status).toBe(0);
    expect(await committed).toBe(path.dirname(archive));
    await expect(waitForWindowsUpdateCommit(root, { ...trial, to: "0.0.0" })).rejects.toThrow("事务归属变化");
    expect(existsSync(archive)).toBe(true);
    expect(existsSync(offline)).toBe(true);
    expect(existsSync(abandoned)).toBe(true);
  },
  80_000,
);
