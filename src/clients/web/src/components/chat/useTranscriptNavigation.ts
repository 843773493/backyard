import { anchorContentPoint, captureReadingAnchor, findTranscriptNode, intersectsTranscriptViewport, revealNestedTranscriptNode, transcriptNodeAncestors } from "./transcriptGeometry";
import type { LoadAroundTurn, TurnNavigationTarget, TurnItemNavigation } from "../../api/session/sessionTurnHistory";
import { StaleTurnReferenceHttpError } from "../../api/session/sessionTurnHistory";
import { HttpRequestError } from "../../api/http";
import React from "react";
import type { VirtuosoHandle } from "react-virtuoso";
import { t } from "../../../../shared/core/i18n/index.js";
import { errorMessage } from "../../utils/errorMessage";
import { TranscriptVisibilityContext } from "./TranscriptViewContext";
import { revealProcessRow } from "./TranscriptProcessRows";
import { committedTranscriptAnchor, locatedItemNode, persistentTranscriptAnchor, readerAddress, resolveTranscriptNode, transcriptSlotUnavailable, type ChatTranscriptItem } from "./transcriptItems";
import type { TurnToolResultDTO, TurnMessageLocationDTO, TurnMessageReferenceDTO, ThreadItemLocationDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import { nodeKey, encodeNode, contextAnchorReference, readingAnchorAt, type ReadingAnchor, type DisclosureOverrides, type TranscriptNodeKey } from "../../state/timeline/transcriptNodes";

export interface TranscriptViewportPosition {
  reading_anchor: ReadingAnchor | null;
  follow_latest: boolean;
  disclosures?: DisclosureOverrides;
  processAnchors?: Readonly<Record<string, ReadingAnchor>>;
}
export function transcriptNodePosition(node_key: TranscriptNodeKey): TranscriptViewportPosition {
  return { follow_latest: false, reading_anchor: { node_key, content_position: { block: 0, offset_px: 0 }, viewport_offset_px: 0 } };
}
export type TranscriptViewportChangeReason = "scroll" | "navigation" | "layout" | "disclosure";
interface Navigation { scopeKey: string; turnId: string; phase: "loading" | "positioning" | "located" | "unavailable" | "error"; message: string; cause?: unknown }
interface AnchorTask {
  scopeKey: string; anchor: ReadingAnchor; controller: AbortController; restoring: boolean;
  loading: boolean; located: boolean; preservingViewport?: true;
  itemTarget?: string;
  messageTarget?: string;
  fallback?: ReadingAnchor | null;
  sourceLoaded?: boolean;
  requestedRow?: string;
}

/** 当前编辑器唯一阅读控制器；DOM 未挂载不代表业务来源不存在。 */
export function useTranscriptNavigation({ items, scopeKey, streamRef, scrollerRef, followsLatestRef,
  onLoadAroundTurn, onLoadLatestMessages, hasNewerMessages, historyLoading, viewState,
  onViewStateChange, onViewStateRestoreStatus, messageNavigation }: {
  items: readonly ChatTranscriptItem[]; scopeKey: string;
  streamRef: React.MutableRefObject<VirtuosoHandle | null>; scrollerRef: React.MutableRefObject<HTMLElement | null>;
  followsLatestRef: React.MutableRefObject<boolean>; onLoadAroundTurn: LoadAroundTurn; onLoadLatestMessages: () => Promise<void>;
  hasNewerMessages: boolean; historyLoading: boolean; viewState?: TranscriptViewportPosition | null;
  onViewStateChange?: (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void;
  onViewStateRestoreStatus?: (message: string) => void; messageNavigation?: TurnNavigationTarget;
}) {
  const visible = React.useContext(TranscriptVisibilityContext);
  const anchorRef = React.useRef<AnchorTask | null>(null);
  // 宿主抓快照时继续读取原坐标，不能把自动恢复的替代或失败现场写回。
  const retainedPosition = React.useRef<TranscriptViewportPosition>();
  const latestRequest = React.useRef<object>();
  const restoredScope = React.useRef<string>();
  const frame = React.useRef<number>();
  const handledMessage = React.useRef<TurnNavigationTarget>();
  const [viewportAnchored, setViewportAnchored] = React.useState(false);
  const [navigation, setNavigation] = React.useState<Navigation | null>(null);
  const [locatedMessage, setLocatedMessage] = React.useState<TurnMessageLocationDTO>();
  const [locatedTool, setLocatedTool] = React.useState<TurnToolResultDTO>();
  const [locatedItem, setLocatedItem] = React.useState<ThreadItemLocationDTO>();
  const current = React.useRef({items, scopeKey, visible, onViewStateChange, onViewStateRestoreStatus});
  current.current = {items, scopeKey, visible, onViewStateChange, onViewStateRestoreStatus};
  const canAlign = React.useCallback(() =>
    current.current.visible && globalThis.document?.visibilityState !== "hidden", []);
  const cancelAnchor = React.useCallback((clear = false) => {
    anchorRef.current?.controller.abort(); anchorRef.current = null;
    latestRequest.current = undefined;
    setViewportAnchored(false); setNavigation(null);
    if (clear) { setLocatedMessage(undefined); setLocatedTool(undefined); setLocatedItem(undefined); }
  }, []);
  // 先切换 owner，再向 Workbench 发布控制器；否则初次恢复会被稍后的初始化 effect 取消。
  React.useLayoutEffect(() => {
    cancelAnchor(true); followsLatestRef.current = true;
    retainedPosition.current = undefined;
    restoredScope.current = undefined; handledMessage.current = undefined;
    return () => cancelAnchor();
  }, [scopeKey, cancelAnchor, followsLatestRef]);
  const fail = React.useCallback((task: AnchorTask, cause: unknown) => {
    if (anchorRef.current !== task || current.current.scopeKey !== task.scopeKey) return;
    const source = task.anchor.node_key.source_ref;
    const staleTurn = source.kind === "turn" && cause instanceof StaleTurnReferenceHttpError
      && cause.detail.turn_ids.includes(source.id);
    // 同一个 409 也用于消息范围／版本失效，不能误导用户说仍在视口里的整轮已失效。
    const message = task.messageTarget && staleTurn ? t("chat.turnNavigation.staleMessage") : errorMessage(cause);
    const unavailable = staleTurn || source.kind === "item" && cause instanceof HttpRequestError && cause.status === 404
      && cause.context?.stage === "history_locate" && cause.context.error_type === "HistoryItemUnavailableError"
      && cause.context.target?.item_id === source.id;
    const context = source.kind === "context" ? contextAnchorReference(source.id) : undefined;
    const contextUnavailable = context && cause instanceof HttpRequestError && cause.status === 404
      && cause.context?.stage === "history_locate" && cause.context.error_type === "HistoryContextUnavailableError"
      && cause.context.target?.model_call_id === context.model_call_id && cause.context.target?.anchor === context.anchor;
    cancelAnchor();
    // 普通恢复确认不可用时保留当前有界初始窗口与原记录；不拉取最新、不扫描邻页。
    // 错误归本次导航，保留原异常供会话状态栏展示和复制。
    setNavigation({scopeKey: task.scopeKey, turnId: source.id, phase: task.restoring && (unavailable || contextUnavailable) ? "unavailable" : "error", message, cause});
  }, [cancelAnchor]);
  const scrollToLatest = React.useCallback((behavior: "auto" | "smooth" = "auto", rememberIntent = true, restoring = false) => {
    if (!rememberIntent && anchorRef.current) return;
    if (rememberIntent) cancelAnchor(true);
    followsLatestRef.current = true;
    const ticket = rememberIntent ? {} : undefined;
    if (ticket) latestRequest.current = ticket;
    const publish = () => {
      if (rememberIntent && !restoring && latestRequest.current === ticket && followsLatestRef.current && current.current.scopeKey === scopeKey) {
        retainedPosition.current = undefined;
        current.current.onViewStateChange?.({reading_anchor:null, follow_latest:true}, "navigation");
      }
    };
    if (hasNewerMessages && rememberIntent) {
      void onLoadLatestMessages().then(publish).catch(cause => {
        if (latestRequest.current === ticket && current.current.scopeKey === scopeKey) { followsLatestRef.current = false; current.current.onViewStateRestoreStatus?.(errorMessage(cause)); }
      });
    } else {
      // 末尾是当前滚动容器的边界，无须向虚拟列表排队定位并在测量后重放。
      const scroller = scrollerRef.current;
      if (scroller) {
        const top = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
        if (behavior === "smooth") scroller.scrollTo({top, behavior});
        else scroller.scrollTop = top;
      }
      publish();
    }
  }, [cancelAnchor, followsLatestRef, hasNewerMessages, onLoadLatestMessages, scopeKey, scrollerRef]);
  const align = React.useCallback(() => {
    const task = anchorRef.current, scroller = scrollerRef.current;
    if (!task || task.loading || !scroller || !canAlign() || task.scopeKey !== current.current.scopeKey) return;
    const rows = current.current.items;
    const exact = Boolean(task.itemTarget || task.messageTarget);
    let anchor = task.anchor;
    const mark = task.messageTarget ? [...scroller.querySelectorAll<HTMLElement>("mark[data-message-item-id]")]
      .find(element => element.dataset.messageItemId === task.messageTarget && element.getBoundingClientRect().height > 0) : undefined;
    let node = task.messageTarget ? mark && {element:mark, ancestor:false} : findTranscriptNode(scroller, anchor.node_key);
    let resolved = node && !node.ancestor && anchor.node_key.slot !== "status"
      ? undefined : resolveTranscriptNode(rows,anchor.node_key);
    if (!node && !resolved && anchor.node_key.source_ref.kind === "stream") {
      const committed = committedTranscriptAnchor(rows,anchor);
      if (committed) task.anchor = anchor = committed;
      else if (task.fallback) {
        task.anchor = anchor = task.fallback;
        current.current.onViewStateRestoreStatus?.(t("chat.process.positionLost"));
      }
      resolved = resolveTranscriptNode(rows,anchor.node_key);
      node = findTranscriptNode(scroller,anchor.node_key);
    }
    const source = anchor.node_key.source_ref;
    if (!task.messageTarget && resolved && encodeNode(resolved.node) !== encodeNode(anchor.node_key)) {
      anchor = readingAnchorAt(anchor,resolved.node);
      node = findTranscriptNode(scroller,anchor.node_key);
    }
    if (!node && !exact && source.kind === "turn" && anchor.node_key.slot === "header") {
      const user = nodeKey(source,"user");
      node = findTranscriptNode(scroller,user);
      if (node) anchor = readingAnchorAt(anchor,user);
    }
    if (node && "pending" in node && node.pending === "loading") {
      setNavigation(previous => previous?.phase === "positioning"
        ? {...previous,phase:"loading",message:t("chat.turnNavigation.loading")} : previous);
      return;
    }
    if (node && "pending" in node && node.pending) node = undefined;
    if ((!node || node.ancestor) && resolved && revealProcessRow(scroller, anchor.node_key)) return;
    if (!node || node.ancestor && exact) {
      setNavigation(previous => previous?.phase === "loading"
        ? {...previous,phase:"positioning",message:t("chat.turnNavigation.positioning")} : previous);
      if (!node && task.sourceLoaded && !resolved && transcriptSlotUnavailable(rows,anchor.node_key)) {
        const message = t("chat.process.positionLost");
        cancelAnchor();
        setNavigation({scopeKey:task.scopeKey,turnId:source.id,phase:task.restoring ? "unavailable" : "error",message});
      } else if (resolved) {
        const rowRequest = JSON.stringify([resolved.row.key,resolved.index]);
        if (task.requestedRow !== rowRequest) {
          task.requestedRow = rowRequest;
          streamRef.current?.scrollToIndex({ index:resolved.index, align:"start", behavior:"auto" });
        }
      }
      return;
    }
    if (node.ancestor) anchor = readingAnchorAt(anchor,JSON.parse(node.element.dataset.transcriptNode!));
    if (exact) revealNestedTranscriptNode(scroller,node.element);
    const point = anchorContentPoint(node.element, anchor.content_position);
    const delta = point - scroller.getBoundingClientRect().top - anchor.viewport_offset_px;
    const next = Math.max(0, Math.min(Math.max(0, scroller.scrollHeight-scroller.clientHeight), scroller.scrollTop+delta));
    if (Math.abs(next-scroller.scrollTop)>0.5) scroller.scrollTop=next;
    // 只在合法范围内移动；保留原阅读目标，虚拟列表尚未完成测量时不能把临时钳制写成新位置。
    // 同一几何下 next 不再变化，不触发额外滚动；后续真实尺寸改变仍按原内容点保位。
    if (task.located || !intersectsTranscriptViewport(scroller,node.element)) return;
    task.located=true;
    if (!task.restoring && !task.preservingViewport) {
      setNavigation({scopeKey:task.scopeKey, turnId:source.id,phase:"located",
        message:t(task.messageTarget ? "chat.turnNavigation.locatedMessage" : "chat.turnNavigation.locatedTurn")});
      if (!task.messageTarget) {
        retainedPosition.current = undefined;
        node.element.animate?.([{backgroundColor:"var(--bkyd-match-background)"},{backgroundColor:"transparent"}],{duration:1200});
        current.current.onViewStateChange?.({reading_anchor:anchor,follow_latest:false},"navigation");
      }
    }
  }, [canAlign, cancelAnchor, scrollerRef, streamRef]);
  const scheduleAnchorAlignment = React.useCallback(() => {
    if (!canAlign() || !anchorRef.current || frame.current !== undefined) return;
    frame.current=requestAnimationFrame(()=>{frame.current=undefined;align();});
  }, [align, canAlign]);
  const start = React.useCallback((anchor: ReadingAnchor, restoring: boolean, selection?: {turnId?:string;message?: TurnMessageReferenceDTO;tool?:TurnToolResultDTO;item?:TurnItemNavigation}) => {
    cancelAnchor(true); followsLatestRef.current=false; restoredScope.current=scopeKey;
    const task:AnchorTask={scopeKey,anchor:{...anchor},controller:new AbortController(),restoring,loading:false,located:false};
    if (restoring) retainedPosition.current = {reading_anchor:anchor,follow_latest:false};
    anchorRef.current=task; setViewportAnchored(true);
    const source=anchor.node_key.source_ref;
    const rows = current.current.items;
    task.itemTarget = !restoring ? selection?.item?.item_id ?? selection?.tool?.item_id : undefined;
    task.messageTarget = selection?.message?.item_id;
    const positionedKey = selection?.item ? locatedItemNode(rows,selection.item)
      : selection?.tool ? nodeKey(source,"tool_output") : anchor.node_key;
    if (!selection?.message && resolveTranscriptNode(rows,positionedKey)) {
      task.anchor.node_key = positionedKey;
      if (selection?.item && !restoring) setLocatedItem({...selection.item});
      if (selection?.tool && !restoring) setLocatedTool({...selection.tool});
      setNavigation({scopeKey,turnId:source.id,phase:"positioning",message:t("chat.turnNavigation.positioning")});
      scheduleAnchorAlignment(); return;
    }
    const address = readerAddress(task.anchor.node_key);
    if (!address) { fail(task,new Error(t("chat.process.positionLost"))); return; }
    task.loading=true;
    setNavigation({scopeKey,turnId:source.id,phase:"loading",message:t("chat.turnNavigation.loading")});
    void onLoadAroundTurn(selection?.turnId ?? address.turnId,task.controller.signal,selection?.message,selection?.tool?.item_id,
      selection?.message || selection?.tool ? undefined : address.item,address.executionId,address.context).then(result=>{
      if(task.controller.signal.aborted||anchorRef.current!==task||current.current.scopeKey!==scopeKey)return;
      task.loading=false;
      task.sourceLoaded=true;
      if (!restoring && result) {
        if ("semantic_kind" in result) {
          setLocatedItem(result);
          task.anchor.node_key = locatedItemNode(current.current.items,result);
        } else if ("reference" in result) setLocatedMessage(result);
        else {
          setLocatedTool(result);
          task.anchor.node_key = nodeKey(source,"tool_output");
        }
      } else if (!restoring && selection?.item) {
        setLocatedItem({...selection.item});
        task.anchor.node_key = locatedItemNode(current.current.items,selection.item);
      }
      setNavigation({scopeKey,turnId:source.id,phase:"positioning",message:t("chat.turnNavigation.positioning")});
      scheduleAnchorAlignment();
    },cause=>fail(task,cause));
  }, [cancelAnchor, fail, followsLatestRef, onLoadAroundTurn, scheduleAnchorAlignment, scopeKey, scrollerRef]);
  const navigateToTurn = React.useCallback((turnId:string,restoring=false,message?:TurnMessageReferenceDTO,tool?:TurnToolResultDTO,item?:TurnItemNavigation)=>{
    const source=item?.item_id??tool?.item_id;
    start({node_key:source?nodeKey({kind:"item",id:source}):nodeKey({kind:"turn",id:turnId},"header"),content_position:{block:0,offset_px:0},viewport_offset_px:0},restoring, message||tool||item?{turnId,message,tool,item}:undefined);
  }, [start]);
  const preserveViewport = React.useCallback((preferredRoot?: HTMLElement) => {
    const existing = anchorRef.current;
    if (followsLatestRef.current || existing && (!preferredRoot || !existing.preservingViewport)) return;
    const scroller = scrollerRef.current;
    if (!scroller) return;
    // 向上进入过程标题时，仍可见的旧过程内容优先于即将新增内容上方的标题。
    const preferred = preferredRoot && scroller.contains(preferredRoot) ? captureReadingAnchor(scroller, preferredRoot) : null;
    const anchor = preferred ?? (!existing ? captureReadingAnchor(scroller) : null);
    if (!anchor) return;
    existing?.controller.abort();
    const task:AnchorTask={scopeKey:current.current.scopeKey,anchor,controller:new AbortController(),restoring:true,loading:false,located:true,preservingViewport:true,
      fallback:persistentTranscriptAnchor(current.current.items,anchor,transcriptNodeAncestors(scroller,anchor.node_key))};
    anchorRef.current=task;setViewportAnchored(true);
  },[followsLatestRef,scrollerRef]);
  React.useLayoutEffect(scheduleAnchorAlignment,[items,navigation,visible,scheduleAnchorAlignment]);
  React.useLayoutEffect(()=>{
    const scroller=scrollerRef.current;
    if(!scroller||!visible||typeof ResizeObserver==="undefined")return;
    const observer=new ResizeObserver(scheduleAnchorAlignment);
    observer.observe(scroller);
    scroller.querySelectorAll<HTMLElement>(".chat-virtual-item").forEach(element=>observer.observe(element));
    const mutations=new MutationObserver(scheduleAnchorAlignment);
    mutations.observe(scroller,{childList:true,subtree:true,attributeFilter:["data-transcript-pending"]});
    return()=>{observer.disconnect();mutations.disconnect();};
  },[items,visible,scrollerRef,scheduleAnchorAlignment]);
  React.useEffect(() => {
    const task = anchorRef.current;
    if (!visible || !task) return;
    const page = globalThis.document;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const onVisibilityChange = () => {
      clearTimeout(timer);
      if (!canAlign() || anchorRef.current !== task) return;
      scheduleAnchorAlignment();
      if (task.located || task.loading || navigation?.phase === "loading") return;
      timer = setTimeout(() => {
        if (!canAlign() || task.located) return;
        const { source_ref, slot } = task.anchor.node_key;
        const diagnostic = new Error(JSON.stringify({
          intent: task.restoring ? "restore" : "reveal", source_ref, slot,
          stage: resolveTranscriptNode(current.current.items, task.anchor.node_key) ? "mount" : "projection",
        }));
        fail(task, new Error(t("chat.turnNavigation.positioningFailed"), { cause: diagnostic }));
      }, 5000);
    };
    // 浏览器后台可能暂停渲染帧，回到前台时用原目标重新测量。
    page?.addEventListener("visibilitychange", onVisibilityChange);
    onVisibilityChange();
    return () => {
      page?.removeEventListener("visibilitychange", onVisibilityChange);
      clearTimeout(timer);
    };
  }, [canAlign, fail, navigation, scheduleAnchorAlignment, viewportAnchored, visible]);
  React.useEffect(()=>{
    if(!messageNavigation||historyLoading||handledMessage.current===messageNavigation)return;
    handledMessage.current=messageNavigation;
    if("semantic_kind" in messageNavigation)navigateToTurn(messageNavigation.turn_id??"",false,undefined,undefined,messageNavigation);
    else if("item_id" in messageNavigation)navigateToTurn(messageNavigation.turn_id,false,undefined,messageNavigation);
    else if(messageNavigation.reference)navigateToTurn(messageNavigation.turn_id,false,messageNavigation.reference);
  },[historyLoading,messageNavigation,navigateToTurn]);
  React.useEffect(()=>{
    if(!viewState||historyLoading||restoredScope.current===scopeKey)return;
    restoredScope.current=scopeKey;
    if(viewState.follow_latest) {
      retainedPosition.current = viewState;
      scrollToLatest("auto", true, true);
    }
    else if(viewState.reading_anchor)start(viewState.reading_anchor,true);
  },[viewState,historyLoading,scopeKey,scrollToLatest,start]);
  React.useEffect(()=>()=>{anchorRef.current?.controller.abort();if(frame.current!==undefined)cancelAnimationFrame(frame.current);},[]);
  const closeMessageNavigation = React.useCallback(() => {
    setLocatedMessage(undefined); setLocatedTool(undefined); setLocatedItem(undefined);
    // 点击捕获阶段已为折叠取得阅读锚点；结束显式定位不能顺带取消这次布局保位。
    if (!anchorRef.current?.preservingViewport) cancelAnchor();
  }, [cancelAnchor]);
  const watchDetailFailure = React.useCallback((keys: TranscriptNodeKey[]) => {
    const task = anchorRef.current;
    if (task && !task.located && keys.some(key => encodeNode(task.anchor.node_key) === encodeNode(key)))
      return (cause: unknown) => fail(task,cause);
  }, [fail]);
  return {anchorRef,retainedPosition,viewportAnchored,cancelAnchor,navigateToTurn,navigateToAnchor:start,preserveViewport,alignAnchor:align,scheduleAnchorAlignment,
    handleAnchorHeightChanged:scheduleAnchorAlignment,scrollToLatest,closeMessageNavigation,watchDetailFailure,
    locatedMessage,locatedTool,locatedItem,navigation:navigation?.scopeKey===scopeKey&&(!anchorRef.current?.restoring||navigation.phase==="error"||navigation.phase==="unavailable")?navigation:null};
}
