import { t } from "../../../../shared/core/i18n/index.js";
import { useEffect, useState } from "react";
import { locateLLMRequestLog, type LocatedLLMRequestLog } from "../../api/session/sessionMessages";
import type { LLMRequestLogMatchDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import { errorMessage } from "../../utils/errorMessage";

export interface RequestLogNavigation {
  recordOnly?: boolean;
  match: LLMRequestLogMatchDTO;
  location?: LocatedLLMRequestLog;
  error?: string;
}

/** 定位只持有本次原记录；隐藏或切换定位目标时释放正文。 */
export function useRequestLogNavigation(apiPort: number, workspaceId: string, sessionId: string,
  match: LLMRequestLogMatchDTO | undefined, visible = true): RequestLogNavigation | undefined {
  const [state, setState] = useState<RequestLogNavigation>();
  useEffect(() => {
    setState(undefined);
    if (!match || !visible) return;
    const controller = new AbortController();
    const load = async () => {
      if (!match.reference || match.reference.session_id !== sessionId) throw new Error(t("inspection.navigation.requestOwner"));
      const location = await locateLLMRequestLog(apiPort, match.reference, workspaceId, controller.signal);
      if (!controller.signal.aborted) setState({ match, location });
    };
    void load().catch((error: unknown) => {
      if (!controller.signal.aborted) setState({ match, error: errorMessage(error) });
    });
    return () => controller.abort();
  }, [apiPort, workspaceId, sessionId, match, visible]);
  return match ? visible && state?.match === match ? state : { match } : undefined;
}
