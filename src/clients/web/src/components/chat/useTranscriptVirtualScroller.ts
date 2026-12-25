import { anchorContentPoint, captureReadingAnchor, findTranscriptNode, intersectsTranscriptViewport, transcriptNodeAncestors } from "./transcriptGeometry";
import type { LoadAroundTurn, LoadDirectionalTurnPage, TurnNavigationTarget } from "../../api/session/sessionTurnHistory";
import React from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import type { VirtuosoHandle } from "react-virtuoso";
import {
  advanceTranscriptVirtualIndex,
  type TranscriptVirtualIndexState,
} from "../../state/session/turnVirtualization";
import { persistentTranscriptAnchor, type ChatTranscriptItem } from "./transcriptItems";
import { errorMessage } from "../../utils/errorMessage";
import { useTranscriptNavigation, type TranscriptViewportPosition, type TranscriptViewportChangeReason } from "./useTranscriptNavigation";
import { readProcessPage } from "./transcriptHistoryReading";
import type { CaptureTranscriptLayout } from "./TranscriptViewContext";

const SCROLL_POSITION_CHANGE_TOLERANCE_PX = 0.5;
const NATIVE_SCROLLBAR_HIT_WIDTH_PX = 24;

/** 编辑器组内的临时导航；预览不发布持久视图状态。 */
export interface TranscriptViewportController {
  capture(): TranscriptViewportPosition | undefined;
  navigate(position: TranscriptViewportPosition, preview: boolean): void;
  cancel(): void;
}

export function requestTurnFollowLatestFrame(
  requestFrame: (callback: FrameRequestCallback) => number,
  shouldFollow: () => boolean,
  scrollToLatest: () => void,
): number {
  return requestFrame(() => {
    if (shouldFollow()) {
      scrollToLatest();
    }
  });
}

function isNativeScrollbarPointer(
  event: MouseEvent | PointerEvent,
  scroller: HTMLElement,
): boolean {
  if (event.target !== scroller) return false;
  const primaryButtonDown = event.type === "mousemove" || event.type === "pointermove"
    ? event.buttons === 1
    : event.button === 0;
  if (!primaryButtonDown) return false;
  const bounds = scroller.getBoundingClientRect();
  return (
    event.clientX >= bounds.right - NATIVE_SCROLLBAR_HIT_WIDTH_PX
    && event.clientX <= bounds.right
    && event.clientY >= bounds.top
    && event.clientY <= bounds.bottom
  );
}

