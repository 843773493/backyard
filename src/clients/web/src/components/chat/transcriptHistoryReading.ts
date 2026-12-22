import React from "react";
import { TranscriptVisibilityContext } from "./TranscriptViewContext";

type ReadEarlier = (beforeApply: () => void) => void;
const processReaders = new WeakMap<HTMLElement, ReadEarlier>();

/** 只有挂载中的过程边界参与滚动，不给它分配可保存的节点身份。 */
export function useProcessHistoryEdge(readEarlier?: ReadEarlier) {
  const visible = React.useContext(TranscriptVisibilityContext);
  const edge = React.useRef<HTMLElement | null>(null);
  return React.useCallback((element: HTMLElement | null) => {
    if (edge.current) processReaders.delete(edge.current);
    edge.current = element;
    if (element && visible && readEarlier) processReaders.set(element, readEarlier);
  }, [readEarlier, visible]);
}

export function readEarlierProcessPage(scroller: HTMLElement, distance: number, beforeApply: (edge: HTMLElement) => void): boolean {
  const viewport = scroller.getBoundingClientRect();
  const limit = scroller.scrollTop <= 2 ? viewport.bottom : Math.min(viewport.bottom, viewport.top + 48 + distance);
  for (const edge of scroller.querySelectorAll<HTMLElement>("[data-process-history-edge]")) {
    const read = processReaders.get(edge);
    if (!read || edge.closest("[data-virtuoso-scroller]") !== scroller) continue;
    const {top, bottom} = edge.getBoundingClientRect();
    if (top > limit || top < viewport.top - 2 || bottom <= viewport.top) continue;
    read(() => beforeApply(edge));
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
