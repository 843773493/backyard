import "fake-indexeddb/auto";
import { expect, test } from "bun:test";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import { openBrowserDatabase } from "../../browserPersistence";
import { messageSubmissionKey } from "../../messageSubmissions/storage";
import { createDefaultWebUiSettings } from "../preferences";
import { migrateUiSettingsV1ToV2 } from "./v1_indexeddb_to_v2_indexeddb";
import { migrateUiSettingsV2ToV3 } from "./v2_indexeddb_to_v3_indexeddb";

const key = (gateway: string) => JSON.stringify([gateway, "settings"]);
const backup = (gateway: string) => JSON.stringify([gateway, "settings-backup", "v1_indexeddb_to_v2_indexeddb"]);
const legacy = (policy: unknown) => ({ ...createDefaultWebUiSettings(), layout: { delivery_policy_default: policy, auxiliary_visible: true } });

async function seed(name: string, entries: [string, unknown][], version = 1): Promise<void> {
  const db = await openBrowserDatabase({ name, version }, database => { database.createObjectStore("views"); });
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction("views", "readwrite");
      for (const [key, value] of entries) tx.objectStore("views").put(value, key);
      tx.oncomplete = () => resolve(); tx.onabort = () => reject(tx.error);
    });
  } finally { db.close(); }
}
const upgrade = (name: string) => openBrowserDatabase({ name, version: 2 }, (_db, tx, _old, fail) => migrateUiSettingsV1ToV2(tx.objectStore("views"), fail));
async function read(db: IDBDatabase): Promise<Map<string, unknown>> {
  return new Promise((resolve, reject) => {
    const tx = db.transaction("views", "readonly"), store = tx.objectStore("views");
    const keys = store.getAllKeys(), values = store.getAll();
    tx.oncomplete = () => resolve(new Map(keys.result.map((key, i) => [String(key), values.result[i]])));
    tx.onabort = () => reject(tx.error);
  });
}

test("v1 升级备份原值、保留作用域及其它偏好，v2 重开不重复写入", async () => {
  const name = "ui-policy-v1-success", turn = legacy("after_turn"), interrupt = legacy("after_interrupt");
  const unchanged = { ...createDefaultWebUiSettings(), layout: { queue_dispatch_policy_default: "after_execution" } };
  await seed(name, [[key("a"), turn], [key("b"), interrupt], [key("current"), unchanged], ["draft", "未发送正文"], ["history", { body: "原历史" }]]);
  const first = await upgrade(name);
  let records: Map<string, unknown>;
  try {
    records = await read(first);
    expect(first.version).toBe(2);
    expect(records.get(key("a"))).toEqual({ ...turn, layout: { queue_dispatch_policy_default: "after_execution", auxiliary_visible: true } });
    expect(records.get(key("b"))).toEqual({ ...interrupt, layout: { queue_dispatch_policy_default: "after_execution_interrupt", auxiliary_visible: true } });
    expect(records.get(backup("a"))).toEqual(turn);
    expect(records.get(backup("b"))).toEqual(interrupt);
    expect(records.get(key("current"))).toEqual(unchanged);
    expect(records.get("draft")).toBe("未发送正文");
    expect(records.get("history")).toEqual({ body: "原历史" });
  } finally { first.close(); }
  const reopened = await openBrowserDatabase({ name, version: 2 }, () => { throw new Error("当前版本不得再次迁移"); });
  try { expect(await read(reopened)).toEqual(records!); } finally { reopened.close(); }
});

