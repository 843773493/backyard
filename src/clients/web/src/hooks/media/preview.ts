import { onGatewayTokenInvalidated } from "../../api/http";
import { canReusePreview, onConnectionInvalidated } from "../../api/gateway/connectionDirectory";
import { workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import { t } from "../../../../shared/core/i18n/index.js";

// 512px 缩略图实测后限制页面并发和压缩 Blob 占用。解码后的像素不计入 Blob。
const MAX_CONCURRENT = 4;
const MAX_BYTES = 4 * 1024 * 1024;
const MAX_ENTRIES = 96;

type Loader = (signal: AbortSignal) => Promise<Blob>;
type Entry = {
  controller: AbortController;
  readers: Set<AbortSignal>;
  promise: Promise<Blob>;
  start: () => void;
};
const queue = new Set<Entry>();
const pending = new Map<string, Entry>();
const cache = new Map<string, { blob: Blob; release: () => void }>();
let running = 0;
let bytes = 0;

function observeAccess(port: number, workspace: string | null | undefined, revoke: () => void) {
  const target = workspace ? workspaceRequestTargetFromKey(workspace) : undefined;
  const releaseToken = onGatewayTokenInvalidated(port, reason => { if (reason !== "refresh") revoke(); });
  const releaseRoute = target && onConnectionInvalidated(port, target, revoke);
  return () => { releaseToken(); releaseRoute?.(); };
}

/** 每个展示者拥有独立 URL。内联数据直接展示，不交给 URL 回收。 */
export function previewLifetime(port: number, workspace: string | null | undefined, revoked: (error: Error) => void) {
  const controller = new AbortController();
  const urls = new Set<string>();
  const clear = () => {
    controller.abort();
    for (const url of urls) URL.revokeObjectURL(url);
    urls.clear();
  };
  const release = observeAccess(port, workspace, () => {
    if (controller.signal.aborted) return;
    clear();
    revoked(new Error(t("workspace.markdown.image.identityChanged")));
  });
  return {
    signal: controller.signal,
    display(blob: Blob) {
      controller.signal.throwIfAborted();
      const url = URL.createObjectURL(blob);
      urls.add(url);
      return url;
    },
    close() { release(); clear(); },
  };
}

function evict(key: string) {
  const item = cache.get(key);
  if (!item) return;
  cache.delete(key);
  bytes -= item.blob.size;
  item.release();
}

function drain() {
  for (const entry of queue) {
    if (running >= MAX_CONCURRENT) break;
    queue.delete(entry);
    running++;
    entry.start();
  }
}

export function loadThumbnail(port: number, workspace: string | null | undefined, session: string,
  file: string, signal: AbortSignal, load: Loader): Promise<Blob> {
  signal.throwIfAborted();
  const key = JSON.stringify([port, workspace, session, file]);
  const reusable = () => !!workspace && canReusePreview(port, workspaceRequestTargetFromKey(workspace));
  if (!reusable()) evict(key);
  const cached = cache.get(key);
  if (cached) {
    cache.delete(key);
    cache.set(key, cached);
    return Promise.resolve(cached.blob);
  }
  let entry = pending.get(key);
  if (!entry) {
    const controller = new AbortController();
    let resolve!: (value: Blob) => void;
    let reject!: (error: unknown) => void;
    const promise = new Promise<Blob>((ok, fail) => { resolve = ok; reject = fail; });
    const work: Entry = { controller, promise, readers: new Set(), start: async () => {
      try {
        const blob = await load(controller.signal);
        controller.signal.throwIfAborted();
        if (blob.size <= MAX_BYTES && reusable()) {
          let denied = false;
          const release = observeAccess(port, workspace, () => { denied = true; evict(key); });
          if (denied) release();
          else {
            cache.set(key, { blob, release });
            bytes += blob.size;
            while (cache.size > MAX_ENTRIES || bytes > MAX_BYTES) evict(cache.keys().next().value!);
          }
        }
        resolve(blob);
      } catch (error) { reject(error); }
      finally {
        if (pending.get(key) === work) pending.delete(key);
        running--;
        drain();
      }
    } };
    controller.signal.addEventListener("abort", () => {
      if (queue.delete(work)) reject(controller.signal.reason);
    }, { once: true });
    pending.set(key, work);
    queue.add(work);
    entry = work;
  }
  const work = entry;
  work.readers.add(signal);
  const leave = () => {
    work.readers.delete(signal);
    if (!work.readers.size && pending.get(key) === work) {
      pending.delete(key);
      work.controller.abort();
    }
  };
  signal.addEventListener("abort", leave, { once: true });
  drain();
  return work.promise.finally(() => {
    signal.removeEventListener("abort", leave);
    work.readers.delete(signal);
  });
}
