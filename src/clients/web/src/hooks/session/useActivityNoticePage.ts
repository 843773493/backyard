import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { listActivityNotices, type ActivityNoticePageSelector, type ThreadNoticeOwner } from "../../api/threadNotices";
import type { ConversationView } from "../../types/frontend";
import type { ThreadActivityNoticePage } from "@backyard/protocol/json/workspace/v2/public";
import { errorMessage } from "../../utils/errorMessage";

const PAGE_SIZE = 64;

export function useActivityNoticePage(owner: ThreadNoticeOwner | undefined, turnId?: string, executionId?: string,
  stream?: ConversationView["messageStream"], historyReady = false) {
  const { port, workspaceKey, sessionId, threadId } = owner ?? {};
  const scope = useMemo(() => port !== undefined && workspaceKey && sessionId && threadId && turnId
    ? { owner: { port, workspaceKey, sessionId, threadId }, turn_id: turnId, execution_id: executionId }
    : undefined, [port, workspaceKey, sessionId, threadId, turnId, executionId]);
  // 持久终态已可读时，即使对话仍保留流对象，提醒也交给历史页继续观察。
  const streamId = scope && !historyReady ? stream?.turnStreamId : undefined;
  const liveItems = useMemo(() => streamId ? (stream?.activities ?? []).slice().reverse().flatMap(activity =>
    activity.kind !== "context.compaction" && activity.kind !== "program.call" && (activity.status === "failed" || activity.status === "unknown")
      && !(stream?.streamStatus === "failed" && activity.settled_by_stream_failure)
      ? [{ notice_id: `activity:${streamId}:${activity.activity_id}`, kind: activity.kind, status: activity.status,
        message: activity.summary ?? activity.detail_error }]
      : []) : undefined, [streamId, stream?.activities, stream?.streamStatus]);
  const [livePosition, setLivePosition] = useState<{ streamId: string; page: number; after?: string }>();
  const liveCursor = livePosition?.streamId === streamId ? livePosition : undefined;
  // 阅读旧页时沿发生位置续读，页首新增的失败不会移动当前页。
  const start = liveCursor?.after && liveItems ? liveItems.findIndex(item => item.notice_id === liveCursor.after) + 1 : 0;
  const livePageIndex = start ? liveCursor?.page ?? 0 : 0;
  const lastLive = useRef<{
    scope: typeof scope;
    items: ThreadActivityNoticePage["items"];
    after?: string;
    more: boolean;
  }>();
  const bridging = !liveItems && scope && lastLive.current?.scope === scope ? lastLive.current : undefined;
  useLayoutEffect(() => {
    if (!scope || (lastLive.current && lastLive.current.scope !== scope)) lastLive.current = undefined;
    if (scope && liveItems) lastLive.current = {
      scope, items: liveItems.slice(start, start + PAGE_SIZE), after: liveItems[start - 1]?.notice_id,
      more: start + PAGE_SIZE < liveItems.length,
    };
  }, [scope, liveItems, start]);
  const source = !liveItems && historyReady ? scope : undefined;
  const initialAfter = bridging?.after;
  const [state, setState] = useState<{
    source: NonNullable<typeof source>;
    position: number;
    pages: ReadonlyMap<number, ThreadActivityNoticePage>;
    loading?: boolean;
    failed?: { position: number; selector: ActivityNoticePageSelector; message: string };
  }>();
  const request = useRef<AbortController>();
  const current = state?.source === source ? state : undefined;
  const read = useCallback(async (position = 0, adjacent?: ActivityNoticePageSelector) => {
    if (!source) return;
    const selector = adjacent ?? (initialAfter ? { after: initialAfter } : source);
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setState(previous => previous?.source === source
      ? { ...previous, loading: true, failed: undefined }
      : { source, loading: true, position: 0, pages: new Map() });
    try {
      const page = await listActivityNotices(source.owner, selector, controller.signal);
      if (!controller.signal.aborted) setState(previous => {
        const window = new Map(previous?.source === source
          ? [...previous.pages].filter(([index]) => Math.abs(index - position) <= 1)
          : []);
        window.set(position, page);
        return { source, position, pages: window };
      });
    } catch (error) {
      if (!controller.signal.aborted) setState(previous => previous?.source === source
        ? { ...previous, loading: false, failed: { position, selector, message: errorMessage(error) } } : previous);
    }
  }, [source, initialAfter]);
  useEffect(() => {
    void read();
    return () => request.current?.abort();
  }, [read]);
  const position = current?.position ?? 0;
  const page = current?.pages.get(position);
  const before = page?.previous_before;
  const after = page?.next_after;
  const navigate = (position: number, selector: ActivityNoticePageSelector) => {
    if (current?.pages.has(position)) {
      request.current?.abort();
      setState({ ...current, position, loading: false, failed: undefined });
    } else {
      void read(position, selector);
    }
  };
  const livePage = (page: number, position: number) => streamId && liveItems
    ? () => setLivePosition({ streamId, page, after: liveItems[position - 1]?.notice_id }) : undefined;
  return {
    items: liveItems ? liveItems.slice(start, start + PAGE_SIZE) : page?.items ?? bridging?.items ?? [],
    loading: Boolean((source && (!current || current.loading)) || (!page && bridging && !current?.failed)),
    error: current?.failed?.message,
    retry: () => void read(current?.failed?.position, current?.failed?.selector),
    previous: liveItems ? livePageIndex > 0
      ? livePage(livePageIndex - 1, livePageIndex === 1 ? 0 : start - PAGE_SIZE) : undefined
      : before ? () => navigate(position - 1, { before }) : undefined,
    next: liveItems ? start + PAGE_SIZE < liveItems.length ? livePage(livePageIndex + 1, start + PAGE_SIZE) : undefined
      : after ? () => navigate(position + 1, { after }) : undefined,
    paginated: liveItems ? start > 0 || start + PAGE_SIZE < liveItems.length
      : page ? Boolean(before || after) : Boolean(bridging?.after || bridging?.more),
  };
}
