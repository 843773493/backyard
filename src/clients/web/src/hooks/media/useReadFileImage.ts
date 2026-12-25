import { useEffect, useState } from "react";
import { inspectThreadItem } from "../../api/session/sessionTurnHistory";
import { errorMessage } from "../../utils/errorMessage";
import { ReadFileImageRetention } from "./readFileImageRetention";

const rasterImageType = /^image\/(?:webp|png|jpeg|gif|bmp|avif)$/i;
type ImageLoad = { source?: string; error?: string; unavailable?: boolean };
const retained = new ReadFileImageRetention();
const empty: ImageLoad = {};

export function useReadFileImage({ apiPort, workspaceId, sessionId, threadId, itemId, enabled }: {
  apiPort: number;
  workspaceId: string;
  sessionId: string;
  threadId: string;
  itemId: string;
  enabled: boolean;
}): ImageLoad {
  const key = JSON.stringify([apiPort, workspaceId, sessionId, threadId, itemId]);
  const [result, setResult] = useState<{ key: string; image: ImageLoad }>();

  useEffect(() => {
    let source = retained.read(key);
    if (source) {
      const cached = source;
      setResult({ key, image: { source: cached } });
      return () => retained.retain(key, cached);
    }
    if (!enabled) return;
    const controller = new AbortController();
    void inspectThreadItem(apiPort, workspaceId, sessionId, threadId, { operation: "content", item_id: itemId }, controller.signal)
      .then(response => {
        if (controller.signal.aborted) return;
        const part = response.contents.find(({ encoding, content, mime_type }) =>
          encoding === "base64" && content && mime_type && rasterImageType.test(mime_type));
        source = part ? `data:${part.mime_type};base64,${part.content}` : undefined;
        setResult({ key, image: source ? { source } : { unavailable: true } });
      }).catch(cause => {
        if (!controller.signal.aborted) setResult({ key, image: { error: errorMessage(cause) } });
      });
    return () => {
      controller.abort();
      if (source) retained.retain(key, source);
    };
  }, [apiPort, workspaceId, sessionId, threadId, itemId, key, enabled]);

  return result?.key === key ? result.image : empty;
}
