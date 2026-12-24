import CopyButton from '../feedback/CopyButton.js';
import { t, formatNumber } from "../../../../shared/core/i18n/index.js";
import React, {
  createContext,
  startTransition,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import ReactMarkdown, { defaultUrlTransform, type Components } from "react-markdown";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";
import rehypeSlug from "rehype-slug";
import remarkGfm from "remark-gfm";
import TooltipButton from "../overlays/TooltipButton";
import { copyTextToClipboard } from "../../utils/clipboard";
import { errorMessage } from "../../utils/errorMessage";
import {
  isLikelyWorkspaceFileReference,
  isImplicitWorkspaceFileReferenceHref,
  parseWorkspaceFileReference,
  remarkWorkspaceFileReferences,
  unwrapWorkspaceFileReferenceHref,
} from "../../utils/workspaceFileReferences";
import WorkspaceFileReferenceLink, { workspaceReferenceActions } from "./WorkspaceFileReferenceLink";
import { truncateDisplayText } from "../../utils/displayText";
import { TranscriptCodeMenuContext, TranscriptEditorContext, useChatItemMenu, type ChatItemMenuHandlers } from "./itemContextMenu";
import { TranscriptMedia } from "./TranscriptMedia";
import { useWorkspaceFileReferenceContext } from "../workspace/WorkspaceFileReferenceContext";
import { WorkspaceFileMarkdownImage } from "../workspace/preview/WorkspaceMarkdownImage";

function isExternalHref(href: string): boolean {
  return /^(https?:|mailto:|tel:)/i.test(href);
}

const REMARK_PLUGINS = [remarkGfm, remarkWorkspaceFileReferences];
const workspaceImageProtocol = /^(?:backyard|file):\/\//i;
const REHYPE_PLUGINS = [[rehypeSanitize, {
  ...defaultSchema,
  protocols: { ...defaultSchema.protocols, src: [...(defaultSchema.protocols?.src ?? []), "backyard", "file"] },
}], rehypeSlug] satisfies NonNullable<React.ComponentProps<typeof ReactMarkdown>["rehypePlugins"]>;

const MarkdownAnchorContext = createContext<((href: string, root: Element) => void) | null>(null);
const MarkdownHeading: NonNullable<Components["h1"]> = ({ node, id, children }) => {
  const Heading = (node?.tagName ?? "h1") as "h1" | "h2" | "h3" | "h4" | "h5" | "h6";
  return <Heading data-markdown-heading={id} tabIndex={-1}>{children}</Heading>;
};

function TranscriptMarkdownAnchor({ href, children }: { href: string; children: React.ReactNode }) {
  const reveal = useContext(MarkdownAnchorContext);
  return <a href={href} onClick={event => {
    event.preventDefault();
    const root = event.currentTarget.closest(".chat-markdown");
    if (root) reveal?.(href, root);
  }}>{children}</a>;
}

function TranscriptExternalLink({ href, children }: { href: string; children: React.ReactNode }) {
  const openBrowser = useWorkspaceFileReferenceContext()?.openBrowser;
  const menu = useChatItemMenu(() => [{
    id: "openLink", label: t("chat.itemMenu.openLink"), tooltip: href,
    run: () => { window.open(href, "_blank", "noopener,noreferrer"); },
  }, ...(openBrowser && /^https?:\/\//i.test(href) ? [{
    id: "openWorkbenchBrowser", label: t("chat.itemMenu.openWorkbenchBrowser"), tooltip: href,
    run: () => openBrowser(href),
  }] : []), {
    id: "copyLink", label: t("chat.itemMenu.copyLink"), tooltip: t("chat.itemMenu.copyLinkHint"),
    run: () => copyTextToClipboard(href),
  }]);
  return <a {...menu} href={href} target="_blank" rel="noopener noreferrer">{children}</a>;
}

