import React from "react";
import { getSessionAttachmentBlob } from "../../api/session/sessionMessages";
import type { MessageMediaItem } from "../../utils/media/messageMedia";
import { errorMessage } from "../../utils/errorMessage";
import { loadThumbnail, previewLifetime } from "./preview";

type Media = Pick<MessageMediaItem, "id" | "kind" | "attachment">;

export function useMessageMediaSources(
  items: readonly Media[],
  apiPort: number,
  sessionId: string | null,
  workspaceId?: string | null,
  variant: "thumbnail" | "original" = "thumbnail",
): {
  sources: ReadonlyMap<string, string>;
  errors: ReadonlyMap<string, string>;
  reload?: (id: string) => void;
} {
  const [, redraw] = React.useReducer(value => value + 1, 0);
  const view = React.useMemo(() => ({
    sources: new Map<string, string>(), errors: new Map<string, string>(),
    retry: undefined as ((item: Media) => void) | undefined,
  }), [items, apiPort, sessionId, workspaceId, variant]);

  React.useEffect(() => {
    if (!sessionId || !items.length) return;
    const preview = previewLifetime(apiPort, workspaceId, error => {
      view.retry = undefined;
      view.sources.clear();
      for (const item of items) view.errors.set(item.id, errorMessage(error));
      redraw();
    });
    const { signal } = preview;
    if (signal.aborted) return preview.close;
    const read = async ({ id, kind, attachment }: Media) => {
      if (signal.aborted || kind === "file" || (variant === "thumbnail" && kind !== "image") ||
          attachment.availability === "unavailable") return;
      try {
        if ((variant === "thumbnail" || !attachment.file_id) && attachment.data_url?.startsWith("data:image/")) {
          view.sources.set(id, attachment.data_url);
        } else {
          const load = (signal: AbortSignal) =>
            getSessionAttachmentBlob(apiPort, sessionId, attachment.file_id, workspaceId, { variant, signal });
          const blob = variant === "thumbnail"
            ? await loadThumbnail(apiPort, workspaceId, sessionId, attachment.file_id, signal, load)
            : await load(signal);
          view.sources.set(id, preview.display(blob));
        }
      } catch (error) {
        if (signal.aborted) return;
        view.errors.set(id, errorMessage(error));
      }
      redraw();
    };
    view.retry = read;
    items.forEach(read);
    return () => {
      view.retry = undefined;
      preview.close();
      view.sources.clear();
      view.errors.clear();
    };
  }, [view, items, apiPort, sessionId, workspaceId, variant]);

  const retry = view.retry;
  return { sources: view.sources, errors: view.errors, reload: retry && (id => {
    const item = items.find(value => value.id === id);
    if (item && view.retry === retry && view.errors.delete(id)) { retry(item); redraw(); }
  }) };
}