test.each([
  ["tool-result", legacy("after_tool_result")],
  ["unknown", legacy("unknown")],
  ["conflict", { ...legacy("after_turn"), layout: { delivery_policy_default: "after_turn", queue_dispatch_policy_default: "after_execution_interrupt" } }],
  ["invalid-target", { ...legacy("after_turn"), layout: { delivery_policy_default: "after_turn", content_view: "unknown" } }],
])("%s 来源拒绝时整个升级回滚，版本、此前行和原件均保留", async (caseName, invalid) => {
  const name = `ui-policy-v1-${caseName}`, valid = legacy("after_turn");
  await seed(name, [[key("a"), valid], [key("z"), invalid]]);
  await expect(upgrade(name)).rejects.toThrow();
  const old = await openBrowserDatabase({ name });
  try {
    expect(old.version).toBe(1);
    expect(await read(old)).toEqual(new Map([[key("a"), valid], [key("z"), invalid]]));
  } finally { old.close(); }
});

test("并发打开只执行一次升级，空策略保留未选择语义", async () => {
  const name = "ui-policy-v1-concurrent", original = legacy(null);
  await seed(name, [[key("gateway"), original]]);
  const databases = await Promise.all([upgrade(name), upgrade(name)]);
  try {
    const rows = await read(databases[0]);
    expect(rows.size).toBe(2);
    expect(rows.get(backup("gateway"))).toEqual(original);
    expect(rows.get(key("gateway"))).toEqual({ ...original, layout: { queue_dispatch_policy_default: null, auxiliary_visible: true } });
  } finally { databases.forEach(db => db.close()); }
});

const upgradeViews = (name: string) => openBrowserDatabase({ name, version: 3 }, (_db, tx, from, fail) => {
  const store = tx.objectStore("views");
  if (from === 1) migrateUiSettingsV1ToV2(store, fail, () => migrateUiSettingsV2ToV3(store, fail));
  else migrateUiSettingsV2ToV3(store, fail);
});

test.each([1, 2])("views v%i 退役默认投递策略，保留备份、草稿和原提交", async version => {
  const name = `ui-policy-v${version}-retirement`;
  const v2 = { ...createDefaultWebUiSettings(), layout: { queue_dispatch_policy_default: "after_execution_interrupt", auxiliary_visible: true } };
  const original = version === 1 ? legacy("after_interrupt") : v2;
  const owner = { workspaceKey: gatewayWorkspaceKey({ gatewayId: "gateway", workspaceId: "00000000-0000-4000-8000-000000000082" }),
    sessionId: "session", threadId: "thread" };
  const submissionKey = messageSubmissionKey(owner);
  const submissions = [{ owner, state: "unconfirmed", createdAt: "2026-12-23T00:00:00Z", request: {
    operation_id: "op_pre_upgrade", message: { content: "结果未知的原正文", attachments: [{ file_id: "attachment-original" }] },
    run: { queue_dispatch_policy: "after_execution_interrupt" },
  } }];
  await seed(name, [[key("gateway"), original], ["draft", "原草稿"], [submissionKey, submissions]], version);
  const db = await upgradeViews(name);
  try {
    const rows = await read(db);
    expect(db.version).toBe(3);
    expect(rows.get(key("gateway"))).toEqual({ ...original, layout: { auxiliary_visible: true } });
    expect(rows.get(JSON.stringify(["gateway", "settings-backup", "v2_indexeddb_to_v3_indexeddb"]))).toEqual(v2);
    if (version === 1) expect(rows.get(backup("gateway"))).toEqual(original);
    expect(rows.get("draft")).toBe("原草稿");
    expect(rows.get(submissionKey)).toEqual(submissions);
  } finally { db.close(); }
});

test("views v2 无法识别的默认策略使整个升级回滚", async () => {
  const name = "ui-policy-v2-retirement-rejected";
  const entries: [string, unknown][] = [
    [key("a"), { layout: { queue_dispatch_policy_default: "after_execution" } }],
    [key("z"), { layout: { queue_dispatch_policy_default: "unknown" } }],
  ];
  await seed(name, entries, 2);
  await expect(upgradeViews(name)).rejects.toThrow("浏览器 UI 默认投递策略无法识别");
  const db = await openBrowserDatabase({ name });
  try {
    expect(db.version).toBe(2);
    expect(await read(db)).toEqual(new Map(entries));
  } finally { db.close(); }
});
