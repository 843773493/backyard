/** 只读正常调度落盘的会话展示镜像，保留完整的 Gateway 和 Thread 归属。 */
export function threadHistoryCacheKey(target) {
  return JSON.stringify([target.gateway_id, 'thread-history', target.workspace_id, target.session_id, target.thread_id]);
}

export function readThreadViews(page) {
  return page.evaluate(async () => {
    const read = request => new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error);
    });
    const db = await read(indexedDB.open('backyard-browser-views'));
    try {
      const store = db.transaction('views').objectStore('views');
      const [keys, values] = await Promise.all([read(store.getAllKeys()), read(store.getAll())]);
      return Object.fromEntries(keys.map((key, index) => [key, values[index]]));
    } finally { db.close(); }
  });
}
