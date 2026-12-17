import React from "react";
import type { ThreadSystemNotice } from "../../state/threadStatus";
import type { TranscriptViewportPosition, TranscriptViewportChangeReason } from "./useTranscriptNavigation";
import type { DisclosureOverrides, TranscriptNodeKey } from "../../state/timeline/transcriptNodes";
import { disclosureKey } from "../../state/timeline/transcriptNodes";

/** Workbench 编辑器的可见性；只控制本地阅读 UI 的后台开销。 */
export const TranscriptVisibilityContext = React.createContext(true);

/** 当前 Thread 编辑器接收历史过程提示，实时和缓存 Transcript 使用同一个入口。 */
export const OpenHistoricalNoticeContext = React.createContext<((notice: ThreadSystemNotice) => void) | null>(null);

/** 虚线插入前交由当前编辑器记录位置，DOM 提交后同步恢复。 */
export const TranscriptInsertionContext = React.createContext<
  ((row: HTMLElement) => (() => void) | undefined) | null
>(null);

export interface TranscriptView {
  disclosures: DisclosureOverrides;
  setDisclosure: (key: string, value: boolean, defaultValue: boolean) => void;
}
export const TranscriptViewContext = React.createContext<TranscriptView | null>(null);

/** 三层开关只写入编辑器的同一展示态 owner，不在各行复制 open 状态。 */
export function useTranscriptDisclosure(key: TranscriptNodeKey, defaultValue = false, phase?: "live" | "settled") {
  const view = React.useContext(TranscriptViewContext);
  if (!view) throw new Error("transcript 缺少展示态 owner");
  const id = disclosureKey(key, phase);
  const open = view.disclosures[id] ?? defaultValue;
  const setDisclosure = view.setDisclosure;
  const setOpen = React.useCallback((value: boolean) => setDisclosure(id, value, defaultValue), [setDisclosure, id, defaultValue]);
  return [open, setOpen] as const;
}

/** 当前编辑器的单一展示态 owner；预览也复用此入口，但不写持久默认位置。 */
export function useTranscriptView(scope: string, initialDisclosures?: DisclosureOverrides,
  onViewStateChange?: (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void,
  capture?: () => TranscriptViewportPosition | undefined) {
  const [disclosureState, setDisclosureState] = React.useState({scope, values: initialDisclosures ?? {}});
  const lastPosition = React.useRef<TranscriptViewportPosition>({reading_anchor: null, follow_latest: true});
  const disclosures = disclosureState.scope === scope ? disclosureState.values : initialDisclosures ?? {};
  const valuesRef = React.useRef(disclosures);
  valuesRef.current = disclosures;
  React.useLayoutEffect(() => {
    lastPosition.current = {reading_anchor: null, follow_latest: true};
    setDisclosureState(previous => previous.scope === scope ? previous : {scope, values: initialDisclosures ?? {}});
  }, [scope, initialDisclosures]);
  const publishPosition = React.useCallback((position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => {
    lastPosition.current = position;
    onViewStateChange?.({...position, disclosures: valuesRef.current}, reason);
  }, [onViewStateChange]);
  const setDisclosure = React.useCallback((key: string, value: boolean, defaultValue: boolean) => {
    if ((valuesRef.current[key] ?? defaultValue) === value) return;
    const next = {...valuesRef.current};
    if (value === defaultValue) delete next[key]; else next[key] = value;
    valuesRef.current = next;
    setDisclosureState({scope, values: next});
    onViewStateChange?.({...capture?.() ?? lastPosition.current, disclosures: next}, "disclosure");
  }, [scope, onViewStateChange, capture]);
  const transcriptView = React.useMemo(() => ({disclosures, setDisclosure}), [disclosures, setDisclosure]);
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