function TranscriptMarkdownImage({ src, alt, title }: { src: string; alt?: string; title?: string }) {
  const context = useWorkspaceFileReferenceContext();
  const name = alt || t("chat.output.image");
  if (/^https?:\/\//i.test(src) || src.startsWith("//")) return <TranscriptMedia source={src} name={name} title={title} />;
  const hash = src.indexOf("#");
  try {
    const path = hash < 0 ? src : src.slice(0, hash);
    const reference = parseWorkspaceFileReference(workspaceImageProtocol.test(path) ? path : decodeURIComponent(path));
    if (context?.workspaceId && reference) return <WorkspaceFileMarkdownImage
      key={JSON.stringify([context.workspaceId, src])} apiPort={context.apiPort} workspaceId={context.workspaceId}
      target={{ kind: "workspace", path: reference.path, fragment: hash < 0 ? "" : src.slice(hash) }}
      alt={name} title={title}
      renderImage={source => <TranscriptMedia source={source} name={name} title={title}
        actions={() => workspaceReferenceActions(context, reference.path, true)} />} />;
  } catch (error) {
    return <span role="alert">{errorMessage(error)}</span>;
  }
  return <span>{name}</span>;
}

const INLINE_MARKDOWN_COMPONENTS: Components = {
  h1: MarkdownHeading, h2: MarkdownHeading, h3: MarkdownHeading,
  h4: MarkdownHeading, h5: MarkdownHeading, h6: MarkdownHeading,
  a: ({ children, href }) => {
    if (href?.startsWith("#")) return <TranscriptMarkdownAnchor href={href}>{children}</TranscriptMarkdownAnchor>;
    if (href && isExternalHref(href)) {
      return <TranscriptExternalLink href={href}>{children}</TranscriptExternalLink>;
    }
    return href ? (
      <WorkspaceFileReferenceLink target={unwrapWorkspaceFileReferenceHref(href)}
        explicitLink={!isImplicitWorkspaceFileReferenceHref(href)}>
        {children}
      </WorkspaceFileReferenceLink>
    ) : (
      <span>{children}</span>
    );
  },
  img: ({ src, alt, title }) => src
    ? <TranscriptMarkdownImage src={src} alt={alt} title={title ?? undefined} />
    : <span>{alt}</span>,
  code: ({ children, className }) => {
    const codeValue = String(children).replace(/\n$/, "");
    if (className || String(children).endsWith("\n")) {
      return <code className={className}>{children}</code>;
    }
    if (!isLikelyWorkspaceFileReference(codeValue)) {
      return <code>{children}</code>;
    }
    return (
      <WorkspaceFileReferenceLink target={codeValue} inlineCode>
        {children}
      </WorkspaceFileReferenceLink>
    );
  },
};

const MarkdownCodeBlock: NonNullable<Components["pre"]> = ({ node, children }) => {
  const [wrap, setWrap] = useState(false);
  const copyButton = useRef<HTMLButtonElement>(null);
  const editor = useContext(TranscriptEditorContext);
  const itemMenu = useContext(TranscriptCodeMenuContext);
  const code = node?.children[0];
  const isCode = code?.type === "element" && code.tagName === "code";
  const source = isCode ? code.children.map(child => child.type === "text" ? child.value : "").join("") : "";
  const classNames = isCode ? code.properties.className : undefined;
  const languageClass = Array.isArray(classNames)
    ? classNames.find((name): name is string => typeof name === "string" && name.startsWith("language-"))
    : undefined;
  const language = languageClass?.slice(9);
  const copy = () => copyButton.current?.click();
  const menu = useChatItemMenu(() => [
    ...(editor ? [{ id: "openCodeInEditor", label: t("chat.itemMenu.openInEditor"),
      tooltip: t("chat.itemMenu.openCodeHint"), run: () => editor.openCode(source, language) }] : []),
    { id: "copyCode", label: t("chat.markdown.codeCopy"), tooltip: t("chat.markdown.codeCopy"), run: copy },
    { id: "wrapCode", label: t(wrap ? "chat.markdown.codeUnwrap" : "chat.markdown.codeWrap"),
      tooltip: t(wrap ? "chat.markdown.codeUnwrap" : "chat.markdown.codeWrap"), run: () => setWrap(!wrap) },
    ...(itemMenu?.actions().map((action, index) => index ? action : { ...action, separatorBefore: true }) ?? []),
  ], isCode, itemMenu?.target);
  if (!isCode) return <pre>{children}</pre>;
  return <div className="chat-code-block" {...menu}>
    <div className="chat-code-toolbar">
      <span className="chat-code-language">{language ?? t("chat.markdown.code")}</span>
      <TooltipButton type="button" className="button-with-icon" aria-label={t("chat.markdown.codeWrap")}
        tooltip={t("chat.markdown.codeWrap")} aria-pressed={wrap} onClick={() => setWrap(!wrap)}>
        <span className="codicon codicon-word-wrap" aria-hidden="true" />
      </TooltipButton>
      <CopyButton buttonRef={copyButton} iconOnly className="button-with-icon" label={t("chat.markdown.codeCopy")} text={source} />
    </div>
    <pre className={wrap ? "chat-code-wrap" : undefined}>{children}</pre>
  </div>;
};

const MARKDOWN_COMPONENTS: Components = { ...INLINE_MARKDOWN_COMPONENTS, pre: MarkdownCodeBlock };
const STREAMING_MARKDOWN_RENDER_INTERVAL_MS = 80;
const MARKDOWN_ENHANCEMENT_QUIET_MS = 600;
export const LARGE_MARKDOWN_DEFER_THRESHOLD = 6_000;
export const LARGE_MARKDOWN_PREVIEW_LENGTH = 6_000;

const MemoizedMarkdown = React.memo(function MemoizedMarkdown({
  value,
  codeToolbar,
}: {
  value: string;
  codeToolbar: boolean;
}): React.ReactNode {
  return (
    <ReactMarkdown
      remarkPlugins={REMARK_PLUGINS}
      rehypePlugins={REHYPE_PLUGINS}
      urlTransform={(url, key) => key === "src" && workspaceImageProtocol.test(url) ? url : defaultUrlTransform(url)}
      components={codeToolbar ? MARKDOWN_COMPONENTS : INLINE_MARKDOWN_COMPONENTS}
    >
      {value}
    </ReactMarkdown>
  );
});

type MarkdownRenderMode = "progressive" | "plain";

interface IdleSchedulerWindow {
  requestIdleCallback?: (
    callback: IdleRequestCallback,
    options?: IdleRequestOptions,
  ) => number;
  cancelIdleCallback?: (handle: number) => void;
}

function scheduleMarkdownEnhancement(callback: () => void): () => void {
  if (typeof window === "undefined") {
    const timer = globalThis.setTimeout(callback, 0);
    return () => globalThis.clearTimeout(timer);
  }
  const scheduler = window as IdleSchedulerWindow;
  let quietTimer: number | null = null;
  let idleHandle: number | null = null;
  let fallbackTimer: number | null = null;
  let completed = false;
  const activityEvents = ["keydown", "pointerdown", "input"] as const;
  const cleanup = () => {
    if (quietTimer !== null) {
      window.clearTimeout(quietTimer);
      quietTimer = null;
    }
    if (idleHandle !== null) {
      scheduler.cancelIdleCallback?.(idleHandle);
      idleHandle = null;
    }
    if (fallbackTimer !== null) {
      window.clearTimeout(fallbackTimer);
      fallbackTimer = null;
    }
  };
  const finish = () => {
    if (completed) return;
    completed = true;
    cleanup();
    for (const eventName of activityEvents) {
      window.removeEventListener(eventName, scheduleAfterQuiet, true);
    }
    callback();
  };
  function scheduleAfterQuiet(): void {
    if (completed) return;
    cleanup();
    quietTimer = window.setTimeout(() => {
      quietTimer = null;
      if (scheduler.requestIdleCallback) {
        idleHandle = scheduler.requestIdleCallback(finish, { timeout: 1_000 });
      } else {
        fallbackTimer = window.setTimeout(finish, 0);
      }
    }, MARKDOWN_ENHANCEMENT_QUIET_MS);
  }
  for (const eventName of activityEvents) {
    window.addEventListener(eventName, scheduleAfterQuiet, true);
  }
  scheduleAfterQuiet();
  return () => {
    completed = true;
    cleanup();
    for (const eventName of activityEvents) {
      window.removeEventListener(eventName, scheduleAfterQuiet, true);
    }
  };
}

function useStreamingMarkdownValue(value: string, streaming: boolean): string {
  const [renderedValue, setRenderedValue] = useState(value);
  const latestValueRef = useRef(value);
  const timerRef = useRef<number | null>(null);
  latestValueRef.current = value;

  useEffect(() => {
    if (!streaming) {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      setRenderedValue(value);
      return;
    }
    if (timerRef.current !== null) {
      return;
    }
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      setRenderedValue(latestValueRef.current);
    }, STREAMING_MARKDOWN_RENDER_INTERVAL_MS);
  }, [streaming, value]);

  useEffect(() => () => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
  }, []);

  return renderedValue;
}

