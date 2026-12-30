import { useDelayedBusy } from "../feedback/ActionButton";
import { useTranscriptDisclosure, useDisclosureFocus } from "./TranscriptViewContext";
import { itemPresentationNode, nodeAttributes, nodeKey, responseNode, responseNodeMembers, type TranscriptNodeKey } from "../../state/timeline/transcriptNodes";
import { t } from "../../../../shared/core/i18n/index.js";
import React from "react";
import { deriveToolRowDisplay, type McpToolReference } from "../../state/display/toolDisplay";
import type { TimelineItem } from "../../state/timeline/timelineTypes";
import MarkdownContent from "./MarkdownContent";
import { DetailStatus, detailFailure, detailIssue, ProgramCalls, type CallDisplay } from "./ProgramCalls";
import { errorMessage } from "../../utils/errorMessage";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { MessageSearchLocation, MessageSearchLocationContext } from "./messageSearchLocation";
import { useWorkspaceFileReferenceContext } from "../workspace/WorkspaceFileReferenceContext";
import TooltipButton from "../overlays/TooltipButton";
import { useHoverCard } from "../overlays/TooltipButton";
import { responseItemForkActions, responseItemMenuActions, responseItemTarget, TranscriptCodeMenuContext,
  useChatItemMenu, type ForkItem } from "./itemContextMenu";

export const McpToolReferenceContext = React.createContext<((reference: McpToolReference) => React.ReactNode) | undefined>(undefined);

type ToolItem = Extract<TimelineItem, { kind: "aggregated_tool" }>;

function toolStatus(item: ToolItem, toolLabel?: string): {
  icon: string;
  label: string;
  className: string;
} {
  const name = toolLabel ?? item.toolName;
  if (item.active) {
    return {
      icon: "codicon-loading codicon-modifier-spin",
      label: t("chat.tool.running", name),
      className: "is-active",
    };
  }
  if (item.incomplete) {
    return {
      icon: "codicon-debug-stop",
      label: t("chat.tool.incomplete", name),
      className: "is-incomplete",
    };
  }
  if (item.outcomeUnknown) {
    return {
      icon: "codicon-warning",
      label: t("chat.tool.unknown", name),
      className: "is-unknown",
    };
  }
  if (item.failed) {
    return {
      icon: "codicon-error",
      label: t("chat.tool.failed", name),
      className: "is-failed",
    };
  }
  if (item.declared) {
    return { icon: "codicon-tools", label: t("chat.tool.declared", name), className: "is-declared" };
  }
  return {
    icon: "codicon-check",
    label: toolLabel ?? t("chat.tool.completed", name),
    className: "is-complete",
  };
}

