import React from "react";
import type { LoadTurnDetails, ProcessDetailSelection } from "../../api/session/sessionTurnHistory";
import { TranscriptVisibilityContext } from "./TranscriptViewContext";
import { transcriptScrollerSelector } from "./TranscriptProcessRows";

type ReadPage = (beforeApply: () => void) => void;
type HistoryDirection = "before" | "after";
const processReaders = new WeakMap<HTMLElement, ReadPage>();

export function loadProcessOutline(load: LoadTurnDetails, turnId: string | undefined, selection: ProcessDetailSelection,
  beforeApply?: () => void) {
  return load(turnId ? [turnId] : [], null, false,
    selection.executionId ? ["internal", "activity_outline", "assistant_text"] : ["activity_outline", "assistant_text"],
    undefined, selection, beforeApply);
}

/** 只有挂载中的过程边界参与滚动，不给它分配可保存的节点身份。 */
export function useProcessHistoryEdge(readPage?: ReadPage) {
  const visible = React.useContext(TranscriptVisibilityContext);
  const edge = React.useRef<HTMLElement | null>(null);
  return React.useCallback((element: HTMLElement | null) => {
    if (edge.current) processReaders.delete(edge.current);
    edge.current = element;
    if (element && visible && readPage) processReaders.set(element, readPage);
  }, [readPage, visible]);
}

export function readProcessPage(scroller: HTMLElement, direction: HistoryDirection, distance: number, beforeApply: (body: HTMLElement) => void): boolean {
  const viewport = scroller.getBoundingClientRect();
  for (const edge of scroller.querySelectorAll<HTMLElement>(`[data-process-history-edge="${direction}"]`)) {
    const read = processReaders.get(edge);
    if (!read || edge.closest(transcriptScrollerSelector) !== scroller) continue;
    const {top, bottom} = edge.getBoundingClientRect();
    if (top >= viewport.bottom || bottom <= viewport.top) continue;
    const distanceFromEdge = direction === "before" ? top - viewport.top : viewport.bottom - bottom;
    const atTranscriptEdge = direction === "before" ? scroller.scrollTop <= 2
      : scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2;
    if (!atTranscriptEdge && distanceFromEdge > 48 + distance) continue;
    const body = edge.closest<HTMLElement>(".chat-thinking-body") ?? edge;
    read(() => beforeApply(body));
    return true;
  }
  return false;
}

/** 正文占位进入实际视口后，沿当前来源读取一次。 */
export function useVisibleHistoryRead<T extends HTMLElement>(key: string | undefined, enabled: boolean, read: () => void) {
  const visible = React.useContext(TranscriptVisibilityContext);
  const element = React.useRef<T | null>(null);
  const attempted = React.useRef<string>();
  const latestRead = React.useRef(read);
  latestRead.current = read;
  React.useEffect(() => { if (!enabled) attempted.current = undefined; }, [enabled]);
  React.useEffect(() => {
    const node = element.current;
    if (!key || attempted.current === key || !enabled || !visible || !node || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(entries => {
      if (attempted.current === key || !entries.some(entry => entry.isIntersecting)) return;
      observer.disconnect();
      attempted.current = key;
      latestRead.current();
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [key, enabled, visible]);
  return element;
}
