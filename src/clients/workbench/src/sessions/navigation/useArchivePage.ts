import { useCallback, useEffect, useRef, useState } from 'react';
import { HttpRequestError } from '../../../../web/src/api/http.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';

export function useArchiveFilter() {
  const [filter, setFilter] = useState('');
  const [query, setQuery] = useState('');
  useEffect(() => {
    const timer = setTimeout(() => setQuery(filter.trim()), 150);
    return () => clearTimeout(timer);
  }, [filter]);
  return { filter, setFilter, query };
}

/** 归档范围变化后取消旧页，保留原续页错误供用户重试。 */
export function useArchivePage<T>(enabled: boolean, scope: string, revision: string | number | undefined,
  fetchPage: (cursor: string | undefined, signal: AbortSignal) => Promise<{ items: T[]; cursor?: string }>) {
  const [page, setPage] = useState<{ scope: string; items: T[]; cursor?: string }>();
  const [loading, setLoading] = useState(enabled);
  const [failure, setFailure] = useState<{ scope: string; message: string }>();
  const active = useRef<AbortController>();
  const loaded = useRef<{ scope: string; count: number }>();
  const read = useCallback(async (cursor?: string, restart = false) => {
    if (!enabled) return;
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    setLoading(true);
    setFailure(undefined);
    try {
      const loadedPages = loaded.current?.scope === scope ? loaded.current.count : 0;
      const count = restart ? loadedPages + 1 : cursor ? 1 : Math.max(1, loadedPages);
      const items: T[] = [];
      let nextCursor = restart ? undefined : cursor;
      let reads = 0;
      do {
        const next = await fetchPage(nextCursor, request.signal);
        items.push(...next.items);
        nextCursor = next.cursor;
        reads++;
      } while (!request.signal.aborted && nextCursor && reads < count);
      if (!request.signal.aborted) {
        const append = cursor !== undefined && !restart;
        loaded.current = { scope, count: append ? loadedPages + reads : reads };
        setPage(previous => ({ scope, cursor: nextCursor,
          items: append && previous?.scope === scope ? [...previous.items, ...items] : items }));
      }
    } catch (cause) {
      if (!request.signal.aborted) {
        if (cause instanceof HttpRequestError && [401, 403, 404, 410].includes(cause.status)) {
          loaded.current = undefined;
          setPage(undefined);
        }
        setFailure({ scope, message: errorMessage(cause) });
      }
    } finally {
      if (!request.signal.aborted) setLoading(false);
    }
  }, [enabled, scope, fetchPage]);
  useEffect(() => {
    if (!enabled) return;
    void read();
    return () => active.current?.abort();
  }, [enabled, revision, read]);
  const current = page?.scope === scope ? page : undefined;
  const error = failure?.scope === scope ? failure.message : undefined;
  return { items: current?.items ?? [], cursor: current?.cursor,
    loading: enabled && (loading || !current && !error), error, read };
}
