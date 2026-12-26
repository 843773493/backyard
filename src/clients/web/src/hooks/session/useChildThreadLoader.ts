import { sharedObservation } from "../../api/stream/sharedObservation";
import { HttpRequestError } from "../../api/http";
import { listChildThreads } from "../../api/session/sessions";
import type { ChildThreadList, ChildThreadSummary } from "../../types/backend";
import { useSessionDirectory, type SessionSource } from "./useSessionDirectory";

// 团队成员与普通目录收到同一变更时，只读一次相同的行。最后一个请求方离开才撤销 HTTP。
const readRows = sharedObservation<(page: ChildThreadList) => void, { page?: ChildThreadList }>(
  () => ({}), (state, deliver) => { if (state.page) deliver(state.page); });

// UTC 时间戳可能省略整秒的小数部分。补齐六位，不能经 Date 截掉微秒。
function sortTime(value: string) {
  return value.replace(/(?:\.(\d+))?(?:Z|\+00:00)$/, (_, fraction = "") => fraction.padEnd(6, "0"));
}

function byLatest(a: ChildThreadSummary, b: ChildThreadSummary) {
  const left = sortTime(a.sort_at), right = sortTime(b.sort_at);
  if (left !== right) return left > right ? -1 : 1;
  return a.thread_id > b.thread_id ? -1 : a.thread_id === b.thread_id ? 0 : 1;
}

function mergeRows(previous: ChildThreadList, patch: ChildThreadList): ChildThreadList {
  const rows = new Map(previous.items.map(row => [row.thread_id, row]));
  for (const id of patch.removed_thread_ids) rows.delete(id);
  for (const row of patch.items) rows.set(row.thread_id, row);
  return { ...patch, main_activity: patch.main_activity ?? previous.main_activity,
    items: [...rows.values()].sort(byLatest), total: rows.size, removed_thread_ids: [] };
}

async function readDirectory({ port, sessionId, workspaceId }: SessionSource, signal: AbortSignal,
  preview: (firstPage: ChildThreadList) => void): Promise<ChildThreadList> {
  for (let attempt = 0; ; attempt++) {
    const first = await listChildThreads(port, sessionId, workspaceId, undefined, signal);
    let page = first;
    if (first.next_cursor) preview(first);
    const items = [...first.items];
    try {
      while (page.next_cursor) {
        signal.throwIfAborted();
        page = await listChildThreads(port, sessionId, workspaceId, undefined, signal, undefined, page.next_cursor);
        if (page.generation !== first.generation || page.revision < first.revision || page.total !== first.total
            || !page.items.length || items.length + page.items.length > first.total) {
          throw new Error("Thread 目录分页水位或行数不一致");
        }
        items.push(...page.items);
      }
    } catch (error) {
      // 跨页移动使边界失效，重新核实一次。连续冲突仍交由面板展示。
      if (!attempt && error instanceof HttpRequestError && error.status === 409
          && typeof error.detail === "string" && error.detail.startsWith("stale_thread_directory_cursor")) continue;
      throw error;
    }
    if (items.length !== first.total || new Set(items.map(row => row.thread_id)).size !== first.total) {
      throw new Error("Thread 目录分页缺失或重复");
    }
    // 后续页可能已看到更新，首屏的活动仍需从最早水位按通知补读。
    return { ...first, items, next_cursor: null };
  }
}

export function useChildThreadLoader(source: SessionSource, enabled: boolean, reportThreadId?: string,
  members?: readonly string[]) {
  const scope = members ? [...new Set(members)].sort() : reportThreadId;
  const { data, ...state } = useSessionDirectory<ChildThreadList>(source, enabled, "child_threads", scope,
    async (previous, ids, signal, position, preview) => {
      const { port, sessionId, workspaceId } = source;
      if (previous && ids) {
        if (reportThreadId && !ids.includes(reportThreadId)) return previous;
        if (members) ids = ids.filter(id => members.includes(id));
        if (!ids.length) return previous;
      }
      if (reportThreadId) return listChildThreads(port, sessionId, workspaceId, reportThreadId, signal);
      const targets = ids ?? members;
      if (!targets) return readDirectory(source, signal, preview);
      let result = ids ? previous : undefined;
      for (let index = 0; index < targets.length; index += 128) {
        const batch = targets.slice(index, index + 128).sort();
        const key = JSON.stringify([port, workspaceId, sessionId, position.generation, position.revision, batch]);
        let patch!: ChildThreadList;
        await readRows(key, page => { patch = page; }, signal, async (shared, state, notify) => {
          const page = await listChildThreads(port, sessionId, workspaceId, undefined, shared, batch);
          state.page = page;
          notify(deliver => deliver(page));
        });
        signal.throwIfAborted();
        if (result && patch.generation !== result.generation) throw new Error("Thread 目录读取期间后端已换代");
        result = result ? { ...mergeRows(result, patch), revision: ids ? patch.revision : Math.min(result.revision, patch.revision) } : patch;
      }
      if (!result) throw new Error("成员活动查询缺少 Thread");
      return result;
    }, page => page.items.length + (page.main_activity ? 1 : 0));
  return { ...state, threads: data?.items ?? [], mainActivity: data?.main_activity, loaded: Boolean(data && !data.next_cursor) };
}
