import { test, expect } from "bun:test";
import { randomUUID } from "node:crypto";
import { mkdir, readdir, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { enableNpmRelease, generationLocation, npmSelection } from "./configuration/component-installation.mjs";
import { automaticCandidateAllowed, writeInstallationRecord } from "./configuration/installation-selection.mjs";
import { npmSwitchPath, readNpmSwitch } from "./instance-lock.mjs";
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
