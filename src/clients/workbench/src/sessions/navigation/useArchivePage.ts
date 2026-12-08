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

/** 归档范围变化后取消旧页，过期续点回到权威首页。 */
export function useArchivePage<T>(enabled: boolean, revision: string | number | undefined,
  fetchPage: (cursor: string | undefined, signal: AbortSignal) => Promise<{ items: T[]; cursor?: string }>) {
  const [page, setPage] = useState<{ items: T[]; cursor?: string }>({ items: [] });
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState<string>();
  const active = useRef<AbortController>();
  const read = useCallback(async (cursor?: string) => {
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    setLoading(true);
    setError(undefined);
    try {
      let next;
      try {
        next = await fetchPage(cursor, request.signal);
      } catch (cause) {
        if (!(cursor && cause instanceof HttpRequestError && (cause.status === 409 || cause.status === 410))) throw cause;
        cursor = undefined;
        next = await fetchPage(undefined, request.signal);
      }
      if (!request.signal.aborted) setPage(previous => cursor ? { ...next, items: [...previous.items, ...next.items] } : next);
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
