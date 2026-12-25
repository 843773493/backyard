import { useCallback, useEffect, useRef, useState } from "react";
import { getLLMRequestLogs } from "../../api";
import { HttpRequestError } from "../../api/http";
import { getLLMRequestLog, REQUEST_LOG_PAGE_SIZE } from "../../api/session/sessionMessages";
import type { LLMRequestLogRecord, LLMRequestLogSummaryDTO } from "../../types/backend";
import type { SetAppState } from "../contentViewLoaderTypes";
import { buildRequestLogKeyFlow, type RequestLogKeyFlow } from "../../state/requestLogDisplay";
import { errorMessage } from "../../utils/errorMessage";
import { isRecord } from "../../utils/jsonDisplay";

export function useRequestLogLoader({
  apiPort,
  workspaceId,
  setState,
}: {
  apiPort: number;
  workspaceId: string | null;
  setState: SetAppState;
}) {
  const requestRef = useRef<AbortController | null>(null);

  const invalidateLLMRequestLogs = useCallback(() => {
    requestRef.current?.abort();
    requestRef.current = null;
  }, []);

  useEffect(() => invalidateLLMRequestLogs, [apiPort, workspaceId, invalidateLLMRequestLogs]);

  const refreshLLMRequestLogs = useCallback(
    async (sessionId: string, cursor?: string) => {
      invalidateLLMRequestLogs();
      const controller = new AbortController();
      requestRef.current = controller;
      setState((prev) => ({
        ...prev,
        contentView: "requests",
        llmRequestLogsLoading: true,
        llmRequestLogsNextCursor: cursor ? prev.llmRequestLogsNextCursor : null,
        llmRequestLogsError: null,
        status: "正在读取 LLM 请求响应日志",
      }));

      try {
        const page = await getLLMRequestLogs(apiPort, sessionId, workspaceId, controller.signal, cursor);
        setState((prev) => {
          if (
            controller.signal.aborted ||
            prev.currentSession?.session_id !== sessionId ||
            (prev.currentSessionWorkspaceId ?? prev.activeGatewayWorkspaceId) !== workspaceId ||
            (cursor !== undefined && prev.llmRequestLogsNextCursor !== cursor) ||
            prev.contentView !== "requests"
          ) {
            return prev;
          }
          return {
            ...prev,
            contentView: "requests",
            llmRequestLogs: cursor ? [...prev.llmRequestLogs, ...page.items] : page.items,
            llmRequestLogsNextCursor: page.next_cursor ?? null,
            llmRequestLogsLoadedAt: cursor ? prev.llmRequestLogsLoadedAt : new Date().toISOString(),
            llmRequestLogsLoading: false,
            llmRequestLogsError: null,
            status: `LLM 请求响应日志已加载 (${page.items.length} 条)`,
          };
        });
      } catch (error) {
        const message = errorMessage(error);
        const requery = error instanceof HttpRequestError && isRecord(error.detail) && error.detail.requery === true;
        setState((prev) => {
          if (
            controller.signal.aborted ||
            prev.currentSession?.session_id !== sessionId ||
            (prev.currentSessionWorkspaceId ?? prev.activeGatewayWorkspaceId) !== workspaceId ||
            (cursor !== undefined && prev.llmRequestLogsNextCursor !== cursor) ||
            prev.contentView !== "requests"
          ) {
            return prev;
          }
          return {
            ...prev,
            contentView: "requests",
            llmRequestLogsLoading: false,
            llmRequestLogsError: message,
            llmRequestLogsNextCursor: requery ? null : prev.llmRequestLogsNextCursor,
            status: `LLM 请求响应日志加载失败: ${message}`,
          };
        });
      } finally {
        if (requestRef.current === controller) requestRef.current = null;
      }
    },
    [apiPort, workspaceId, setState, invalidateLLMRequestLogs],
  );

  return {
    invalidateLLMRequestLogs,
    refreshLLMRequestLogs,
  };
}

/** 隐藏时暂停在途读取，只有面板选中的已读正文继续保留。 */
export function useRequestLogDetail(apiPort: number, workspaceId: string | null,
  sessionId: string, fileName: string, expanded: boolean, active: boolean, retainWhileHidden = false) {
  const key = JSON.stringify([apiPort, workspaceId, sessionId, fileName]);
  const [state, setState] = useState<{ key: string; log?: LLMRequestLogRecord; error?: string }>();
  const retain = expanded && (active || retainWhileHidden);
  const current = retain && state?.key === key ? state : undefined;
  useEffect(() => {
    if (!retain) { setState(undefined); return; }
    if (!active || current) return;
    const controller = new AbortController();
    void getLLMRequestLog(apiPort, sessionId, fileName, workspaceId, controller.signal).then(
      (log) => { if (!controller.signal.aborted) setState({ key, log }); },
      (error: unknown) => { if (!controller.signal.aborted) setState({ key, error: errorMessage(error) }); },
    );
    return () => controller.abort();
  }, [apiPort, workspaceId, sessionId, fileName, key, retain, active, current]);
  return {
    log: current?.log,
    error: current?.error,
  };
}

/** 请求链路按用户操作读取最近一页，不将正文长期保存在列表状态中。 */
export function useRequestLogChain(logs: LLMRequestLogSummaryDTO[], apiPort: number,
  workspaceId: string | null, active: boolean) {
  const [selection, setSelection] = useState<{ items: LLMRequestLogSummaryDTO[]; apiPort: number; workspaceId: string | null }>();
  const [result, setResult] = useState<{ selection: typeof selection; flow?: RequestLogKeyFlow; error?: string }>();
  const current = selection?.apiPort === apiPort && selection.workspaceId === workspaceId ? selection : undefined;
  const settled = current && result?.selection === current ? result : undefined;
  useEffect(() => {
    if (!active || !current || settled) return;
    const controller = new AbortController();
    const load = async () => {
      // 即使列表已加载多页，每次操作也只顺序读取最近一页的正文。
      const records: LLMRequestLogRecord[] = [];
      for (const summary of current.items) {
        if (controller.signal.aborted) return;
        records.push(await getLLMRequestLog(apiPort, summary.session_id, summary.file_name, workspaceId, controller.signal));
      }
      if (!controller.signal.aborted) setResult({ selection: current, flow: buildRequestLogKeyFlow(records) });
    };
    void load().catch((error: unknown) => {
      if (!controller.signal.aborted) setResult({ selection: current, error: errorMessage(error) });
    });
    return () => controller.abort();
  }, [current, active, settled, apiPort, workspaceId]);
  return { count: Math.min(logs.length, REQUEST_LOG_PAGE_SIZE), loading: Boolean(current && !settled),
    load: () => setSelection({ items: logs.slice(0, REQUEST_LOG_PAGE_SIZE), apiPort, workspaceId }),
    flow: settled?.flow, error: settled?.error };
}
