/** 退役发送默认策略，原值和其余布局偏好仍可核对。 */
export function migrateUiSettingsV2ToV3(store: IDBObjectStore, fail: (error: Error) => void): void {
  const request = store.openCursor();
  request.onsuccess = () => {
    const cursor = request.result;
    if (!cursor) return;
    try {
      if (typeof cursor.key === "string" && cursor.key.endsWith(',"settings"]')) {
        const owner: unknown = JSON.parse(cursor.key);
        if (!Array.isArray(owner) || owner.length !== 2 || typeof owner[0] !== "string" || !owner[0]) {
          throw new Error(`浏览器 UI 设置归属非法：${cursor.key}`);
        }
        const original = cursor.value as { layout?: Record<string, unknown> };
        const layout = original?.layout;
        if (layout && Object.hasOwn(layout, "queue_dispatch_policy_default")) {
          const { queue_dispatch_policy_default: policy, ...currentLayout } = layout;
          if (policy != null && policy !== "after_execution" && policy !== "after_execution_interrupt") {
            throw new Error(`浏览器 UI 默认投递策略无法识别，原记录已保留：${JSON.stringify(policy)}`);
          }
          store.add(original, JSON.stringify([owner[0], "settings-backup", "v2_indexeddb_to_v3_indexeddb"]));
          cursor.update({ ...original, layout: currentLayout });
        }
      }
      cursor.continue();
    } catch (error) {
      fail(error instanceof Error ? error : new Error(String(error)));
      store.transaction.abort();
    }
  };
}
