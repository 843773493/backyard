import { useEffect, useState } from "react";
import { inspectThreadItem } from "../../api/session/sessionTurnHistory";
import { errorMessage } from "../../utils/errorMessage";

const rasterImageType = /^image\/(?:webp|png|jpeg|gif|bmp|avif)$/i;
type ImageLoad = { source?: string; error?: string; unavailable?: boolean };

export function useReadFileImage({ apiPort, workspaceId, sessionId, threadId, itemId, enabled }: {
  apiPort: number;
  workspaceId: string;
  sessionId: string;
  threadId: string;
  itemId: string;
  enabled: boolean;
}): ImageLoad {
  const [result, setResult] = useState<ImageLoad>({});

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    void inspectThreadItem(apiPort, workspaceId, sessionId, threadId, { operation: "content", item_id: itemId }, controller.signal)
      .then(response => {
        if (controller.signal.aborted) return;
        const part = response.contents.find(({ encoding, content, mime_type }) =>
          encoding === "base64" && content && mime_type && rasterImageType.test(mime_type));
        setResult(part ? { source: `data:${part.mime_type};base64,${part.content}` } : { unavailable: true });
      }).catch(cause => {
        if (!controller.signal.aborted) setResult({ error: errorMessage(cause) });
      });
    return () => controller.abort();
  }, [apiPort, workspaceId, sessionId, threadId, itemId, enabled]);

  return result;
}