function ToolRow({
  item,
  showRawDetails,
  onLoadDetails, parentNode, onForkItem,
}: {
  item: ToolItem;
  showRawDetails: boolean;
  onLoadDetails?: (itemId?: string) => Promise<void>;
  parentNode?: TranscriptNodeKey;
  onForkItem?: ForkItem;
}): React.ReactNode {
  const { message, tool, item: locatedItem, onMount, close, watchDetailFailure } = React.useContext(MessageSearchLocationContext);
  const navigationTarget = locatedItem ?? tool ?? message;
  const locatedToolId = tool && item.responseSources?.some(entry => entry.source?.item_id === tool.item_id) ? tool.item_id : undefined;
  const locatedItemId = message?.role === "tool" && item.responseSources?.some(entry => entry.source?.item_id === message.reference?.item_id)
    ? message.reference?.item_id : undefined;
  const inputSource = item.responseSources?.find(part => part.kind === "tool_call");
  const inputPoint = inputSource?.source.fork_point;
  const key = inputSource ? responseNode(inputSource, "header") : itemPresentationNode(item, "header");
  const [open, setOpen] = useTranscriptDisclosure(key);
  const focus = useDisclosureFocus(open);
  const exactId = locatedToolId ?? locatedItem?.item_id;
  const exactSource = exactId ? item.responseSources?.find(entry => entry.source.item_id === exactId) : undefined;
  const containsTarget = Boolean(locatedItemId || exactSource);
  const locateRef = React.useCallback((element: HTMLElement | null) => { if (element && locatedToolId && open) onMount(); }, [locatedToolId, open, onMount]);
  const [loading, setLoading] = React.useState(false);
  const loadingVisible = useDelayedBusy(loading);
  const [downloading, setDownloading] = React.useState(false);
  const [downloadError, setDownloadError] = React.useState<string | null>(null);
  const [error, setError] = React.useState<ReturnType<typeof detailFailure> | null>(null);
  React.useEffect(() => { if (containsTarget) { setError(null); setOpen(true); } }, [navigationTarget, containsTarget, setOpen]);
  const fileReferences = useWorkspaceFileReferenceContext();
  const hasMaterializedDetails = Boolean(
    locatedItemId
    || locatedToolId
    || item.detailsLoaded
    || item.inputText
    || item.resultText
    || showRawDetails
    || Object.keys(item.rawStart).length > 0
    || Object.keys(item.rawEnd).length > 0,
  );
  // 实时结果已有可展示正文，只有历史摘要才需要按来源补读。
  const hasSummary = exactSource ? exactSource.projection === "summary"
    : item.responseSources?.some(part => part.projection === "summary");
  const canLoadDetails = Boolean(item.toolCallId && onLoadDetails && hasSummary);
  const hasDetails = hasMaterializedDetails || canLoadDetails;
  const renderMcp = React.useContext(McpToolReferenceContext);
  const { toolLabel, previewText, parametersText, detailsContent, download, mcp } = deriveToolRowDisplay(item, open);
  const status = toolStatus(item, toolLabel);
  // 折叠时悬停行内即可核对完整参数；展开后与正文重复，因此不再显示。
  const parameterCard = !open && parametersText
    ? <>
        <div className="chat-tool-parameter-heading">{t("chat.tool.parameters")}</div>
        <pre className="chat-tool-parameter-body">{parametersText}</pre>
      </>
    : undefined;
  const {
    anchor: parameterAnchor, trigger: parameterTrigger, overlay: parameterOverlay,
  } = useHoverCard<HTMLElement>(parameterCard, {}, "product-tooltip-tool-parameters");
  const downloadLabel = download ? t("chat.file.download", download.name) : "";
  React.useEffect(() => {
    if (!open || loading || error || !canLoadDetails || !onLoadDetails || locatedItemId) return;
    setLoading(true);
    const report = watchDetailFailure?.((exactSource ? [exactSource] : item.responseSources ?? []).map(part => responseNode(part)));
    void onLoadDetails(exactSource?.source.item_id).catch(cause => { setError(detailFailure(cause)); report?.(cause); })
      .finally(() => setLoading(false));
  }, [open, exactSource, locatedItemId, canLoadDetails, onLoadDetails, error]);
  const handleClick = () => { if (open && containsTarget) close(); setError(null); setOpen(!open); };

  const resultSource = item.responseSources?.find(part => part.kind === "tool_result");
  const program = item.toolName === "run_code";
  const issue = error ?? detailIssue(item.toolDetailState);
  const inputTarget = () => responseItemTarget(item, "tool_call");
  const resultTarget = () => responseItemTarget(item, "tool_result");
  const inputMenu = useChatItemMenu(() => responseItemMenuActions(item, onForkItem, "tool_call"), Boolean(inputSource), inputTarget);
  const resultMenu = useChatItemMenu(() => responseItemMenuActions(item, onForkItem, "tool_result"), Boolean(resultSource), resultTarget);
  const render = (calls: CallDisplay) => (
    <section {...parameterTrigger} ref={element => { focus.root.current = element; locateRef(element); parameterAnchor.current = element; }} data-tool-result-item-id={locatedToolId} className={`chat-tool-row ${status.className}`} data-response-sources={item.responseSources ? JSON.stringify(item.responseSources) : undefined}>
      {parameterOverlay}
      <div className="chat-tool-actions">
        <TooltipButton ref={focus.header}
          type="button"
          className="chat-tool-summary" {...nodeAttributes(key, parentNode)} data-transcript-members={JSON.stringify(item.responseSources?.flatMap(responseNodeMembers) ?? [key])}
          data-fork-view-id={inputPoint?.view_id} data-fork-view-revision={inputPoint?.view_revision}
          aria-expanded={open}
          aria-busy={loading} aria-description={loading ? t("chat.tool.loading") : undefined}
          tooltip={toolLabel && hasDetails && !open ? t("chat.tool.viewRawResult") : undefined}
          disabled={!hasDetails}
          onClick={() => void handleClick()}
        >
          <span className={`codicon ${loadingVisible ? "codicon-loading codicon-modifier-spin" : status.icon}`} aria-hidden="true" />
          <span className="chat-tool-label">{status.label}</span>
          {!download || !fileReferences ? <span className="chat-tool-preview">{calls.summary ?? previewText}</span> : null}
          {hasDetails ? (
            <span
              className={`codicon ${open ? "codicon-chevron-down" : "codicon-chevron-right"}`}
              aria-hidden="true"
            />
          ) : null}
        </TooltipButton>
        {issue ? <DetailStatus issue={issue} retry={() => setError(null)} /> : calls.status}
        {download && fileReferences ? <TooltipButton type="button" className="chat-file-reference chat-tool-download"
          tooltip={downloadError ? failureSummary(downloadError) : downloadLabel} aria-label={downloadLabel} aria-invalid={!!downloadError}
          disabled={downloading} aria-busy={downloading} onClick={async () => {
            setDownloading(true);
            setDownloadError(null);
            try {
              await fileReferences.download(download);
            } catch (cause) {
              setDownloadError(errorMessage(cause));
            } finally {
              setDownloading(false);
            }
          }}>
          <span className={downloadError ? "codicon codicon-error" : "codicon codicon-cloud-download"} aria-hidden="true" />
          <span>{downloadLabel}</span>
        </TooltipButton> : null}
      </div>
      {mcp && renderMcp?.(mcp)}
      {downloadError ? <div className="feedback-announcement" role="alert">{failureSummary(downloadError)}</div> : null}
      {open ? (
        <div className="chat-tool-details">
          {locatedItemId ? <MessageSearchLocation itemId={locatedItemId} /> : null}
          {calls.content}
          {detailsContent && (inputSource || detailsContent.input) ? <div {...inputMenu} {...nodeAttributes(inputSource ? responseNode(inputSource,"tool_input") : nodeKey({kind: "stream", id: item.id}, "tool_input"), key)}
            data-transcript-pending={inputSource?.projection === "summary" ? loading ? "loading" : "true" : undefined}>
            <TranscriptCodeMenuContext.Provider value={inputSource ? {
              actions: () => responseItemForkActions(item, onForkItem, "tool_call"), target: inputTarget,
            } : null}>
              <MarkdownContent value={detailsContent.input} />
            </TranscriptCodeMenuContext.Provider>
          </div> : null}
          {detailsContent && (resultSource || detailsContent.result) ? <div {...resultMenu} {...nodeAttributes(resultSource ? responseNode(resultSource,"tool_output") : nodeKey({kind: "stream", id: item.id}, "tool_output"), key)}
            data-transcript-pending={resultSource?.projection === "summary" ? loading ? "loading" : "true" : undefined}>
            {detailsContent.rawResult
              ? detailsContent.result && <pre className="chat-tool-result-raw" role="region"
                aria-label={t("chat.tool.rawResult")} tabIndex={0}>{detailsContent.result}</pre>
              : <TranscriptCodeMenuContext.Provider value={resultSource ? {
                actions: () => responseItemForkActions(item, onForkItem, "tool_result"), target: resultTarget,
              } : null}>
                <MarkdownContent value={detailsContent.result} />
              </TranscriptCodeMenuContext.Provider>}
          </div> : null}
          {showRawDetails ? (
            <details className="chat-tool-raw">
              <summary>{t("chat.tool.raw")}</summary>
              <pre>{JSON.stringify({ start: item.rawStart, end: item.rawEnd }, null, 2)}</pre>
            </details>
          ) : null}
        </div>
      ) : null}
    </section>
  );
  const view = resultSource?.source.fork_point;
  return program ? <ProgramCalls view={view && `${view.view_id}:${view.view_revision}`} attempt={item.toolAttemptId} itemId={resultSource?.source.item_id} open={open}>
    {render}
  </ProgramCalls> : render({});
}

export default React.memo(ToolRow);
