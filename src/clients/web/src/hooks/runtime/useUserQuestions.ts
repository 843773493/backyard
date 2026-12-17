import { useCallback, useEffect, useRef, useState } from "react";
import { deleteUserQuestions, listUserQuestions, watchUserQuestions,
  type UserQuestionOwner, type UserQuestionPageDTO, type UserQuestionSummaryDTO } from "../../api/userQuestions";
import { errorMessage } from "../../utils/errorMessage";

/** 留言摘要持续观察，只有展开后才读取正文。 */
export function useUserQuestions(owner: UserQuestionOwner | undefined, expanded: boolean, report: (message: string) => void) {
  const [summary, setSummary] = useState<UserQuestionSummaryDTO>();
  const [page, setPage] = useState<UserQuestionPageDTO>();
  const [loading, setLoading] = useState(false);
  const [reload, setReload] = useState(0);
  const [pending, setPending] = useState<{ id?: string; sequence: number; revision: number; count: number; covered?: boolean }>();
  const [removeFailed, setRemoveFailed] = useState(false);
  const lifetime = useRef<AbortController>();
  const pageRequest = useRef<AbortController>();
  const currentPage = useRef<UserQuestionPageDTO>();
  const currentSummary = useRef<UserQuestionSummaryDTO>();
  const port = owner?.port, workspaceKey = owner?.workspaceKey, sessionId = owner?.sessionId, threadId = owner?.threadId;
  const count = summary?.session_id === sessionId && summary?.thread_id === threadId ? summary?.count ?? 0 : 0;
  const hasQuestions = count > 0;
  const storePage = useCallback((value?: UserQuestionPageDTO) => {
    currentPage.current = value;
    setPage(value);
  }, []);
  const accept = useCallback((value: UserQuestionSummaryDTO) => {
    const previous = currentSummary.current;
    if (previous && value.revision < previous.revision) return;
    currentSummary.current = value;
    setSummary(value);
    setPending(operation => operation && ((operation.id && value.deleted_id === operation.id)
      || (value.cleared_through != null && value.cleared_through >= operation.sequence))
      ? { ...operation, covered: true } : operation);
    const loaded = currentPage.current;
    if (!loaded || value.revision <= loaded.revision) return;
    if (value.count === 0) {
      storePage({ ...loaded, ...value, items: [], next_before: undefined });
    } else if (value.cleared_through != null) {
      // 事务覆盖水位同时结清漏过的旧成员。已加载范围外只有水位之后的新留言才可能存活。
      storePage({ ...loaded, ...value, items: loaded.items.filter(item => item.sequence > value.cleared_through!),
        next_before: undefined });
    } else if (value.deleted_id && value.revision === loaded.revision + 1) {
      storePage({ ...loaded, ...value, items: loaded.items.filter(item => item.question_id !== value.deleted_id) });
    } else {
      setReload(request => request + 1);
    }
  }, [storePage]);
  useEffect(() => {
    currentSummary.current = undefined;
    setSummary(undefined); storePage(); setPending(undefined); setRemoveFailed(false);
    if (port === undefined || !workspaceKey || !sessionId || !threadId) return;
    const target = { port, workspaceKey, sessionId, threadId };
    const controller = new AbortController(); lifetime.current = controller;
    void watchUserQuestions(target, controller.signal, value => {
      if (!controller.signal.aborted) accept(value);
    }).catch(error => { if (!controller.signal.aborted) report(errorMessage(error)); });
    return () => { controller.abort(); pageRequest.current?.abort(); };
  }, [port, workspaceKey, sessionId, threadId, accept, report, storePage]);

  useEffect(() => {
    if (!expanded || !hasQuestions || port === undefined || !workspaceKey || !sessionId || !threadId) {
      setLoading(false);
      return;
    }
    const target = { port, workspaceKey, sessionId, threadId };
    const controller = new AbortController(); pageRequest.current = controller;
    const oldest = currentPage.current?.items.at(-1)?.sequence;
    setLoading(true);
    void (async () => {
      const first = await listUserQuestions(target, controller.signal);
      const items = [...first.items];
      let next = first.next_before;
      // 只有版本缺口才补读已加载窗口，保持用户已打开的页及原阅读边界。
      while (next != null && oldest !== undefined && next > oldest) {
        const older = await listUserQuestions(target, controller.signal, next);
        if (older.revision !== first.revision) {
          if (!controller.signal.aborted) setReload(value => value + 1);
          return;
        }
        items.push(...older.items);
        next = older.next_before;
      }
      if (controller.signal.aborted) return;
      if ((currentSummary.current?.revision ?? 0) > first.revision) {
        setReload(value => value + 1);
        return;
      }
      storePage({ ...first, items, next_before: next });
      accept(first);
    })().catch(error => { if (!controller.signal.aborted) report(errorMessage(error)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [port, workspaceKey, sessionId, threadId, expanded, hasQuestions, reload, accept, report, storePage]);

  const loadMore = async () => {
    const previous = currentPage.current, signal = pageRequest.current?.signal;
    if (!owner || previous?.next_before == null || !signal || signal.aborted || loading) return;
    setLoading(true);
    try {
      const next = await listUserQuestions(owner, signal, previous.next_before);
      if (signal.aborted) return;
      if (next.revision !== previous.revision || currentPage.current !== previous) { accept(next); return; }
      storePage({ ...next, items: [...previous.items, ...next.items] });
    } catch (error) { if (!signal.aborted) report(errorMessage(error)); }
    finally { if (!signal.aborted) setLoading(false); }
  };
  const remove = async (questionId?: string) => {
    const signal = lifetime.current?.signal;
    if (!owner || !signal || signal.aborted || pending) return;
    const items = currentPage.current?.items ?? [];
    setPending({ id: questionId, sequence: (questionId ? items.find(item => item.question_id === questionId) : items[0])?.sequence ?? 0,
      revision: currentSummary.current?.revision ?? 0, count: questionId ? 1 : count });
    setRemoveFailed(false);
    try {
      const result = await deleteUserQuestions(owner, signal, questionId);
      if (!signal.aborted) accept(result);
    } catch (error) {
      if (!signal.aborted) {
        report(errorMessage(error)); setReload(value => value + 1);
        setRemoveFailed(true);
        if (!questionId) throw error;
      }
    } finally { if (!signal.aborted) setPending(undefined); }
  };
  const projection = pending?.covered ? undefined : pending;
  const current = page?.session_id === sessionId && page?.thread_id === threadId ? page : undefined;
  const projectedCount = summary?.revision === projection?.revision ? projection?.count ?? 0 : 0;
  return { count: Math.max(0, count - projectedCount), items: current?.items.filter(item =>
    !projection || (projection.id ? item.question_id !== projection.id : item.sequence > projection.sequence)) ?? [],
    hasMore: Boolean(current?.next_before) && (!projection || Boolean(projection.id)),
    loading, removing: Boolean(pending), removeFailed, loadMore, remove, retry: () => setReload(value => value + 1) };
}
