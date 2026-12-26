import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import { getWorkspaceRawFileBlob } from "../../../api";
import { readBrowserCapture } from "../../../api/workspaceResources";
import { isBrowserCaptureReference } from "../../../utils/workspaceFileReferences";
import { previewLifetime } from "../../../hooks/media/preview";
import {
  resolveWorkspaceMarkdownTarget,
  type WorkspaceMarkdownTarget,
} from "../../../utils/markdown/workspaceMarkdown";
import { errorMessage } from "../../../utils/errorMessage";

interface WorkspaceMarkdownImageProps {
  apiPort: number;
  workspaceId: string | null;
  markdownPath: string;
  src: string;
  alt: string;
  title?: string;
}

type WorkspaceImageTarget = Extract<WorkspaceMarkdownTarget, { kind: "workspace" }>;

export function WorkspaceFileMarkdownImage({
  apiPort,
  workspaceId,
  target,
  alt,
  title,
  renderImage,
}: {
  apiPort: number;
  workspaceId: string | null;
  target: WorkspaceImageTarget;
  alt: string;
  title?: string;
  renderImage?: (source: string) => ReactNode;
}) {
  const placeholderRef = useRef<HTMLSpanElement | null>(null);
  const [isWithinPreloadMargin, setWithinPreloadMargin] = useState(false);
  const [resolvedSrc, setResolvedSrc] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (isWithinPreloadMargin) return;
    const placeholder = placeholderRef.current;
    if (!placeholder) return;

    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        setWithinPreloadMargin(true);
      }
    }, { rootMargin: "200px 0px" });
    observer.observe(placeholder);
    return () => observer.disconnect();
  }, [isWithinPreloadMargin]);

  useEffect(() => {
    if (!isWithinPreloadMargin) return;
    setResolvedSrc(null);
    setError(null);
    const preview = previewLifetime(apiPort, workspaceId, cause => {
      setResolvedSrc(null);
      setError(errorMessage(cause));
    });
    if (!preview.signal.aborted) {
      const pending = workspaceId && isBrowserCaptureReference(target.path)
        ? readBrowserCapture(apiPort, workspaceId, target.path, preview.signal)
        : getWorkspaceRawFileBlob(apiPort, target.path, workspaceId, preview.signal);
      void pending.then(blob => {
        setResolvedSrc(preview.display(blob) + target.fragment);
      }).catch((cause: unknown) => {
        if (!preview.signal.aborted) setError(errorMessage(cause));
      });
    }
    return preview.close;
  }, [apiPort, isWithinPreloadMargin, target.fragment, target.path, workspaceId]);

  return <span className="workspace-markdown-image-frame" aria-busy={!error && !resolvedSrc}>
    {error ? <span className="workspace-markdown-image-error failure-summary" role="alert">{failureSummary(error, alt)}</span>
      : resolvedSrc ? renderImage ? renderImage(resolvedSrc) : <img src={resolvedSrc} alt={alt} title={title} loading="lazy" />
      : <span ref={placeholderRef} className="workspace-markdown-image-loading">
        {t("workspace.markdown.image.loadingNearViewport", alt)}
      </span>}
  </span>;
}

export default function WorkspaceMarkdownImage({
  apiPort,
  workspaceId,
  markdownPath,
  src,
  alt,
  title,
}: WorkspaceMarkdownImageProps) {
  let target: WorkspaceMarkdownTarget;
  try {
    target = resolveWorkspaceMarkdownTarget(markdownPath, src);
  } catch (resolveError) {
    return <span className="workspace-markdown-image-error failure-summary" role="alert">{failureSummary(errorMessage(resolveError), alt)}</span>;
  }

  if (target.kind === "external") {
    return <span className="workspace-markdown-image-frame"><img src={target.href} alt={alt} title={title} loading="lazy" /></span>;
  }
  if (target.kind === "anchor") {
    return <span className="workspace-markdown-image-error" role="alert">{t("workspace.markdown.image.anchorOnly", alt, src)}</span>;
  }

  return (
    <WorkspaceFileMarkdownImage
      key={JSON.stringify([apiPort, workspaceId, markdownPath, src])}
      apiPort={apiPort}
      workspaceId={workspaceId}
      target={target}
      alt={alt}
      title={title}
    />
  );
}
