import { test, expect } from "bun:test";
import { randomUUID } from "node:crypto";
import { mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { enableNpmRelease, enabledNpmRelease, generationLocation, npmSelection } from "./configuration/component-installation.mjs";
import { sha256 } from "./configuration/component-manifest.mjs";
import { automaticCandidateAllowed, writeInstallationRecord } from "./configuration/installation-selection.mjs";
import { acquireLauncherLock, npmSwitchPath, readNpmSwitch } from "./instance-lock.mjs";
import { readWorkbenchUpdate, recoverNpmSwitch } from "./npm-switch.mjs";

const root = path.resolve("out/tests/packages/launcher/src/npm-switch/workspace");
const target = "linux-x64";
const generation = (version, letter) => ({ target, version, manifest_sha256: letter.repeat(64) });
const a = generation("1.0.1", "a");
const b = generation("1.0.2", "b");
const c = generation("1.0.3", "c");

async function fixture() {
  const home = path.join(root, randomUUID());
  const entry = path.join(home, "prefix/package.json");
  await writeInstallationRecord(entry, { version: a.version });
  const file = item => path.join(generationLocation(home, item), "runtime-manifest.json");
  for (const item of [a, b, c]) {
    const dir = generationLocation(home, item);
    await mkdir(dir, { recursive: true });
    await writeFile(path.join(dir, ".backyard-complete.json"), JSON.stringify({
      digest: item.manifest_sha256, version: item.version, target, cacheKeys: [],
    }));
    await writeFile(file(item), JSON.stringify({
      schema_version: 1, distribution: "npm", version: item.version, python_executable: "python", application_root: "app",
      config_resources: Object.fromEntries(["gateway_inline", "gateway_schema", "workspace_inline", "workspace_schema"].map(key => [key, key])),
      skill_resources: "skills", bundled_plugins: [], node: { source: "bundled", executable: "node" },
    }));
  }
  await enableNpmRelease(home, entry, a, b, { operation: "B" });
  const pending = {
    protocol: 1, npm_entry: entry, npm_digest: a.manifest_sha256, trial: true, rollback: false,
    pid: 2147483647, token: randomUUID(), operation: randomUUID(), from: file(b), to: file(c),
  };
  await writeInstallationRecord(npmSwitchPath(home), pending);
  await writeInstallationRecord(path.join(home, "installations/last-workbench-update.json"), {
    protocol: 1, entry, operation: pending.operation, pid: pending.pid, status: "running", stage: "switching",
  });
  return { home, entry, pending };
}

test.each([true, false])("中断恢复只服从原子版本选择，重复恢复幂等 committed=%s", async committed => {
  const { home, entry, pending } = await fixture();
  await expect(recoverNpmSwitch(home, entry + "-other", a)).rejects.toThrow("不一致");
  expect(readNpmSwitch(home)).toEqual(pending);
  if (committed) await enableNpmRelease(home, entry, a, c, { operation: pending.operation });
  await recoverNpmSwitch(home, entry, a);
  await recoverNpmSwitch(home, entry, a);
  const state = await npmSelection(home, entry);
  expect(state.current.version).toBe(committed ? c.version : b.version);
  expect(state.previous.version).toBe(committed ? b.version : a.version);
  expect(readNpmSwitch(home)).toBeNull();
  expect((await readWorkbenchUpdate(home, entry)).status).toBe(committed ? "updated" : "failed");
  expect(automaticCandidateAllowed(state, c)).toBe(committed);
  expect((await readdir(path.join(home, "installations/generations"))).sort()).toEqual(
    (committed ? [b, c] : [a, b]).map(item => item.manifest_sha256));
});

test.each([false, true])("中断后无需读取未选中的损坏代 committed=%s", async committed => {
  const { home, entry, pending } = await fixture();
  if (committed) await enableNpmRelease(home, entry, a, c, { operation: pending.operation });
  await rm(committed ? pending.from : pending.to);
  await recoverNpmSwitch(home, entry, a);
  expect((await npmSelection(home, entry)).current.version).toBe(committed ? c.version : b.version);
  expect(readNpmSwitch(home)).toBeNull();
});

test("显式回退只允许上一版，撤销目标不再自动重装", async () => {
  const { home, entry } = await fixture();
  await recoverNpmSwitch(home, entry, a);
  await expect(enableNpmRelease(home, entry, a, c, { rollback: true })).rejects.toThrow("上一版");
  await enableNpmRelease(home, entry, a, a, { rollback: true, operation: "undo" });
  const state = await npmSelection(home, entry);
  expect(state.current.version).toBe(a.version);
  expect(state.previous).toBeNull();
  expect(automaticCandidateAllowed(state, b)).toBe(false);
  expect(automaticCandidateAllowed(state, c)).toBe(true);
});

test("中断记录不得将已提交的另一代恢复成旧来源", async () => {
  const { home, entry, pending } = await fixture();
  await enableNpmRelease(home, entry, a, c, { operation: "another" });
  await expect(recoverNpmSwitch(home, entry, a)).rejects.toThrow("来源");
  expect(readNpmSwitch(home)).toEqual(pending);
  expect((await npmSelection(home, entry)).current.version).toBe(c.version);
});

test("旧更新进程结算后迁移选择，保留原 npm 启动入口和签名序号", async () => {
  const { home, entry, pending } = await fixture();
  const file = path.join(home, "installations", "npm-entries", sha256(entry) + ".json");
  const channels = { ["d".repeat(64)]: { sequence: 10, digest: "e".repeat(64) } };
  const legacy = {
    channels,
    enabled: { entry, npm_digest: a.manifest_sha256, version: b.version, manifest_sha256: b.manifest_sha256 },
  };
  await writeInstallationRecord(file, legacy);
  expect((await npmSelection(home, entry)).current.version).toBe(b.version);
  expect(JSON.parse(await readFile(file, "utf8"))).toEqual(legacy);
  // 旧进程在目标就绪后提交，再释放切换记录。
  legacy.enabled = { ...legacy.enabled, version: c.version, manifest_sha256: c.manifest_sha256 };
  await writeInstallationRecord(file, legacy);
  await rm(npmSwitchPath(home));
  const selected = await enabledNpmRelease(home, entry, a);
  expect(selected).toEqual(c);
  const persisted = await npmSelection(home, entry);
  expect(persisted).toMatchObject({ protocol: 1, entry, channels, current: { version: c.version, manifest_sha256: c.manifest_sha256 } });
  const backup = `${file}.v1.${sha256(JSON.stringify(legacy))}.bak`;
  expect(JSON.parse(await readFile(backup, "utf8"))).toEqual(legacy);
  expect(await npmSelection(home, entry)).toEqual(persisted);
  await enableNpmRelease(home, entry, a, b, { operation: pending.operation, source: c });
  const updated = JSON.parse(await readFile(file, "utf8"));
  expect(updated.enabled).toEqual({ ...legacy.enabled, version: b.version, manifest_sha256: b.manifest_sha256 });
  expect(updated.previous.version).toBe(c.version);
  expect(updated.channels).toEqual(channels);
  await enableNpmRelease(home, entry, a, c, { rollback: true });
  expect((await enabledNpmRelease(home, entry, a)).version).toBe(c.version);
});

test("未知 npm 安装记录或缺失运行时代时保留原件", async () => {
  const { home, entry } = await fixture();
  await rm(npmSwitchPath(home));
  const file = path.join(home, "installations", "npm-entries", sha256(entry) + ".json");
  const state = { channels: {}, enabled: { entry, npm_digest: a.manifest_sha256,
    version: "1.0.8", manifest_sha256: "e".repeat(64) } };
  await writeInstallationRecord(file, state);
  await expect(npmSelection(home, entry)).rejects.toThrow("未准备");
  expect(JSON.parse(await readFile(file, "utf8"))).toEqual(state);
  state.enabled.entry += "-other";
  await writeInstallationRecord(file, state);
  await expect(npmSelection(home, entry)).rejects.toThrow("身份或协议无效");
  expect(JSON.parse(await readFile(file, "utf8"))).toEqual(state);
});

test("旧 Workbench 只能接续已提交到同一安装入口的成功回执", async () => {
  const { home, entry, pending } = await fixture();
  const receipt = path.join(home, "installations/last-workbench-update.json");
  const old = { operation: pending.operation, pid: process.pid, status: "updated", version: c.version };
  await writeInstallationRecord(receipt, old);
  expect(await readWorkbenchUpdate(home, entry)).toBeNull();
  await enableNpmRelease(home, entry, a, c, { operation: pending.operation });
  acquireLauncherLock({ backyardHome: home, npmEntry: entry, runtime: {
    distribution: "npm", version: c.version, manifestPath: pending.to,
  } });
  expect(await readWorkbenchUpdate(home, entry + "-other")).toBeNull();
  expect(await readWorkbenchUpdate(home, entry)).toMatchObject({ status: "updated", operation: pending.operation, version: c.version });
  await enableNpmRelease(home, entry, a, b, { rollback: true });
  expect(await readWorkbenchUpdate(home, entry)).toBeNull();
  expect(JSON.parse(await readFile(receipt, "utf8"))).toEqual(old);
});