function useProgressiveMarkdown(
  value: string,
  streaming: boolean,
  renderMode: MarkdownRenderMode,
  expanded: boolean,
): boolean {
  const shouldDefer = value.length >= LARGE_MARKDOWN_DEFER_THRESHOLD;
  const [enhancedValue, setEnhancedValue] = useState<string | null>(() =>
    renderMode === "progressive" && !shouldDefer ? value : null,
  );

  useEffect(() => {
    if (expanded && !streaming && renderMode === "progressive") return;
    if (renderMode === "plain" || (shouldDefer && streaming)) {
      setEnhancedValue(null);
      return;
    }
    if (!shouldDefer) {
      setEnhancedValue(value);
      return;
    }
    if (enhancedValue === value) {
      return;
    }
    return scheduleMarkdownEnhancement(() => {
      startTransition(() => setEnhancedValue(value));
    });
  }, [enhancedValue, renderMode, shouldDefer, streaming, value, expanded]);

  return renderMode === "progressive"
    && (!shouldDefer || (!streaming && (expanded || enhancedValue === value)));
}

export interface MarkdownContentProps {
  value: string;
  className?: string;
  streaming?: boolean;
  preview?: "head" | "tail";
  renderMode?: MarkdownRenderMode;
  responseSources?: string;
  contextMenu?: ChatItemMenuHandlers;
  rootRef?: React.Ref<HTMLDivElement>;
  description?: string;
}

