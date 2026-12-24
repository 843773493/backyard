import { useContext, useEffect, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import ModalDialog from "../overlays/ModalDialog";
import TooltipButton from "../overlays/TooltipButton";
import { useChatItemMenu, type ChatItemMenuAction } from "./itemContextMenu";
import { TranscriptVisibilityContext } from "./TranscriptViewContext";
import type { MessageMediaKind } from "../../utils/media/messageMedia";

export function TranscriptMediaViewer({ kind, name, source, error, onClose, gallery }: {
  kind: Exclude<MessageMediaKind, "file">;
  name: string;
  source?: string;
  error?: string;
  onClose: () => void;
  gallery?: { index: number; count: number; move: (step: number) => void };
}) {
  const visible = useContext(TranscriptVisibilityContext);
  const [scale, setScale] = useState(1);
  const [failed, setFailed] = useState(false);
  useEffect(() => { if (!visible) onClose(); }, [visible, onClose]);
  useEffect(() => setFailed(false), [source]);
  if (!visible) return null;
  const move = (step: number) => {
    gallery?.move(step);
    setScale(1);
  };
  const failedMedia = () => setFailed(true);
  return (
    <ModalDialog className={`message-media-viewer media-${kind}`} aria-label={t("chat.media.preview", name)}
      initialFocus=".message-media-close" dismissOnBackdrop onClose={onClose}
      onKeyDown={event => {
        if (!gallery || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
        event.preventDefault();
        move(event.key === "ArrowRight" ? 1 : -1);
      }}>
      <header className="message-media-viewer-toolbar">
        <div className="message-media-viewer-title">
          <strong>{name}</strong>{gallery ? <span>{gallery.index + 1} / {gallery.count}</span> : null}
        </div>
        <div className="message-media-viewer-actions">
          {kind === "image" ? <>
            <TooltipButton type="button" className="button-with-icon" tooltip={t("chat.media.zoomOut")}
              aria-label={t("chat.media.zoomOut")} onClick={() => setScale(Math.max(0.25, scale - 0.25))}>−</TooltipButton>
            <TooltipButton type="button" className="button-with-icon" tooltip={t("chat.media.resetZoom")}
              aria-label={t("chat.media.resetZoom")} onClick={() => setScale(1)}>{Math.round(scale * 100)}%</TooltipButton>
            <TooltipButton type="button" className="button-with-icon" tooltip={t("chat.media.zoomIn")}
              aria-label={t("chat.media.zoomIn")} onClick={() => setScale(Math.min(4, scale + 0.25))}>＋</TooltipButton>
          </> : null}
          <TooltipButton type="button" className="button-with-icon message-media-close" tooltip={t("chat.media.close")}
            aria-label={t("chat.media.close")} onClick={onClose}><span className="codicon codicon-close" aria-hidden="true" /></TooltipButton>
        </div>
      </header>
      <div className="message-media-viewer-canvas">
        {error || failed ? <div className="bkyd-error-notice" role="alert">{error || t("chat.output.loadFailed")}</div>
          : !source ? <span role="status">{t("chat.activity.loading")}</span>
            : kind === "image" ? <img src={source} alt={name} style={{ transform: `scale(${scale})` }} onError={failedMedia} />
              : kind === "video" ? <video src={source} controls preload="metadata" aria-label={name} onError={failedMedia} />
                : <audio src={source} controls preload="metadata" aria-label={name} onError={failedMedia} />}
        {gallery ? <>
          <TooltipButton type="button" className="button-with-icon message-media-viewer-nav previous" tooltip={t("chat.media.previous")}
            aria-label={t("chat.media.previous")} onClick={() => move(-1)}><span className="codicon codicon-chevron-left" aria-hidden="true" /></TooltipButton>
          <TooltipButton type="button" className="button-with-icon message-media-viewer-nav next" tooltip={t("chat.media.next")}
            aria-label={t("chat.media.next")} onClick={() => move(1)}><span className="codicon codicon-chevron-right" aria-hidden="true" /></TooltipButton>
        </> : null}
      </div>
    </ModalDialog>
  );
}

/** 正文媒体复用悬浮查看器；文件打开动作由实际来源提供。 */
export function TranscriptMedia({ kind = "image", source, name, title, onError, actions }: {
  kind?: Exclude<MessageMediaKind, "file">;
  source: string;
  name: string;
  title?: string;
  onError?: () => void;
  actions?: () => Promise<ChatItemMenuAction[]>;
}) {
  const [open, setOpen] = useState(false);
  const player = useRef<HTMLMediaElement | null>(null);
  const preview = () => { player.current?.pause(); setOpen(true); };
  const label = t("chat.media.preview", name);
  const menu = useChatItemMenu(() => {
    const mediaActions: ChatItemMenuAction[] = [
    { id: "previewMedia", label: t("chat.media.previewMenu"), tooltip: label, run: preview },
    ...(/^https?:\/\//i.test(source) || source.startsWith("//") ? [{
      id: "openOriginal", label: t("chat.media.openOriginal"), tooltip: t("chat.media.openOriginalHint"),
      run: () => { window.open(source, "_blank", "noopener,noreferrer"); },
    }] : []),
    ];
    return actions ? actions().then(items => [...mediaActions, ...items]) : mediaActions;
  });
  return <>
    {kind === "image" ? <span className="transcript-media-image-frame"><img {...menu} src={source} alt={name} title={title} loading="lazy" onError={onError}
      className="transcript-preview-image" role="button" tabIndex={0} aria-label={label}
      onClick={event => { event.preventDefault(); event.stopPropagation(); preview(); }}
      onKeyDown={event => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault(); event.stopPropagation(); preview();
        } else menu.onKeyDown?.(event);
      }} /></span> : kind === "video" ? <video {...menu} ref={element => { player.current = element; }}
      src={source} controls preload="metadata" aria-label={name} onError={onError} />
      : <audio {...menu} ref={element => { player.current = element; }}
        src={source} controls preload="none" aria-label={name} onError={onError} />}
    {open ? <TranscriptMediaViewer kind={kind} name={name} source={source} onClose={() => setOpen(false)} /> : null}
  </>;
}
