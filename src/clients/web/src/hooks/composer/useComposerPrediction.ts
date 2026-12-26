import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { requestJson, unwrapApiData, workspaceHeader } from "../../api/http";
import { workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import type { APIResponse } from "../../types/backend";

const draftByteLimit = 4096;
const candidateLimit = 16;
const editDelayMs = 220;
const requestLimitMs = 30_000;
const encoder = new TextEncoder();

interface Opportunity {
  eventId: string;
  owner: string;
  candidates: Map<string, string>;
  pending?: { draft: string; controller: AbortController };
  requestedRevision?: string;
  hiddenRevision?: string;
}

function candidateFor(candidates: Map<string, string>, draft: string): string | undefined {
  const exact = candidates.get(draft);
  if (exact !== undefined) return exact;
  let match: string | undefined;
  let anchorLength = -1;
  for (const [anchor, suffix] of candidates) {
    if (!suffix || anchor.length < anchorLength || !draft.startsWith(anchor)) continue;
    const full = anchor + suffix;
    if (!full.startsWith(draft)) continue;
    match = full.slice(draft.length);
    anchorLength = anchor.length;
  }
  return match;
}

export function useComposerPrediction({ eventId, eligible, editing, owner, port, workspace, session, thread,
  input, draft, revision, onError }: {
  eventId?: string;
  eligible: boolean;
  editing: boolean;
  owner: string;
  port: number;
  workspace: string | null;
  session: string | null;
  thread?: string;
  input: RefObject<HTMLTextAreaElement>;
  draft: string;
  revision: string;
  onError: (message: string) => void;
}) {
  const recent = useRef<string>();
  const current = useRef<Opportunity>();
  const [change, setChange] = useState(0);
  const refresh = () => setChange(value => value + 1);
  const report = useRef(onError);
  report.current = onError;

  useLayoutEffect(() => {
    const document = input.current?.ownerDocument;
    const window = document?.defaultView;
    if (!document || !window) return;
    const update = () => setChange(value => value + 1);
    window.addEventListener("focus", update);
    window.addEventListener("blur", update);
    document.addEventListener("visibilitychange", update);
    return () => {
      window.removeEventListener("focus", update);
      window.removeEventListener("blur", update);
      document.removeEventListener("visibilitychange", update);
    };
  }, [input]);

  useLayoutEffect(() => {
    if (!eventId || recent.current === eventId) return;
    recent.current = eventId;
    const document = input.current?.ownerDocument;
    if (!eligible || document?.visibilityState !== "visible" || !document.hasFocus()) return;
    const opportunity: Opportunity = { eventId, owner, candidates: new Map() };
    current.current = opportunity;
    setChange(value => value + 1);
    return () => {
      opportunity.pending?.controller.abort();
      opportunity.candidates.clear();
      if (current.current === opportunity) current.current = undefined;
    };
  }, [eventId, eligible, input, owner]);

  const opportunity = current.current;
  useLayoutEffect(() => {
    if (!opportunity || opportunity.hiddenRevision === undefined || opportunity.hiddenRevision === revision) return;
    // 空草稿可以在存储中被删除，同一个空版本号会在后续编辑后再次出现。
    opportunity.hiddenRevision = undefined;
    setChange(value => value + 1);
  }, [opportunity, revision]);

  const document = input.current?.ownerDocument;
  const applicable = eligible && editing && opportunity?.eventId === eventId && opportunity?.owner === owner
    && document?.visibilityState === "visible" && document.hasFocus()
    && draft.length <= draftByteLimit && encoder.encode(draft).length <= draftByteLimit;
  const candidate = applicable && opportunity ? candidateFor(opportunity.candidates, draft) : undefined;
  const suggestion = opportunity?.hiddenRevision !== revision ? candidate : undefined;

  useEffect(() => {
    const window = document?.defaultView;
    if (!applicable || candidate !== undefined || !window || !opportunity
      || opportunity.hiddenRevision === revision || opportunity.requestedRevision === revision
      || !workspace || !session || !thread) return;
    const pending = opportunity.pending;
    if (pending && draft.startsWith(pending.draft)) {
      if (draft === pending.draft) opportunity.requestedRevision = revision;
      return;
    }

    // 保留仍可能匹配的请求。草稿稳定后才取消不匹配的申请。
    const timer = window.setTimeout(() => {
      if (current.current !== opportunity) return;
      if (opportunity.pending) {
        opportunity.pending.controller.abort();
        return;
      }
      const controller = new AbortController();
      opportunity.pending = { draft, controller };
      opportunity.requestedRevision = revision;
      const deadline = window.setTimeout(() => controller.abort(), requestLimitMs);
      void (async () => {
        const target = workspaceRequestTargetFromKey(workspace);
        const path = `/api/v1/workspaces/${encodeURIComponent(target.workspace_id)}/sessions/${encodeURIComponent(session)}/threads/${encodeURIComponent(thread)}/composer-predictions`;
        const data = unwrapApiData(await requestJson<APIResponse<{ status: string; suggestion?: string }>>(port, path, {
          method: "POST", headers: workspaceHeader(target), signal: controller.signal, timeoutMs: 0,
          body: JSON.stringify({ event_id: opportunity.eventId, request_key: crypto.randomUUID().replaceAll("-", ""), draft }),
        }));
        if (controller.signal.aborted || current.current !== opportunity) return;
        if (data.status === "stale") {
          opportunity.candidates.clear();
          current.current = undefined;
        } else if (data.status === "empty" || (data.status === "ready" && data.suggestion)) {
          opportunity.candidates.delete(draft);
          opportunity.candidates.set(draft, data.suggestion ?? "");
          if (opportunity.candidates.size > candidateLimit) {
            const first = opportunity.candidates.keys().next();
            if (!first.done) opportunity.candidates.delete(first.value);
          }
        }
      })().catch((error: unknown) => {
        if (!controller.signal.aborted) report.current(`Composer prediction: ${error instanceof Error ? error.name : "Error"}`);
      }).finally(() => {
        window.clearTimeout(deadline);
        opportunity.pending = undefined;
        if (current.current === opportunity || current.current === undefined) setChange(value => value + 1);
      });
    }, opportunity.requestedRevision === undefined ? 0 : editDelayMs);
    return () => window.clearTimeout(timer);
  }, [applicable, candidate, change, document, draft, opportunity, port, revision, session, thread, workspace]);

  return {
    suggestion,
    dismiss: (until = revision) => {
      if (!opportunity) return;
      opportunity.hiddenRevision = until;
      refresh();
    },
    close: () => {
      if (!opportunity) return;
      opportunity.pending?.controller.abort();
      opportunity.candidates.clear();
      if (current.current === opportunity) current.current = undefined;
      refresh();
    },
  };
}