function MarkdownContent({
  value,
  className = "",
  streaming = false,
  preview = "head",
  renderMode = "progressive",
  responseSources,
  contextMenu,
  rootRef,
  description,
}: MarkdownContentProps): React.ReactNode {
  const renderedValue = useStreamingMarkdownValue(value, streaming);
  const [expanded, setExpanded] = useState(false);
  const [anchor, setAnchor] = useState<{ href: string; root: Element }>();
  const [missingAnchor, setMissingAnchor] = useState<string>();
  const showTail = streaming || preview === "tail";
  const large = renderedValue.length >= LARGE_MARKDOWN_DEFER_THRESHOLD;
  const bounded = large && !expanded;
  const displayValue = bounded
    ? showTail
      ? renderedValue.slice(-LARGE_MARKDOWN_PREVIEW_LENGTH).replace(/^[\uDC00-\uDFFF]/, "")
      : truncateDisplayText(renderedValue, LARGE_MARKDOWN_PREVIEW_LENGTH)
    : renderedValue;
  const renderMarkdown = useProgressiveMarkdown(displayValue, streaming, renderMode, expanded);
  useEffect(() => {
    if (!anchor || !renderMarkdown) return;
    let id: string;
    try { id = decodeURIComponent(anchor.href.slice(1)).toLowerCase(); }
    catch {
      setMissingAnchor(anchor.href);
      setAnchor(undefined);
      return;
    }
    const heading = id ? Array.from(anchor.root.querySelectorAll<HTMLElement>("[data-markdown-heading]"))
      .find(candidate => candidate.dataset.markdownHeading === id
        && candidate.closest(".chat-markdown") === anchor.root) : anchor.root;
    if (!heading && bounded) {
      startTransition(() => setExpanded(true));
      return;
    }
    if (heading) {
      if (heading instanceof HTMLElement) heading.focus({ preventScroll: true });
      heading.scrollIntoView({ block: "start", inline: "nearest" });
    }
    setMissingAnchor(heading ? undefined : anchor.href);
    setAnchor(undefined);
  }, [anchor, bounded, renderMarkdown, displayValue]);
  const content = renderMarkdown
    ? <MemoizedMarkdown value={displayValue} codeToolbar={!bounded && !streaming} />
    : <div className="chat-markdown-lightweight">{displayValue}</div>;
  return (
    <MarkdownAnchorContext.Provider value={(href, root) => setAnchor({ href, root })}><div
      ref={rootRef}
      className={`chat-markdown ${className}`.trim()}
      data-response-sources={responseSources}
      data-markdown-rendering={renderMarkdown ? "enhanced" : "lightweight"}
      aria-busy={!renderMarkdown}
      aria-description={description}
      {...contextMenu}
    >
      {missingAnchor ? <span className="feedback-announcement" role="alert">{t("workspace.markdown.anchorMissing", missingAnchor)}</span> : null}
      {large ? (
        <>
          {bounded && showTail ? (
            <div className="chat-markdown-preview-note">{t("chat.markdown.tail")}</div>
          ) : null}
          <div className={bounded
            ? `chat-markdown-bounded${showTail ? " chat-markdown-tail" : ""}`
            : undefined}>
            {content}
          </div>
          <button
            type="button"
            className="chat-markdown-show-full button-with-icon"
            aria-expanded={expanded}
            onClick={() => startTransition(() => setExpanded(value => !value))}
          >
            {expanded ? t("chat.markdown.collapse")
              : t("chat.markdown.full", formatNumber(renderedValue.length))}
          </button>
        </>
      ) : content}
    </div></MarkdownAnchorContext.Provider>
  );
}

export default React.memo(MarkdownContent, (previous, next) =>
  previous.value === next.value
  && previous.className === next.className
  && previous.streaming === next.streaming
  && previous.preview === next.preview
  && previous.renderMode === next.renderMode
  && previous.responseSources === next.responseSources
  && previous.rootRef === next.rootRef
  && previous.description === next.description
  && previous.contextMenu === next.contextMenu,
);
