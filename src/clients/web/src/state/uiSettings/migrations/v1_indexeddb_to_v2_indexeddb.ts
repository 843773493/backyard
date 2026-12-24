import type { WebUiSettingsUpdate } from "../../../types/backend";
import { normalizeWebUiSettings } from "../preferences";

/** 用户授权的 views v1 来源；只升级具名设置，原值与目标在原 versionchange 事务发布。 */
export function migrateUiSettingsV1ToV2(store: IDBObjectStore, fail: (error: Error) => void, complete?: () => void): void {
  const request = store.openCursor();
  request.onsuccess = () => {
    const cursor = request.result;
    if (!cursor) { complete?.(); return; }
    try {
      if (typeof cursor.key === "string" && cursor.key.endsWith(',"settings"]')) {
        const owner: unknown = JSON.parse(cursor.key);
        if (!Array.isArray(owner) || owner.length !== 2 || typeof owner[0] !== "string" || !owner[0]) {
          throw new Error(`浏览器 UI 设置归属非法：${cursor.key}`);
        }
        const original = cursor.value as WebUiSettingsUpdate;
        const layout = original?.layout;
        if (layout && Object.hasOwn(layout, "delivery_policy_default")) {
          const legacy: unknown = Reflect.get(layout, "delivery_policy_default");
          let policy: "after_execution" | "after_execution_interrupt" | null | undefined;
          if (legacy === "after_turn") policy = "after_execution";
          else if (legacy === "after_interrupt") policy = "after_execution_interrupt";
          else if (legacy === null || legacy === undefined) policy = legacy;
          else throw new Error(`浏览器 UI 默认策略 ${JSON.stringify(legacy)} 无法自动迁移，请选择新的队列调度策略；原记录未修改`);
          if (Object.hasOwn(layout, "queue_dispatch_policy_default") && Reflect.get(layout, "queue_dispatch_policy_default") !== policy) {
            throw new Error("浏览器 UI 新旧默认策略冲突，请明确选择；原记录未修改");
          }
          const nextLayout = { ...layout, queue_dispatch_policy_default: policy };
          Reflect.deleteProperty(nextLayout, "delivery_policy_default");
          const next = { ...original, layout: nextLayout };
          normalizeWebUiSettings(next);
          store.add(original, JSON.stringify([owner[0], "settings-backup", "v1_indexeddb_to_v2_indexeddb"]));
          cursor.update(next);
        }
      }
      cursor.continue();
    } catch (error) {
      fail(error instanceof Error ? error : new Error(String(error)));
      store.transaction.abort();
    }
  };
}
