import React from "react";
import type { ThreadSystemNotice } from "../../state/threadStatus";
import type { TranscriptViewportPosition, TranscriptViewportChangeReason } from "./useTranscriptNavigation";
import type { DisclosureOverrides, ReadingAnchor, TranscriptNodeKey } from "../../state/timeline/transcriptNodes";
import { modelToolAssociationKey } from "../../state/timeline/responseItems";
import { disclosureKey } from "../../state/timeline/transcriptNodes";

/** Workbench 编辑器的可见性；只控制本地阅读 UI 的后台开销。 */
export const TranscriptVisibilityContext = React.createContext(true);
export const TranscriptControlContext = React.createContext<import("../../types/backend").ThreadExecutionControlDTO | null>(null);
export const TranscriptProcessRetentionContext = React.createContext<
  ((key: string, open: boolean, reading?: () => ReadonlySet<string>) => { dispose(): void; readingChanged(): void }) | null
>(null);

/** 当前 Thread 编辑器接收历史过程提示，实时和缓存 Transcript 使用同一个入口。 */
export const OpenHistoricalNoticeContext = React.createContext<((notice: ThreadSystemNotice) => void) | null>(null);

/** 提交前由编辑器记录位置，DOM 提交后同步恢复。 */
export type CaptureTranscriptLayout = (row: HTMLElement, reason: "leading-context" | "content-resize") => (() => void) | undefined;
export const TranscriptLayoutContext = React.createContext<CaptureTranscriptLayout | null>(null);

export interface TranscriptView {
  disclosures: DisclosureOverrides;
  setDisclosure: (key: string, value: boolean, defaultValue?: boolean) => void;
  readProcessAnchor: (key: string) => ReadingAnchor | undefined;
  rememberProcessAnchor: (key: string, anchor: ReadingAnchor) => void;
  restoreProcessAnchor?: (anchor: ReadingAnchor) => void;
}
export const TranscriptViewContext = React.createContext<TranscriptView | null>(null);

/** 三层开关只写入编辑器的同一展示态 owner，不在各行复制 open 状态。 */
export function useTranscriptDisclosure(key: TranscriptNodeKey | string, defaultValue = false, phase?: "live" | "settled",
  rememberChoice = false) {
  const view = React.useContext(TranscriptViewContext);
  if (!view) throw new Error("transcript 缺少展示态 owner");
  const id = typeof key === "string" ? key : disclosureKey(key, phase);
  const open = view.disclosures[id] ?? defaultValue;
  const setDisclosure = view.setDisclosure;
  // 动态默认值会变，手动选回当前默认值也要记住。
  const storedDefault = rememberChoice ? undefined : defaultValue;
  const setOpen = React.useCallback((value: boolean) => setDisclosure(id, value, storedDefault), [setDisclosure, id, storedDefault]);
  return [open, setOpen] as const;
}

/** 流式声明和图提交的 Item 可不同。只交接同一次调用的展开状态，定位仍用原 Item。 */
export function useActivityDisclosure(key: TranscriptNodeKey, first?: Parameters<typeof modelToolAssociationKey>[0]) {
  const call = first && (key.slot !== "group" || !first.source.activity_group_item_id
    || first.source.activity_group_item_id === first.source.item_id) ? modelToolAssociationKey(first) : undefined;
  return useTranscriptDisclosure(call ? JSON.stringify([call, key.slot]) : key);
}

/** 当前编辑器的单一展示态 owner；预览也复用此入口，但不写持久默认位置。 */
export function useTranscriptView(scope: string, initialDisclosures?: DisclosureOverrides,
  onViewStateChange?: (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void,
  capture?: () => TranscriptViewportPosition | undefined,
  initialProcessAnchors?: TranscriptViewportPosition["processAnchors"], restoreProcessAnchor?: TranscriptView["restoreProcessAnchor"]) {
  const [disclosureState, setDisclosureState] = React.useState({scope, values: initialDisclosures ?? {}});
  const lastPosition = React.useRef<TranscriptViewportPosition>({reading_anchor: null, follow_latest: true});
  const disclosures = disclosureState.scope === scope ? disclosureState.values : initialDisclosures ?? {};
  const valuesRef = React.useRef(disclosures);
  const processAnchors = React.useRef(new Map(Object.entries(initialProcessAnchors ?? {})));
  valuesRef.current = disclosures;
  React.useLayoutEffect(() => {
    lastPosition.current = {reading_anchor: null, follow_latest: true};
    setDisclosureState(previous => previous.scope === scope ? previous : {scope, values: initialDisclosures ?? {}});
  }, [scope, initialDisclosures]);
  React.useLayoutEffect(() => {
    processAnchors.current = new Map(Object.entries(initialProcessAnchors ?? {}));
  }, [scope, initialProcessAnchors]);
  const readProcessAnchor = React.useCallback((key: string) => processAnchors.current.get(key), []);
  const rememberProcessAnchor = React.useCallback((key: string, anchor: ReadingAnchor) => {
    const anchors = processAnchors.current;
    anchors.delete(key);
    anchors.set(key, anchor);
    if (anchors.size > 64) anchors.delete(anchors.keys().next().value!);
  }, []);
  const publishPosition = React.useCallback((position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => {
    lastPosition.current = position;
    onViewStateChange?.({...position, disclosures: valuesRef.current, processAnchors: Object.fromEntries(processAnchors.current)}, reason);
  }, [onViewStateChange]);
  const setDisclosure = React.useCallback((key: string, value: boolean, defaultValue?: boolean) => {
    if ((valuesRef.current[key] ?? defaultValue) === value) return;
    const next = {...valuesRef.current};
    if (value === defaultValue) delete next[key]; else next[key] = value;
    valuesRef.current = next;
    setDisclosureState({scope, values: next});
    publishPosition(capture?.() ?? lastPosition.current, "disclosure");
  }, [scope, publishPosition, capture]);
  const transcriptView = React.useMemo(() => ({disclosures, setDisclosure, readProcessAnchor, rememberProcessAnchor, restoreProcessAnchor}),
    [disclosures, setDisclosure, readProcessAnchor, rememberProcessAnchor, restoreProcessAnchor]);
  return {transcriptView, publishPosition};
}

/** 只从本次被隐藏的子树收回焦点；Composer 或其它编辑器的焦点保持原位。 */
export function useDisclosureFocus(open: boolean) {
  const root = React.useRef<HTMLElement | null>(null);
  const header = React.useRef<HTMLButtonElement | null>(null);
  const previous = React.useRef(open);
  const tree = root.current?.getRootNode() as Document | ShadowRoot | undefined;
  const focused = tree?.activeElement;
  const restore = previous.current && !open && !!focused && focused !== header.current && root.current?.contains(focused);
  React.useLayoutEffect(() => {
    previous.current = open;
    if (restore) header.current?.focus({preventScroll: true});
  }, [open, restore]);
  return {root, header};
}
