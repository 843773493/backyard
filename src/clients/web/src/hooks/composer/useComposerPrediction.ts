import { useEffect, useRef, useState, type RefObject } from "react";
import { requestJson, unwrapApiData, workspaceHeader } from "../../api/http";
import { workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import type { APIResponse } from "../../types/backend";

export function useComposerPrediction({ eventId, enabled, owner, port, workspace, session, thread, input, onError }: {
  eventId?: string;
  enabled: boolean;
  owner: string;
  port: number;
  workspace: string | null;
  session: string | null;
  thread?: string;
  input: RefObject<HTMLTextAreaElement>;
  onError: (message: string) => void;
}) {
  const lastEvent = useRef<string>();
  const request = useRef<AbortController>();
  const [result, setResult] = useState<{ eventId: string; owner: string; text: string }>();
  const report = useRef(onError);
  report.current = onError;

  const dismiss = () => {
    request.current?.abort();
    setResult(undefined);
  };

  useEffect(() => {
    if (!eventId || lastEvent.current === eventId) return;
    lastEvent.current = eventId;
    const document = input.current?.ownerDocument;
    const window = document?.defaultView;
    if (!enabled || !workspace || !session || !thread || !window || document.visibilityState !== "visible"
      || !document.hasFocus() || !input.current?.matches(":focus")) return;

    const controller = new AbortController();
    request.current = controller;
    const invalidate = () => {
      controller.abort();
      setResult(current => current?.eventId === eventId ? undefined : current);
    };
    window.addEventListener("blur", invalidate);
    document.addEventListener("visibilitychange", invalidate);
    const expiry = window.setTimeout(invalidate, 30_000);
    void (async () => {
      const target = workspaceRequestTargetFromKey(workspace);
      const path = `/api/v1/workspaces/${encodeURIComponent(target.workspace_id)}/sessions/${encodeURIComponent(session)}/threads/${encodeURIComponent(thread)}/composer-predictions`;
      const data = unwrapApiData(await requestJson<APIResponse<{ status: string; suggestion?: string }>>(port, path, {
        method: "POST", headers: workspaceHeader(target), signal: controller.signal,
        body: JSON.stringify({ event_id: eventId }),
      }));
      if (!controller.signal.aborted && data.status === "ready" && data.suggestion) {
        setResult({ eventId, owner, text: data.suggestion });
      }
    })().catch((error: unknown) => {
      if (!controller.signal.aborted) report.current(`Composer prediction: ${error instanceof Error ? error.name : "Error"}`);
    });
    return () => {
      controller.abort();
      window.clearTimeout(expiry);
      window.removeEventListener("blur", invalidate);
      document.removeEventListener("visibilitychange", invalidate);
    };
  }, [enabled, eventId, input, owner, port, session, thread, workspace]);

  return { suggestion: enabled && result?.eventId === eventId && result?.owner === owner
    ? result?.text : undefined, dismiss };
}
