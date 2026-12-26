import { afterAll, afterEach, expect, mock, spyOn, test } from "bun:test";
import { randomUUID } from "node:crypto";
import * as fs from "node:fs/promises";
import path from "node:path";
import { testWorkspace } from "../paths.mjs";
import { BrowserManager } from "../../src/browser/server/browserManager.js";
import { migrateCheckpoints } from "../../src/browser/server/migrations/v1_json_to_v2_bcp.js";
import { captureBrowserCheckpoint } from "../../src/browser/server/resources/browserCheckpoint.js";

const root = testWorkspace(import.meta.url);
const sourceVersion = "1.0.23-insiders";
const commit = { sourceVersion, preview: false };
const preview = { sourceVersion, preview: true };
afterAll(() => fs.rm(root, { recursive: true, force: true }));
afterEach(() => mock.restore());

async function fixture() {
  const workspaceRoot = path.join(root, randomUUID());
  await fs.cp(path.join(import.meta.dirname, "../fixtures/browser_state_store_workspace"), workspaceRoot, { recursive: true });
  const options = { workspaceRoot, stateDir: path.join(workspaceRoot, ".bkyd", "browser-manager"),
    workspaceId: "00000000-0000-4000-8000-000000000001", gatewayId: randomUUID() };
  const store = new BrowserManager(options).stateStore;
  await fs.mkdir(store.checkpointDir, { recursive: true });
  const id = `browser_${randomUUID().replaceAll("-", "")}`;
  const pageId = `page_${randomUUID().replaceAll("-", "")}`;
  const page = { url: () => "about:blank", isClosed: () => false, title: async () => "示例",
    evaluate: async () => ({ scroll_x: 0, scroll_y: 0, controls: [], session_storage: null }) };
  const createdAt = new Date().toISOString();
  const data = await captureBrowserCheckpoint({ id, activePageId: id,
    pageEntries: new Map([[id, { pageId: id, page, createdAt }], [pageId, { pageId, page, createdAt }]]),
    context: { storageState: async () => ({ cookies: [{ domain: "example.com", name: "cookie", value: "private-value" }], origins: [] }) },
  });
  const file = store.checkpointPath(id);
  async function save() {
    const raw = Buffer.from(`${JSON.stringify(data)}\n`);
    await fs.writeFile(file, raw);
    await store.write({ browsers: [{ browser_id: id, workspace_id: store.workspaceId, transport_owner_revision: 1,
      status: "running", resource_state: "discarded", reconciliation_status: "verified",
      checkpoint: { size_bytes: raw.length, created_at: data.created_at, version: 1, capabilities: data.capabilities },
    }] });
    return raw;
  }
  return { options, store, id, data, file, backup: `${file}.v1.bcp`, save, raw: await save() };
}

test("准确来源只读预检、备份后中断重入、原 Manager 冷恢复和幂等执行", async () => {
  const { options, store, id, file, backup, data, raw } = await fixture();
  const plan = await migrateCheckpoints(store, preview);
  expect(plan).toMatchObject({ state: "migration_required", count: 1 });
  const apply = () => migrateCheckpoints(store, { ...commit, expectedProof: plan.proof });
  await fs.writeFile(file, raw.toString().replace("private-value", "changed-value"));
  await expect(apply()).rejects.toThrow("预检后发生变化");
  await fs.writeFile(file, raw);
  expect((await fs.readdir(store.stateDir)).sort()).toEqual(["browsers.json", "checkpoints"]);
  expect(await fs.readdir(store.checkpointDir)).toEqual([path.basename(file)]);
  const rename = fs.rename;
  spyOn(fs, "rename").mockImplementation(async (from, to) => {
    if (to === file) throw new Error("发布中断");
    return rename(from, to);
  });
  await expect(apply()).rejects.toThrow("发布中断");
  mock.restore();
  expect(await fs.readFile(file)).toEqual(raw);
  const saved = await fs.readFile(backup);
  expect(saved.includes("private-value")).toBe(false);
  expect(await store.decodeCheckpoint(id, saved)).toEqual(raw);
  const key = await fs.readFile(store.checkpointKeyPath);
  await fs.rm(store.checkpointKeyPath);
  await expect(migrateCheckpoints(store, commit)).rejects.toMatchObject({ code: "ENOENT" });
  await fs.writeFile(store.checkpointKeyPath, key, { flag: "wx", mode: 0o600 });
  const retry = await migrateCheckpoints(store, preview);
  expect(await migrateCheckpoints(store, { ...commit, expectedProof: retry.proof })).toEqual({ state: "completed", count: 1 });
  expect(await fs.readFile(file)).toEqual(saved);
  expect((await migrateCheckpoints(store, preview)).count).toBe(0);
  expect(await fs.readFile(backup)).toEqual(saved);
  const cold = new BrowserManager(options);
  await cold.init();
  expect(JSON.parse(await fs.readFile(store.stateFile, "utf8")).checkpoint_format).toBe("BCP2");
  expect(cold.get(id).record.checkpoint.size_bytes).toBe(saved.length);
  expect(await cold.stateStore.readCheckpoint(id)).toEqual(data);
  expect((await cold.stateStore.checkpointBudgetSnapshot()).used_bytes).toBe(saved.length);
});

test.each(["表单", "未知格式", "错身份", "错标签身份", "配额", "来源不符", "非法 JSON"])("%s 阻断，原件与敏感值不外泄", async problem => {
  const { store, data, file, save } = await fixture();
  if (problem === "表单") data.pages[0].controls.push({ selector: "#search", value: "private-value", checked: false, selected_values: null });
  if (problem === "未知格式") data.version = 2;
  if (problem === "错身份") data.browser_id = "browser_wrong";
  if (problem === "错标签身份") data.active_page_id = data.pages[0].page_id = `browser_${randomUUID().replaceAll("-", "")}`;
  let original = await save();
  if (problem === "配额") store.checkpointLimits.workspaceCheckpointMaxBytes = original.length;
  if (problem === "非法 JSON") await fs.writeFile(file, original = Buffer.from("private-value"));
  for (const mode of [preview, commit]) {
    const error = await migrateCheckpoints(store, problem === "来源不符" ? { ...mode, sourceVersion: "1.0.22-insiders" } : mode).catch(e => e);
    expect(error).toBeInstanceOf(Error);
    expect(error.message).not.toContain("private-value");
    if (problem === "表单") expect(error.message).toContain("控件类型");
    expect(await fs.readFile(file)).toEqual(original);
    expect((await fs.readdir(store.stateDir)).sort()).toEqual(["browsers.json", "checkpoints"]);
  }
});
