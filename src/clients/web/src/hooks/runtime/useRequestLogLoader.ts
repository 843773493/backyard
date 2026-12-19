import { useCallback, useEffect, useRef, useState } from "react";
import { getLLMRequestLogs } from "../../api";
import { getLLMRequestLog, REQUEST_LOG_PAGE_SIZE } from "../../api/session/sessionMessages";
import type { LLMRequestLogRecord, LLMRequestLogSummaryDTO } from "../../types/backend";
import type { SetAppState } from "../contentViewLoaderTypes";
import { buildRequestLogKeyFlow, type RequestLogKeyFlow } from "../../state/requestLogDisplay";
import { errorMessage } from "../../utils/errorMessage";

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
        setState((prev) => {
          if (
            controller.signal.aborted ||
            prev.currentSession?.session_id !== sessionId ||
            (prev.currentSessionWorkspaceId ?? prev.activeGatewayWorkspaceId) !== workspaceId ||
            prev.contentView !== "requests"
          ) {
            return prev;
          }
          return {
            ...prev,
            contentView: "requests",
            llmRequestLogsLoading: false,
            llmRequestLogsError: message,
            llmRequestLogsNextCursor: null,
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

/** 单条正文只在展开期间持有；隐藏面板、折叠或切换 owner 时取消读取。 */
export function useRequestLogDetail(apiPort: number, workspaceId: string | null,
  sessionId: string, fileName: string, active: boolean) {
  const [state, setState] = useState<{ log?: LLMRequestLogRecord; error?: string }>({});
  useEffect(() => {
    setState({});
    if (!active) return;
    const controller = new AbortController();
    void getLLMRequestLog(apiPort, sessionId, fileName, workspaceId, controller.signal).then(
      (log) => { if (!controller.signal.aborted) setState({ log }); },
      (error: unknown) => { if (!controller.signal.aborted) setState({ error: errorMessage(error) }); },
    );
    return () => controller.abort();
  }, [apiPort, workspaceId, sessionId, fileName, active]);
  return state;
}

/** 请求链路按用户操作读取最近一页，不将正文长期保存在列表状态中。 */
export function useRequestLogChain(logs: LLMRequestLogSummaryDTO[], apiPort: number,
  workspaceId: string | null, active: boolean) {
  const [selection, setSelection] = useState<LLMRequestLogSummaryDTO[]>();
  const [flow, setFlow] = useState<RequestLogKeyFlow>();
  const [error, setError] = useState<string>();
  useEffect(() => {
    setFlow(undefined);
    setError(undefined);
    if (!active) { setSelection(undefined); return; }
    if (!selection) return;
    const controller = new AbortController();
    const load = async () => {
      // 即使列表已加载多页，每次操作也只顺序读取最近一页的正文。
      const records: LLMRequestLogRecord[] = [];
      for (const summary of selection) {
        if (controller.signal.aborted) return;
        records.push(await getLLMRequestLog(apiPort, summary.session_id, summary.file_name, workspaceId, controller.signal));
      }
      if (!controller.signal.aborted) setFlow(buildRequestLogKeyFlow(records));
    };
    void load().catch((error: unknown) => {
      if (!controller.signal.aborted) setError(errorMessage(error));
    });
    return () => controller.abort();
  }, [selection, active, apiPort, workspaceId]);
  return { count: Math.min(logs.length, REQUEST_LOG_PAGE_SIZE), loading: !!selection && !flow && !error,
    load: () => setSelection(logs.slice(0, REQUEST_LOG_PAGE_SIZE)), flow, error };
}
