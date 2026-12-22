import { useCallback, useEffect, useRef, useState } from 'react';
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
export function useArchivePage<T>(enabled: boolean, revision: string | number | undefined,
  fetchPage: (cursor: string | undefined, signal: AbortSignal) => Promise<{ items: T[]; cursor?: string }>) {
  const [page, setPage] = useState<{ items: T[]; cursor?: string }>({ items: [] });
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState<string>();
  const active = useRef<AbortController>();
  const loadedPages = useRef(0);
  const read = useCallback(async (cursor?: string, restart = false) => {
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    setLoading(true);
    setError(undefined);
    try {
      const count = restart ? loadedPages.current + 1 : 1;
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
        loadedPages.current = append ? loadedPages.current + reads : reads;
        setPage(previous => ({ cursor: nextCursor, items: append ? [...previous.items, ...items] : items }));
      }
    } catch (cause) {
      if (!request.signal.aborted) setError(errorMessage(cause));
    } finally {
      if (!request.signal.aborted) setLoading(false);
    }
  }, [fetchPage]);
  useEffect(() => {
    setPage({ items: [] });
    setError(undefined);
    if (enabled) void read();
    else setLoading(false);
    return () => active.current?.abort();
  }, [enabled, revision, read]);
  return { ...page, loading, error, read };
}