export function useTranscriptVirtualScroller({
  items,
  scopeKey,
  onLoadNewerMessages,
  onLoadLatestMessages,
  onLoadOlderMessages,
  onLoadAroundTurn,
  hasNewerMessages,
  hasOlderMessages,
  loadingNewerMessages,
  loadingOlderMessages,
  historyLoading,
  viewState,
  onViewStateChange,
  onViewStateRestoreStatus,
  messageNavigation,
  onViewportReady,
}: {
  items: readonly ChatTranscriptItem[];
  scopeKey: string;
  onLoadNewerMessages: LoadDirectionalTurnPage;
  onLoadLatestMessages: () => Promise<void>;
  onLoadOlderMessages: LoadDirectionalTurnPage;
  onLoadAroundTurn: LoadAroundTurn;
  hasNewerMessages: boolean;
  hasOlderMessages: boolean;
  loadingNewerMessages: boolean;
  loadingOlderMessages: boolean;
  historyLoading: boolean;
  viewState?: TranscriptViewportPosition | null;
  onViewStateChange?: (payload: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void;
  onViewStateRestoreStatus?: (message: string) => void;
  messageNavigation?: TurnNavigationTarget;
  onViewportReady?: (controller: TranscriptViewportController | undefined) => void;
}) {
  const streamRef = React.useRef<VirtuosoHandle | null>(null);
  const scrollerRef = React.useRef<HTMLElement | null>(null);
  const followsLatestRef = React.useRef(true);
  const [atBottom, setAtBottom] = React.useState(true);
  const [nativeScrollbarDragging, setNativeScrollbarDragging] = React.useState(false);
  const virtualIndexRef = React.useRef<TranscriptVirtualIndexState | null>(null);
  const renderedFirstItemIndexRef = React.useRef<number | null>(null);
  const renderedFirstItemIndexScopeKeyRef = React.useRef<string | null>(null);
  const nativeScrollbarDragRef = React.useRef(false);
  const nativeScrollbarDragStartScrollTopRef = React.useRef(0);
  const nativeScrollbarDragMovedRef = React.useRef(false);
  const nativeScrollbarWasFollowingRef = React.useRef(false);
  const nativeScrollbarReleaseRef = React.useRef<{ scopeKey: string; scrollTop: number } | null>(null);
  const pointerButtonsRef = React.useRef(0);
  const finishNativeScrollbarDragRef = React.useRef<() => void>(() => undefined);
  const scrollerCleanupRef = React.useRef<(() => void) | null>(null);
  const olderRequestActiveRef = React.useRef(false);
  const newerRequestActiveRef = React.useRef(false);
  const userRequestedOlderRef = React.useRef(false);
  const userRequestedNewerRef = React.useRef(false);
  const loadOlderMessagesRef = React.useRef<() => Promise<void>>(
    async () => undefined,
  );
  const loadNewerMessagesRef = React.useRef<() => Promise<void>>(async () => undefined);
  const viewStateTimerRef = React.useRef<number | null>(null);
  const previewRef = React.useRef(false);
  const viewportState = React.useRef({items, hasNewerMessages});
  viewportState.current = {items, hasNewerMessages};
  const userScrollingRef = React.useRef(false);
  if (virtualIndexRef.current?.scopeKey !== scopeKey) {
    previewRef.current = false;
    followsLatestRef.current = true;
    userRequestedOlderRef.current = false;
    userRequestedNewerRef.current = false;
    nativeScrollbarReleaseRef.current = null;
  }
  const itemKeys = React.useMemo(() => items.map((item) => item.key), [items]);
  virtualIndexRef.current = advanceTranscriptVirtualIndex(
    virtualIndexRef.current,
    scopeKey,
    itemKeys,
  );
  const currentFirstItemIndex = virtualIndexRef.current.firstItemIndex;
  if (renderedFirstItemIndexScopeKeyRef.current !== scopeKey) {
    renderedFirstItemIndexScopeKeyRef.current = scopeKey;
    renderedFirstItemIndexRef.current = currentFirstItemIndex;
  }
  if (!nativeScrollbarDragging) {
    renderedFirstItemIndexRef.current = currentFirstItemIndex;
  }
  const firstItemIndex = nativeScrollbarDragging
    ? renderedFirstItemIndexRef.current ?? currentFirstItemIndex
    : currentFirstItemIndex;
  const layoutRevision = React.useMemo(() => items.map((item) => item.kind === "turn"
    ? [
      item.key,
      item.conversation.turnRevision ?? 0,
      item.conversation.turnItemsView ?? "pending",
      item.conversation.status,
    ].join(":")
    : item.key).join("|"), [items]);

  const markerLayout = React.useRef<{ row: HTMLElement; height: number; itemCount: number; align: () => void } | null>(null);
  const clearMarkerLayout = React.useCallback(() => {
    markerLayout.current = null;
  }, []);
  const {
    anchorRef, retainedPosition, viewportAnchored, cancelAnchor, closeMessageNavigation, navigateToTurn, navigateToAnchor, navigation, locatedMessage, locatedTool, locatedItem,
    preserveViewport, alignAnchor, scheduleAnchorAlignment, handleAnchorHeightChanged, scrollToLatest, watchDetailFailure,
  } = useTranscriptNavigation({
    items, scopeKey, streamRef, scrollerRef, followsLatestRef,
    onLoadAroundTurn, onLoadLatestMessages, hasNewerMessages, historyLoading,
    messageNavigation,
    viewState, onViewStateChange: (position, reason) => {
      if (!previewRef.current) onViewStateChange?.(position, reason);
    }, onViewStateRestoreStatus,
  });
  const captureTranscriptLayout = React.useCallback<CaptureTranscriptLayout>((row, reason) => {
    const scroller = row.closest<HTMLElement>(".chat-transcript");
    if (!scroller || nativeScrollbarDragRef.current) return;
    // 自动收起与测量回调对齐同一个阅读锚点，避免先移到临时位置再移回来。
    if (reason === "content-resize" && anchorRef.current) return alignAnchor;
    const bubble = reason === "leading-context" ? row.querySelector<HTMLElement>(".chat-user-row > [data-transcript-node]") : null;
    if (reason === "leading-context" && !bubble) return;
    const atTail = !viewportState.current.hasNewerMessages
      && scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2;
    const bubbleVisible = bubble && intersectsTranscriptViewport(scroller, bubble);
    if (followsLatestRef.current && !bubbleVisible) return;
    const reading = (followsLatestRef.current || atTail) && bubbleVisible ? null : captureReadingAnchor(scroller);
    const element = reading ? findTranscriptNode(scroller, reading.node_key)?.element : bubble;
    if (!element || !intersectsTranscriptViewport(scroller, element)) return;
    const point = () => reading
      ? anchorContentPoint(element, reading.content_position) : element.getBoundingClientRect().top;
    const before = point();
    const align = () => {
      if (!scroller.contains(element)) return;
      const delta = point() - before;
      if (Math.abs(delta) > SCROLL_POSITION_CHANGE_TOLERANCE_PX) scroller.scrollTop += delta;
    };
    return () => {
      align();
      if (reason !== "leading-context") return;
      // 历史 revision 确认并不代表正文增长；只抑制此次前插引起的跟尾。
      const itemCount = viewportState.current.items.length;
      markerLayout.current = { row, height: row.getBoundingClientRect().height, itemCount, align };
    };
  }, [alignAnchor, anchorRef]);
  React.useLayoutEffect(() => { setAtBottom(true); clearMarkerLayout(); }, [scopeKey, clearMarkerLayout]);
  React.useEffect(() => { previewRef.current = false; }, [messageNavigation]);
  const navigateFromUser = React.useCallback((...args: Parameters<typeof navigateToTurn>) => {
    userRequestedOlderRef.current = false;
    userRequestedNewerRef.current = false;
    previewRef.current = false;
    clearMarkerLayout();
    navigateToTurn(...args);
  }, [navigateToTurn, clearMarkerLayout]);
  const scrollFromUser = React.useCallback((...args: Parameters<typeof scrollToLatest>) => {
    userRequestedOlderRef.current = false;
    userRequestedNewerRef.current = false;
    previewRef.current = false;
    clearMarkerLayout();
    scrollToLatest(...args);
  }, [scrollToLatest, clearMarkerLayout]);
  const captureViewport = React.useCallback((): TranscriptViewportPosition | undefined => {
    if (retainedPosition.current) return retainedPosition.current;
    const task = anchorRef.current;
    if (task && !task.located) return;
    if (followsLatestRef.current) return {reading_anchor:null,follow_latest:true};
    const scroller = scrollerRef.current;
    if (!scroller) return undefined;
    const anchor = captureReadingAnchor(scroller);
    const saved = anchor && persistentTranscriptAnchor(viewportState.current.items, anchor, transcriptNodeAncestors(scroller, anchor.node_key));
    if (saved) return {reading_anchor:saved,follow_latest:false};
  }, [anchorRef, retainedPosition]);
  React.useLayoutEffect(() => {
    if (historyLoading) return;
    onViewportReady?.({ capture: captureViewport,
      navigate(position, preview) {
        userRequestedOlderRef.current = false;
        userRequestedNewerRef.current = false;
        previewRef.current = preview;
        clearMarkerLayout();
        if (position.follow_latest) {
          if (preview) retainedPosition.current = position;
          scrollToLatest("auto", true, preview);
        }
        else if (position.reading_anchor) navigateToAnchor(position.reading_anchor, preview);
      }, cancel: () => cancelAnchor(true) });
    return () => onViewportReady?.(undefined);
  }, [cancelAnchor, captureViewport, clearMarkerLayout, historyLoading, navigateToAnchor, onViewportReady, retainedPosition, scrollToLatest]);
  const handleTranscriptClickCapture = React.useCallback((event: React.MouseEvent<HTMLElement>) => {
    const target = event.target instanceof HTMLElement
      ? event.target.closest<HTMLElement>("button[aria-expanded], summary") : null;
    if (!target?.closest("[data-transcript-node]")) return;
    userRequestedNewerRef.current = false;
    userRequestedOlderRef.current = false;
    previewRef.current = false;
    cancelAnchor();
    preserveViewport();
  }, [cancelAnchor, preserveViewport]);

  const bindScroller = React.useCallback((element: HTMLElement | Window | null) => {
    if (scrollerRef.current) {
      scrollerRef.current.onwheel = null;
      scrollerRef.current.ontouchstart = null;
      scrollerRef.current.onscroll = null;
      scrollerRef.current.onkeydown = null;
    }
    scrollerCleanupRef.current?.();
    scrollerCleanupRef.current = null;
    const scroller = typeof HTMLElement !== "undefined"
      && element instanceof HTMLElement
      ? element
      : null;
    scrollerRef.current = scroller;
    if (!scroller) return;
    scheduleAnchorAlignment();
    let previousTop = scroller.scrollTop;
    const atPageEnd = () => scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2;
    // Virtuoso 的 endReached 表示尾行已渲染（可能仍在 overscan），不是用户实际读到本页末尾。
    const preserveProcess = (body: HTMLElement) => {
      if (scrollerRef.current === scroller && virtualIndexRef.current?.scopeKey === scopeKey &&
        !nativeScrollbarDragRef.current) {
        followsLatestRef.current = false;
        preserveViewport(body);
      }
    };
    const pageForwardAtEdge = (distance = 0) => {
      if (!userRequestedNewerRef.current || anchorRef.current) return;
      if (readProcessPage(scroller, "after", distance, preserveProcess)) {
        userRequestedNewerRef.current = false;
        return;
      }
      if (!atPageEnd()) return;
      void loadNewerMessagesRef.current().catch((error: unknown) => {
        onViewStateRestoreStatus?.(t("chat.history.loadNewerFailed", errorMessage(error)));
      });
    };
    const pageBackwardAtEdge = (distance = 0) => {
      if (!userRequestedOlderRef.current || anchorRef.current) return;
      if (readProcessPage(scroller, "before", distance, preserveProcess)) {
        userRequestedOlderRef.current = false;
        return;
      }
      if (scroller.scrollTop > 2) return;
      void loadOlderMessagesRef.current().catch((error: unknown) => {
        onViewStateRestoreStatus?.(t("chat.history.loadOlderFailed", errorMessage(error)));
      });
    };
    const handleUserWheel = (event: WheelEvent) => {
      if (!event.deltaY) return;
      if (markerLayout.current) clearMarkerLayout();
      userScrollingRef.current = true;
      previewRef.current = false;
      cancelAnchor();
      userRequestedOlderRef.current = event.deltaY < 0;
      userRequestedNewerRef.current = event.deltaY > 0;
      if (event.deltaY > 0) pageForwardAtEdge();
      else {
        followsLatestRef.current = false;
        pageBackwardAtEdge();
      }
    };
    scroller.addEventListener("wheel", handleUserWheel, { passive: true });
    const settleReading = () => {
      if (!userScrollingRef.current || nativeScrollbarDragRef.current) return;
      if (viewStateTimerRef.current !== null) window.clearTimeout(viewStateTimerRef.current);
      viewStateTimerRef.current = null;
      userScrollingRef.current = false;
      if (virtualIndexRef.current?.scopeKey !== scopeKey || anchorRef.current || previewRef.current) return;
      const position = captureViewport();
      if (!olderRequestActiveRef.current && !newerRequestActiveRef.current) preserveViewport();
      if (position) onViewStateChange?.(position, "scroll");
    };
    const handleScrollEnd = () => {
      if (nativeScrollbarDragRef.current) {
        if (pointerButtonsRef.current === 0) {
          finishNativeScrollbarDragRef.current();
        }
      }
      settleReading();
    };
    scroller.addEventListener("scrollend", handleScrollEnd);
    let clientHeight = scroller.clientHeight;
    const resize = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => {
      const height = scroller.clientHeight;
      if (height === clientHeight) return;
      clientHeight = height;
      if (height > 0 && followsLatestRef.current && !markerLayout.current) scrollToLatest("auto", false);
    });
    resize?.observe(scroller);
    scrollerCleanupRef.current = () => {
      resize?.disconnect();
      if (viewStateTimerRef.current !== null) window.clearTimeout(viewStateTimerRef.current);
      viewStateTimerRef.current = null;
      scroller.removeEventListener("wheel", handleUserWheel);
      scroller.removeEventListener("scrollend", handleScrollEnd);
    };
    scroller.onscroll = () => {
      const top = scroller.scrollTop;
      if (userScrollingRef.current && !anchorRef.current && top !== previousTop) {
        // 实际滚动后立刻允许宿主抓取新位置，不等防抖写入 IndexedDB。
        retainedPosition.current = undefined;
        followsLatestRef.current = top > previousTop && atPageEnd()
          && !nativeScrollbarDragRef.current && !viewportState.current.hasNewerMessages;
        if (top > previousTop && userRequestedNewerRef.current) {
          pageForwardAtEdge(top - previousTop);
        } else if (top < previousTop) pageBackwardAtEdge(previousTop - top);
      }
      previousTop = top;
      if (
        nativeScrollbarDragRef.current
        && Math.abs(
          scroller.scrollTop - nativeScrollbarDragStartScrollTopRef.current,
        ) > SCROLL_POSITION_CHANGE_TOLERANCE_PX
      ) {
        nativeScrollbarDragMovedRef.current = true;
      }
      if (
        typeof window === "undefined"
        || !userScrollingRef.current
        || viewStateTimerRef.current !== null
      ) return;
      viewStateTimerRef.current = window.setTimeout(() => {
        viewStateTimerRef.current = null;
        settleReading();
      }, 250);
    };
    scroller.ontouchstart = () => {
      if (markerLayout.current) clearMarkerLayout();
      userRequestedOlderRef.current = true;
      userRequestedNewerRef.current = true;
      userScrollingRef.current = true;
      previewRef.current = false;
      cancelAnchor();
      followsLatestRef.current = false;
    };
    scroller.onkeydown = event => {
      if (event.defaultPrevented || !["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End"].includes(event.key)) return;
      if (markerLayout.current) clearMarkerLayout();
      userRequestedNewerRef.current = ["ArrowDown", "PageDown", "End"].includes(event.key);
      userRequestedOlderRef.current = !userRequestedNewerRef.current;
      userScrollingRef.current = true;
      previewRef.current = false;
      cancelAnchor();
      followsLatestRef.current = false;
      if (userRequestedNewerRef.current) pageForwardAtEdge();
      else pageBackwardAtEdge();
    };
  }, [anchorRef, cancelAnchor, captureViewport, clearMarkerLayout, onViewStateChange, onViewStateRestoreStatus, preserveViewport, retainedPosition, scheduleAnchorAlignment, scopeKey, scrollToLatest]);

  React.useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    const startNativeScrollbarDrag = (event: MouseEvent | PointerEvent) => {
      pointerButtonsRef.current = event.buttons;
      const scroller = scrollerRef.current;
      if (
        !scroller
        || !isNativeScrollbarPointer(event, scroller)
      ) {
        return;
      }
      userRequestedOlderRef.current = true;
      userRequestedNewerRef.current = true;
      previewRef.current = false;
      userScrollingRef.current = true;
      if (nativeScrollbarDragRef.current) return;
      if (markerLayout.current) clearMarkerLayout();
      nativeScrollbarWasFollowingRef.current = followsLatestRef.current;
      nativeScrollbarReleaseRef.current = null;
      cancelAnchor();
      followsLatestRef.current = false;
      nativeScrollbarDragRef.current = true;
      nativeScrollbarDragStartScrollTopRef.current = scroller.scrollTop;
      nativeScrollbarDragMovedRef.current = false;
      setNativeScrollbarDragging(true);
    };
    const finishNativeScrollbarDrag = () => {
      if (!nativeScrollbarDragRef.current) return;
      pointerButtonsRef.current = 0;
      const userMovedScrollbar = nativeScrollbarDragMovedRef.current;
      if (userMovedScrollbar && scrollerRef.current) {
        const {scrollHeight, clientHeight, scrollTop} = scrollerRef.current;
        followsLatestRef.current = !viewportState.current.hasNewerMessages && scrollHeight - clientHeight - scrollTop <= 2;
        if (!followsLatestRef.current && virtualIndexRef.current && renderedFirstItemIndexRef.current !== virtualIndexRef.current.firstItemIndex) {
          nativeScrollbarReleaseRef.current = {
            scopeKey: virtualIndexRef.current.scopeKey,
            scrollTop: scrollerRef.current.scrollTop,
          };
        }
      } else if (nativeScrollbarWasFollowingRef.current) {
        followsLatestRef.current = true;
      }
      nativeScrollbarDragRef.current = false;
      nativeScrollbarDragMovedRef.current = false;
      setNativeScrollbarDragging(false);
    };
    finishNativeScrollbarDragRef.current = finishNativeScrollbarDrag;

    window.addEventListener("pointerdown", startNativeScrollbarDrag, true);
    window.addEventListener("mousedown", startNativeScrollbarDrag, true);
    window.addEventListener("pointermove", startNativeScrollbarDrag, true);
    window.addEventListener("mousemove", startNativeScrollbarDrag, true);
    window.addEventListener("pointerup", finishNativeScrollbarDrag, true);
    window.addEventListener("mouseup", finishNativeScrollbarDrag, true);
    window.addEventListener("pointercancel", finishNativeScrollbarDrag, true);
    window.addEventListener("blur", finishNativeScrollbarDrag);
    return () => {
      window.removeEventListener("pointerdown", startNativeScrollbarDrag, true);
      window.removeEventListener("mousedown", startNativeScrollbarDrag, true);
      window.removeEventListener("pointermove", startNativeScrollbarDrag, true);
      window.removeEventListener("mousemove", startNativeScrollbarDrag, true);
      window.removeEventListener("pointerup", finishNativeScrollbarDrag, true);
      window.removeEventListener("mouseup", finishNativeScrollbarDrag, true);
      window.removeEventListener("pointercancel", finishNativeScrollbarDrag, true);
      window.removeEventListener("blur", finishNativeScrollbarDrag);
      scrollerCleanupRef.current?.();
      scrollerCleanupRef.current = null;
      finishNativeScrollbarDragRef.current = () => undefined;
    };
  }, [cancelAnchor, clearMarkerLayout]);

  React.useLayoutEffect(() => {
    if (markerLayout.current && markerLayout.current.itemCount !== items.length) clearMarkerLayout();
    if (
      typeof window === "undefined"
      || !followsLatestRef.current
      || markerLayout.current
      || items.length === 0
    ) return;
    const frame = requestTurnFollowLatestFrame(
      window.requestAnimationFrame.bind(window),
      () => followsLatestRef.current && !markerLayout.current,
      () => scrollToLatest("auto", false),
    );
    return () => window.cancelAnimationFrame(frame);
  }, [clearMarkerLayout, items.length, layoutRevision, scrollToLatest]);

  React.useLayoutEffect(() => {
    if (nativeScrollbarDragging) return;
    const release = nativeScrollbarReleaseRef.current;
    nativeScrollbarReleaseRef.current = null;
    const scroller = scrollerRef.current;
    if (!release || !scroller || release.scopeKey !== scopeKey || typeof window === "undefined") return;
    // 只补偿本次释放提交时追平的前插索引；后继布局或新的用户输入会取消这一帧。
    const inputEvents = ["wheel", "touchstart", "pointerdown", "keydown"] as const;
    let frame: number | null = null;
    const cleanup = () => {
      if (frame !== null) window.cancelAnimationFrame(frame);
      frame = null;
      for (const type of inputEvents) scroller.removeEventListener(type, cleanup, true);
    };
    for (const type of inputEvents) scroller.addEventListener(type, cleanup, { capture: true, passive: true });
    frame = window.requestAnimationFrame(() => {
      cleanup();
      if (
        scrollerRef.current !== scroller
        || virtualIndexRef.current?.scopeKey !== release.scopeKey
        || nativeScrollbarDragRef.current
        || followsLatestRef.current
        || anchorRef.current
      ) return;
      scroller.scrollTop = Math.min(release.scrollTop, Math.max(0, scroller.scrollHeight - scroller.clientHeight));
    });
    return cleanup;
  }, [anchorRef, firstItemIndex, layoutRevision, nativeScrollbarDragging, scopeKey]);

  React.useEffect(() => () => {
    if (viewStateTimerRef.current !== null) {
      if (typeof window !== "undefined") {
        window.clearTimeout(viewStateTimerRef.current);
      }
    }
  }, []);

  const loadOlderMessages = React.useCallback(async () => {
    // 消费本次上滚意图；前插后的列表布局回调不能延续为下一次读取。
    userRequestedOlderRef.current = false;
    if (
      olderRequestActiveRef.current
      || loadingOlderMessages
      || !hasOlderMessages
    ) return;
    olderRequestActiveRef.current = true;
    try {
      // startReached 在 Virtuoso 的滚动提交中触发；等当前 DOM 提交后再取可见行。
      await Promise.resolve();
      if (virtualIndexRef.current?.scopeKey !== scopeKey) return;
      await onLoadOlderMessages(() => {
        if (!nativeScrollbarDragRef.current && virtualIndexRef.current?.scopeKey === scopeKey) preserveViewport();
      });
    } finally {
      olderRequestActiveRef.current = false;
    }
  }, [hasOlderMessages, loadingOlderMessages, onLoadOlderMessages, preserveViewport, scopeKey]);
  loadOlderMessagesRef.current = loadOlderMessages;

  const loadNewerMessages = React.useCallback(async () => {
    userRequestedNewerRef.current = false;
    if (
      newerRequestActiveRef.current
      || loadingNewerMessages
      || !hasNewerMessages
    ) return;
    newerRequestActiveRef.current = true;
    try {
      await Promise.resolve();
      if (virtualIndexRef.current?.scopeKey !== scopeKey) return;
      followsLatestRef.current = false;
      await onLoadNewerMessages(() => {
        if (!nativeScrollbarDragRef.current && virtualIndexRef.current?.scopeKey === scopeKey) preserveViewport();
      });
    } finally {
      newerRequestActiveRef.current = false;
    }
  }, [hasNewerMessages, loadingNewerMessages, onLoadNewerMessages, preserveViewport, scopeKey]);
  loadNewerMessagesRef.current = loadNewerMessages;

  const handleStartReached = React.useCallback(() => {
    if (!userRequestedOlderRef.current || !userScrollingRef.current || anchorRef.current || (scrollerRef.current?.scrollTop ?? Infinity) > 2) return;
    void loadOlderMessages().catch((error: unknown) => {
      onViewStateRestoreStatus?.(t("chat.history.loadOlderFailed", errorMessage(error)));
    });
  }, [anchorRef, loadOlderMessages, onViewStateRestoreStatus]);

  const handleListHeightChanged = React.useCallback(() => {
    handleAnchorHeightChanged();
    const marker = markerLayout.current;
    if (marker) {
      if (marker.itemCount === viewportState.current.items.length && marker.row.isConnected
        && marker.row.getBoundingClientRect().height === marker.height) {
        marker.align();
        return;
      }
      clearMarkerLayout();
    }
    // Markdown 的延迟提交会独立改变列表高度，不能只在父层正文更新时跟随。
    if (followsLatestRef.current) scrollToLatest("auto", false);
  }, [clearMarkerLayout, handleAnchorHeightChanged, scrollToLatest]);

  return {
    bindScroller,
    firstItemIndex,
    viewportAnchored,
    captureTranscriptLayout,
    handleTranscriptClickCapture,
    handleAtBottomChange: setAtBottom,
    handleListHeightChanged,
    handleStartReached,
    navigateToTurn: navigateFromUser,
    locatedMessage,
    locatedTool,
    locatedItem,
    cancelMessageNavigation: closeMessageNavigation,
    watchDetailFailure,
    navigation,
    scheduleAnchorAlignment,
    scrollToLatest: scrollFromUser,
    showJumpToLatest: items.length > 0 && (hasNewerMessages || !atBottom),
    streamRef,
  };
}
