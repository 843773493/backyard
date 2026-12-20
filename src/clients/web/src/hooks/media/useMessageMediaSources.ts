import React from "react";
import { getSessionAttachmentBlob } from "../../api/session/sessionMessages";
import type { MessageMediaItem } from "../../utils/media/messageMedia";
import { errorMessage } from "../../utils/errorMessage";

const THUMBNAIL_CACHE_MAX_ENTRIES = 96;
const thumbnailBlobCache = new Map<string, Promise<Blob>>();

function cachedThumbnailBlob(key: string, loader: () => Promise<Blob>): Promise<Blob> {
  const cached = thumbnailBlobCache.get(key);
  if (cached) {
    thumbnailBlobCache.delete(key);
    thumbnailBlobCache.set(key, cached);
    return cached;
  }
  const pending = loader().catch((error: unknown) => {
    if (thumbnailBlobCache.get(key) === pending) thumbnailBlobCache.delete(key);
    throw error;
  });
  thumbnailBlobCache.set(key, pending);
  while (thumbnailBlobCache.size > THUMBNAIL_CACHE_MAX_ENTRIES) {
    const oldestKey = thumbnailBlobCache.keys().next().value;
    if (typeof oldestKey !== "string") break;
    thumbnailBlobCache.delete(oldestKey);
  }
  return pending;
}

const emptyMedia: ReadonlyMap<string, string> = new Map();

export function useMessageMediaSources(
  items: readonly Pick<MessageMediaItem, "id" | "kind" | "attachment">[],
  apiPort: number,
  sessionId: string | null,
  workspaceId?: string | null,
  variant: "thumbnail" | "original" = "thumbnail",
): {
  sources: ReadonlyMap<string, string>;
  errors: ReadonlyMap<string, string>;
  reload: () => void;
} {
  const [reloadVersion, setReloadVersion] = React.useState(0);
  const request = React.useMemo(() => ({ items, apiPort, sessionId, workspaceId, variant }),
    [items, apiPort, sessionId, workspaceId, variant, reloadVersion]);
  const [loaded, setLoaded] = React.useState<{ request: typeof request;
    sources: ReadonlyMap<string, string>; errors: ReadonlyMap<string, string> }>();

  React.useEffect(() => {
    const { items, apiPort, sessionId, workspaceId, variant } = request;
    if (!sessionId || items.length === 0) return;
    let active = true;
    const controller = new AbortController();
    const objectUrls: string[] = [];
    function publish(kind: "sources" | "errors", id: string, value: string) {
      if (!active) return;
      setLoaded(current => {
        const seen = current?.request === request ? current : { request, sources: emptyMedia, errors: emptyMedia };
        return { ...seen, [kind]: new Map(seen[kind]).set(id, value) };
      });
    }

    items.forEach(async (item) => {
      if (item.kind === "file" || (variant === "thumbnail" && item.kind !== "image") || item.attachment.availability === "unavailable") {
        return;
      }
      if ((variant === "thumbnail" || !item.attachment.file_id) && item.attachment.data_url?.startsWith("data:image/")) {
        publish("sources", item.id, item.attachment.data_url);
        return;
      }
      try {
        const loadBlob = () => getSessionAttachmentBlob(
            apiPort,
            sessionId,
            item.attachment.file_id,
            workspaceId,
            {
              variant,
              signal: variant === "original" ? controller.signal : undefined,
            },
          );
        const blob = variant === "thumbnail"
          ? await cachedThumbnailBlob(
              [apiPort, workspaceId ?? "local", sessionId, item.attachment.file_id].join("::"),
              loadBlob,
            )
          : await loadBlob();
        if (!active) return;
        const objectUrl = URL.createObjectURL(blob);
        objectUrls.push(objectUrl);
        publish("sources", item.id, objectUrl);
      } catch (error) {
        publish("errors", item.id, errorMessage(error));
      }
    });

    return () => {
      active = false;
      controller.abort();
      objectUrls.forEach((url) => URL.revokeObjectURL(url));
    };
  }, [request]);

  // 一张卡片可能保留相同的界面身份，资源或所属 Thread 切换时旧结果立即失效。
  return {
    sources: loaded?.request === request ? loaded.sources : emptyMedia,
    errors: loaded?.request === request ? loaded.errors : emptyMedia,
    reload: () => setReloadVersion((version) => version + 1),
  };
}
