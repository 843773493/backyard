import React from "react";
import { getSessionAttachmentBlob } from "../../api";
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
    thumbnailBlobCache.delete(key);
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

export function useMessageMediaSources(
  items: MessageMediaItem[],
  apiPort: number,
  sessionId: string,
  workspaceId?: string | null,
  variant: "thumbnail" | "original" = "thumbnail",
): {
  sources: ReadonlyMap<string, string>;
  errors: ReadonlyMap<string, string>;
  reload: () => void;
} {
  const [sources, setSources] = React.useState<ReadonlyMap<string, string>>(new Map());
  const [errors, setErrors] = React.useState<ReadonlyMap<string, string>>(new Map());
  const [reloadVersion, setReloadVersion] = React.useState(0);

  React.useEffect(() => {
    let active = true;
    const controller = new AbortController();
    const objectUrls: string[] = [];
    setSources(new Map());
    setErrors(new Map());

    items.forEach(async (item) => {
      if (item.kind === "file" || (variant === "thumbnail" && item.kind !== "image") || item.attachment.availability === "unavailable") {
        return;
      }
      if ((variant === "thumbnail" || !item.attachment.file_id) && item.attachment.data_url?.startsWith("data:image/")) {
        const source = item.attachment.data_url;
        setSources((current) => new Map(current).set(item.id, source));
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
        setSources((current) => new Map(current).set(item.id, objectUrl));
      } catch (error) {
        if (active) setErrors((current) => new Map(current).set(item.id, errorMessage(error)));
      }
    });

    return () => {
      active = false;
      controller.abort();
      objectUrls.forEach((url) => URL.revokeObjectURL(url));
    };
  }, [apiPort, items, reloadVersion, sessionId, variant, workspaceId]);

  return {
    sources,
    errors,
    reload: () => setReloadVersion((version) => version + 1),
  };
}
