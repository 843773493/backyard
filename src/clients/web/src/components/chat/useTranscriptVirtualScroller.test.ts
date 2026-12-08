import { nodeKey, encodeNode, responseNode, contextNode } from "../../state/timeline/transcriptNodes";
import { findTranscriptNode } from "./transcriptGeometry";
import { TranscriptVisibilityContext } from "./TranscriptViewContext";
import { HttpRequestError } from "../../api/http";
import { errorDiagnostic } from "../../utils/errorMessage";
import type { TranscriptViewportPosition } from "./useTranscriptNavigation";
import { afterEach, describe, expect, mock, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import type { VirtuosoHandle } from "react-virtuoso";
import { setLocaleResources } from "../../../../shared/core/i18n/index.js";
import english from "../../../../shared/core/i18n/messages/en.json";
import chinese from "../../../../shared/core/i18n/messages/zh-cn.json";
import type { ConversationView } from "../../types/frontend";
import type { ChatTranscriptItem } from "./transcriptItems";
import type { ThreadItemLocationDTO } from "../../types/protocol_generated/boxteam/workspace/v2/public";
import type { LoadAroundTurn } from "../../api/session/sessionTurnHistory";
import { restoreGlobalDescriptor } from "../../tests/testGlobals";
import {
  requestTurnFollowLatestFrame,
  useTranscriptVirtualScroller,
  type TranscriptViewportController,
} from "./useTranscriptVirtualScroller";

const windowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");
const documentDescriptor = Object.getOwnPropertyDescriptor(globalThis, "document");
const elementDescriptor = Object.getOwnPropertyDescriptor(globalThis, "HTMLElement");
const mutationDescriptor = Object.getOwnPropertyDescriptor(globalThis, "MutationObserver");
const rafDescriptor = Object.getOwnPropertyDescriptor(globalThis, "requestAnimationFrame");
const cancelRafDescriptor = Object.getOwnPropertyDescriptor(globalThis, "cancelAnimationFrame");
const observerDescriptor = Object.getOwnPropertyDescriptor(globalThis, "ResizeObserver");
let mounted: ReactTestRenderer | null = null;

afterEach(() => {
  if (mounted) act(() => mounted?.unmount());
  mounted = null;
  restoreGlobalDescriptor("window", windowDescriptor);
  restoreGlobalDescriptor("document", documentDescriptor);
  restoreGlobalDescriptor("HTMLElement", elementDescriptor);
  restoreGlobalDescriptor("ResizeObserver", observerDescriptor);
  restoreGlobalDescriptor("MutationObserver", mutationDescriptor);
  restoreGlobalDescriptor("requestAnimationFrame", rafDescriptor);
  restoreGlobalDescriptor("cancelAnimationFrame", cancelRafDescriptor);
  setLocaleResources("zh-cn", chinese);
});

setLocaleResources("zh-cn", chinese);

function turn(id: string, ordinal: number, pending = false): Extract<ChatTranscriptItem, { kind: "turn" }> {
  return { kind: "turn", key: id, conversation: {
    conversationId: id, sessionId: "session", userMessage: null, events: [], jobId: id, source: "turn",
    turnId: id, turnOrdinal: ordinal, displayMode: "history", pending, status: "done",
  } satisfies ConversationView };
}

function deferred() {
  let resolve!: () => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<void>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function navigationHarness(initial: ChatTranscriptItem[], loader: LoadAroundTurn = async () => {}, mountOnScroll = true,
  messageTarget?: { dataset: { messageItemId?: string; toolResultItemId?: string; chatItemId?: string; responseSources?: string }; animate: HTMLElement["animate"]; scrollIntoView: (options: ScrollIntoViewOptions) => void; getBoundingClientRect: () => { top: number; bottom: number }; closest?: () => HTMLElement | null },
  historyLoaders: { hasOlderMessages?: boolean; hasNewerMessages?: boolean; loadOlderMessages?: () => Promise<void>; loadNewerMessages?: () => Promise<void>; loadLatestMessages?: () => Promise<void>; restoredPosition?: TranscriptViewportPosition } = {}) {
  let items = initial;
  let scopeKey = "workspace/session/thread";
  let viewState: TranscriptViewportPosition | null = null;
  let visible = true;
  let current!: ReturnType<typeof useTranscriptVirtualScroller>;
  let viewport: TranscriptViewportController | undefined;
  let restoredPosition = historyLoaders.restoredPosition;
  const onViewportReady = (controller: TranscriptViewportController | undefined) => {
    viewport = controller;
    if (controller && restoredPosition) {
      const position = restoredPosition; restoredPosition = undefined;
      controller.navigate(position, true);
    }
  };
  let nextFrame = 0;
  const frames = new Map<number, FrameRequestCallback>();
  const heights = new Map(initial.map((item) => [item.key, 150]));
  const scrolls: Array<{ index: number | "LAST"; align?: string; behavior?: string; offset?: number }> = [];
  const positions: TranscriptViewportPosition[] = [];
  const statuses: string[] = [];
  const turnAnimation = mock(() => ({} as Animation));
  const resizeCallbacks = new Set<() => void>();
  let measuredNodes: HTMLElement[] | undefined;
  const windowListeners = new Map<string, (event: { type: string; button: number; buttons: number; clientX: number; clientY: number; target: Scroller }) => void>();
  class Scroller {
    scrollTop = 0;
    clientHeight = 200;
    mountedId: string | null = null;
    parentElement: Scroller | null = null;
    onwheel: unknown;
    ontouchstart: (() => void) | null = null;
    onkeydown: ((event: { key: string; defaultPrevented: boolean }) => void) | null = null;
    onscroll: (() => void) | null = null;
    listeners = new Map<string, Set<(event: { deltaY: number }) => void>>();
    get scrollHeight() { return items.reduce((sum, item) => sum + (heights.get(item.key) ?? 150), 0); }
    addEventListener(name: string, callback: (event: { deltaY: number }) => void) {
      const listeners = this.listeners.get(name) ?? new Set();
      listeners.add(callback);
      this.listeners.set(name, listeners);
    }
    removeEventListener(name: string, callback: (event: { deltaY: number }) => void) { this.listeners.get(name)?.delete(callback); }
    getBoundingClientRect() { return { top: 0, bottom: this.clientHeight, right: 800, left: 0 }; }
    querySelectorAll(selector: string): HTMLElement[] {
      if (selector === "mark[data-message-item-id]") return measuredNodes?.filter(node => node.dataset.messageItemId) ?? [];
      if (measuredNodes) return measuredNodes.filter(node => node.dataset.transcriptNode);
      const itemIndex = items.findIndex((item) => item.key === this.mountedId);
      if (itemIndex < 0) return [];
      return [{ dataset: {transcriptNode: encodeNode(nodeKey({kind:"turn",id:this.mountedId!},"header"))}, animate: turnAnimation, getAttribute: () => null, querySelectorAll: () => [], getBoundingClientRect: () => {
        const top = items.slice(0, itemIndex).reduce((sum, item) => sum + (heights.get(item.key) ?? 150), 0) - this.scrollTop;
        return { top, bottom: top + (heights.get(items[itemIndex].key) ?? 150), height: heights.get(items[itemIndex].key) ?? 150 };
      } } as unknown as HTMLElement];
    }
  }
  const scroller = new Scroller();
  const childButton = new Scroller();
  const childIcon = new Scroller();
  childButton.parentElement = scroller;
  childIcon.parentElement = childButton;
  Object.defineProperty(globalThis, "HTMLElement", { configurable: true, value: Scroller });
  Object.defineProperty(globalThis, "ResizeObserver", { configurable: true, value: class {
    constructor(private readonly callback: () => void) {}
    observe() { resizeCallbacks.add(this.callback); }
    disconnect() { resizeCallbacks.delete(this.callback); }
  } });
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    addEventListener(name: string, callback: (event: { type: string; button: number; buttons: number; clientX: number; clientY: number; target: Scroller }) => void) { windowListeners.set(name, callback); },
    removeEventListener(name: string) { windowListeners.delete(name); },
    requestAnimationFrame(callback: FrameRequestCallback) { const id = ++nextFrame; frames.set(id, callback); return id; },
    cancelAnimationFrame(id: number) { frames.delete(id); },
    setTimeout: globalThis.setTimeout.bind(globalThis), clearTimeout: globalThis.clearTimeout.bind(globalThis),
  } });
  Object.defineProperty(globalThis,"MutationObserver",{configurable:true,value:class {observe(){} disconnect(){}}});
  Object.defineProperty(globalThis,"requestAnimationFrame",{configurable:true,value:window.requestAnimationFrame});
  Object.defineProperty(globalThis,"cancelAnimationFrame",{configurable:true,value:window.cancelAnimationFrame});
  function Harness() {
    current = useTranscriptVirtualScroller({
      items, scopeKey, onLoadAroundTurn: loader, onLoadNewerMessages: historyLoaders.loadNewerMessages ?? (async () => {}),
      onLoadLatestMessages: historyLoaders.loadLatestMessages ?? (async () => {}),
      onLoadOlderMessages: historyLoaders.loadOlderMessages ?? (async () => {}),
      hasNewerMessages: historyLoaders.hasNewerMessages ?? false, hasOlderMessages: historyLoaders.hasOlderMessages ?? false,
      loadingNewerMessages: false, loadingOlderMessages: false,
      historyLoading: false, viewState, onViewStateChange: (position) => positions.push(position),
      onViewStateRestoreStatus: (message) => statuses.push(message),
      onViewportReady,
    });
    current.streamRef.current = { scrollToIndex: (location: { index: number | "LAST"; align?: string }) => {
      scrolls.push(location);
      const index = location.index === "LAST" ? items.length - 1 : location.index;
      if (mountOnScroll) scroller.mountedId = items[index]?.key ?? null;
      const top = items.slice(0, index).reduce((sum, item) => sum + (heights.get(item.key) ?? 150), 0);
      scroller.scrollTop = location.align === "end" ? Math.max(0, scroller.scrollHeight - scroller.clientHeight) : top;
    } } as unknown as VirtuosoHandle;
    return null;
  }
  const render = () => React.createElement(TranscriptVisibilityContext.Provider, {value: visible}, React.createElement(Harness));
  act(() => { mounted = create(render()); });
  act(() => current.bindScroller(scroller as unknown as HTMLElement));
  const dispatchScrollbarEvent = (type: string, target: Scroller, buttons: number) => act(() => {
    windowListeners.get(type)?.({ type, button: 0, buttons, clientX: 798, clientY: 100, target });
  });
  const flush = () => {
    act(() => { const queued = [...frames.values()]; frames.clear(); for (const callback of queued) callback(16); });
  };
  const settle = () => {
    flush(); act(() => current.scheduleAnchorAlignment()); flush();
    // 模拟 Virtuoso 在滚动／布局完成后发布的实际到底状态。
    act(() => current.handleAtBottomChange(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 4));
  };
  return {
    state: () => current, viewport: () => viewport!, scroller, scrolls, positions, statuses, heights, settle, flush, turnAnimation,
    setNodes(nodes: HTMLElement[]) { measuredNodes = nodes; },
    setVisible(value: boolean) {
      visible = value;
      act(() => mounted!.update(render()));
    },
    update(nextItems = items, nextScopeKey = scopeKey) {
      items = nextItems; scopeKey = nextScopeKey;
      act(() => mounted!.update(render()));
    },
    restore(position: NonNullable<typeof viewState>) {
      viewState = position;
      act(() => mounted!.update(render()));
    },
    resize: () => { act(() => { for (const callback of resizeCallbacks) callback(); }); settle(); },
    toggleTurn(id: string) {
      scroller.mountedId = id;
      const heading = Object.assign(new Scroller(), {
        isConnected: true,
        closest: (selector: string) => selector === "button[aria-expanded], summary" ? heading : scroller.querySelectorAll("[data-transcript-node]")[0],
        getBoundingClientRect: () => {
          const bounds = scroller.querySelectorAll("[data-transcript-node]")[0].getBoundingClientRect();
          return { ...scroller.getBoundingClientRect(), top: bounds.top + 20, bottom: bounds.top + 44 };
        },
      });
      act(() => current.handleTranscriptClickCapture({ target: heading } as unknown as React.MouseEvent<HTMLElement>));
      return heading;
    },
    scrollbarDown: () => dispatchScrollbarEvent("pointerdown", scroller, 1),
    scrollbarUp: () => dispatchScrollbarEvent("pointerup", scroller, 0),
    scrollbarMouseDown: () => dispatchScrollbarEvent("mousedown", scroller, 1),
    scrollbarMouseUp: () => dispatchScrollbarEvent("mouseup", scroller, 0),
    childInput: (type: "pointerdown" | "mousedown" | "pointermove" | "mousemove", target: "button" | "icon") =>
      dispatchScrollbarEvent(type, target === "button" ? childButton : childIcon, 1),
    userScroll(top: number, input?: "wheel" | "keydown" | "touchstart") {
      act(() => {
        if (input === "wheel") for (const listener of [...scroller.listeners.get(input) ?? []]) listener({ deltaY: -10 });
        if(input === "keydown") scroller.onkeydown?.({key:"PageDown",defaultPrevented:false});
        if(input === "touchstart") scroller.ontouchstart?.();
        scroller.scrollTop = top;
        scroller.onscroll?.();
        current.handleAtBottomChange(scroller.scrollHeight - scroller.clientHeight - top <= 4);
      });
    },
  };
}


function position(id: string, offset = 0): TranscriptViewportPosition {
  return {reading_anchor:{node_key:nodeKey({kind:"turn",id},"header"),
    content_position:{block:0,offset_px:offset},viewport_offset_px:0},follow_latest:false};
}

describe("语义节点导航与虚拟列表", () => {
  test("同一 Item 的折叠祖先按 slot 区分，不命中兄弟部位或同名其它来源", () => {
    const body = nodeKey({kind:"item",id:"shared"}, "body");
    const summary = nodeKey({kind:"item",id:"shared"}, "summary");
    const header = (key: typeof body) => ({dataset:{transcriptNode:encodeNode({...key,slot:`${key.slot}:header`}),
      transcriptMembers:JSON.stringify([key])},getAttribute:()=>"false",
      getBoundingClientRect:()=>({height:20})}) as unknown as HTMLElement;
    const first = header(body), second = header(summary);
    const scroller = {querySelectorAll:()=>[first,second]} as unknown as HTMLElement;
    expect(findTranscriptNode(scroller,body)).toEqual({element:first,ancestor:true});
    expect(findTranscriptNode(scroller,summary)).toEqual({element:second,ancestor:true});
    expect(findTranscriptNode(scroller,nodeKey({kind:"item",id:"shared"},"missing"))).toBeUndefined();
    expect(findTranscriptNode(scroller,nodeKey({kind:"item",id:"other"}))).toBeUndefined();
    expect(findTranscriptNode(scroller,nodeKey({kind:"context",id:"shared"}))).toBeUndefined();
  });

  test("上下文和临时流节点的祖先也核对真实过程及 producer 坐标", () => {
    const context = nodeKey({kind:"context",id:"shared",process:{kind:"execution",id:"exec-1"}});
    const stream = nodeKey({kind:"stream",id:"temporary",model:"model-1",block:0,part_kind:"text"});
    const element = {dataset:{transcriptNode:encodeNode(nodeKey({kind:"execution",id:"exec-1"},"header")),
      transcriptMembers:JSON.stringify([context,stream])},getAttribute:()=>"false",
      getBoundingClientRect:()=>({height:20})} as unknown as HTMLElement;
    const scroller = {querySelectorAll:()=>[element]} as unknown as HTMLElement;
    expect(findTranscriptNode(scroller,context)?.element).toBe(element);
    expect(findTranscriptNode(scroller,stream)?.element).toBe(element);
    expect(findTranscriptNode(scroller,nodeKey({kind:"context",id:"shared",process:{kind:"turn",id:"exec-1"}}))).toBeUndefined();
    expect(findTranscriptNode(scroller,nodeKey({kind:"stream",id:"temporary",model:"model-2",block:0,part_kind:"text"}))).toBeUndefined();
  });

  test.each([true,false])("流式正文结算 final 只按唯一真实 producer 和 block 保位，匹配=%s", sameProducer => {
    const item = turn("one",1);
    const stream = {id:"temporary",kind:"text" as const,projection:"detail" as const,source:{message_sequence:1,model_call_id:"model-1",content_block_index:0}};
    item.conversation.responseItems = [stream];
    const h = navigationHarness([item,turn("two",2),turn("three",3)]);
    const streamKey = responseNode(stream);
    const element = (key: typeof streamKey, parent?: typeof streamKey, top = 30) => ({dataset:{transcriptNode:encodeNode(key),
      ...(parent ? {transcriptParent:encodeNode(parent)} : {})},getAttribute:()=>null,querySelectorAll:()=>[],
      getBoundingClientRect:()=>({top:top-h.scroller.scrollTop,bottom:top+50-h.scroller.scrollTop,height:50})}) as unknown as HTMLElement;
    const process = nodeKey({kind:"turn",id:"one"},"header");
    h.setNodes([element(process),element(streamKey,process)]);
    h.userScroll(30,"wheel");
    h.toggleTurn("one");
    const canonical = {...stream,id:"canonical",kind:"final_text" as const,
      source:{...stream.source,item_id:"final-item",model_call_id:sameProducer ? "model-1" : "model-2"}};
    h.setNodes([element(process),element(responseNode(canonical),undefined,70)]);
    h.update([{...item,conversation:{...item.conversation,responseItems:[canonical]}},turn("two",2),turn("three",3)]);
    h.settle();
    // 对 final 正文后续增高继续保位，无法关联则只落到过程标题并明确告知。
    expect(h.statuses).toHaveLength(sameProducer ? 0 : 1);
    if (!sameProducer) expect(h.statuses[0]).toContain("位置");
    expect(h.scroller.scrollTop).toBe(sameProducer ? 70 : 30);
    act(() => h.viewport().cancel());
  });
  test("Workbench 首次取得控制器时恢复的位置不被挂载初始化或定位超时取消", async () => {
    const h = navigationHarness([turn("one",1),turn("two",2),turn("three",3)], undefined, true, undefined,
      {restoredPosition:position("two",35)});
    h.settle();
    expect(h.scroller.scrollTop).toBe(185);
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 5100)); });
    expect(h.state().navigation).toBeNull();
    expect(h.state().viewportAnchored).toBe(true);
    expect(h.viewport().capture()?.follow_latest ?? false).toBe(false);
    expect(h.positions).toEqual([]);
  }, 10000);
  test("已排队的跟尾不覆盖新的阅读意图", () => {
    let follow = true; let calls = 0; let callback!: FrameRequestCallback;
    requestTurnFollowLatestFrame(cb => {callback=cb; return 1;},()=>follow,()=>calls++);
    follow=false; callback(0); expect(calls).toBe(0);
  });
  test("正文和视口尺寸改变时由实际容器跟尾，不排队虚拟定位", () => {
    const items = [turn("one", 1), turn("two", 2), turn("three", 3)];
    const h = navigationHarness(items);
    h.settle();
    expect(h.scroller.scrollTop).toBe(250);
    h.heights.set("three", 250);
    act(() => h.state().handleListHeightChanged());
    expect(h.scroller.scrollTop).toBe(350);
    h.scroller.clientHeight = 250;
    h.resize();
    expect(h.scroller.scrollTop).toBe(300);
    h.userScroll(100, "wheel");
    h.scroller.clientHeight = 300;
    h.resize();
    expect(h.scroller.scrollTop).toBe(100);
    expect(h.scrolls).toEqual([]);
  });
  test("阅读上文时前插保持已有阅读节点，不强行对齐新的用户气泡", () => {
    const h = navigationHarness([turn("one", 1), turn("two", 2), turn("three", 3)]);
    h.settle();
    h.userScroll(40, "wheel");
    let olderTop = 55;
    let bubbleTop = 150;
    const makeNode = (id: string, position: () => number) => ({
      dataset: {transcriptNode: encodeNode(nodeKey({kind:"turn",id},"header"))},
      getBoundingClientRect() {
        const top = position() - h.scroller.scrollTop;
        return {top, bottom: top + 50, height: 50};
      },
      querySelectorAll: () => [],
    }) as unknown as HTMLElement;
    const older = makeNode("one", () => olderTop);
    const bubble = makeNode("two", () => bubbleTop);
    h.setNodes([older, bubble]);
    Object.assign(h.scroller, {contains: (element: HTMLElement) => element === older || element === bubble});
    const row = {
      isConnected: true,
      closest: () => h.scroller,
      querySelector: () => bubble,
      getBoundingClientRect: () => ({height: 166}),
    } as unknown as HTMLElement;
    const before = older.getBoundingClientRect().top;
    const restore = h.state().captureContextInsertion(row);
    expect(restore).toBeDefined();
    // 列表布局补齐 8px，虚线仅在气泡上方另占 16px。
    olderTop += 8;
    bubbleTop += 24;
    restore?.();
    act(() => h.state().handleListHeightChanged());
    expect(older.getBoundingClientRect().top).toBe(before);
    expect(h.scroller.scrollTop).toBe(48);
    expect(h.scrolls).toEqual([]);
  });
  test("手动展开不改变跟随意图，返回同一 owner 仍恢复其阅读记录", () => {
    const items = [turn("one",1),turn("two",2),turn("three",3)];
    const h = navigationHarness(items);
    h.toggleTurn("three");
    expect(h.viewport().capture()?.follow_latest).toBe(true);
    h.restore(position("two",35)); h.settle();
    h.update(items,"another-thread"); h.settle();
    h.update(items,"workspace/session/thread"); h.settle();
    expect(h.scroller.scrollTop).toBe(185);
    expect(h.positions).toEqual([]);
  });
  test("单屏内容不因退出跟随而显示跳最新", () => {
    const h=navigationHarness([turn("only",1)]);
    h.restore(position("only")); h.settle();
    expect(h.state().showJumpToLatest).toBe(false);
    expect(h.viewport().capture()?.follow_latest ?? false).toBe(false);
  });
  test("明确定位持有节点，前插与上方增高不改变屏幕位置", () => {
    const h=navigationHarness([turn("one",1),turn("two",2),turn("three",3)]);
    act(()=>h.state().navigateToTurn("two")); h.settle();
    expect(h.state().navigation?.phase).toBe("located");
    expect(h.scroller.scrollTop).toBe(150);
    const key=h.positions.at(-1)?.reading_anchor?.node_key;
    h.update([turn("zero",0),turn("one",1),turn("two",2),turn("three",3)]); h.settle();
    expect(h.scroller.scrollTop).toBe(300);
    h.heights.set("one",250); h.resize();
    expect(h.scroller.scrollTop).toBe(400);
    expect(h.positions.at(-1)?.reading_anchor?.node_key).toEqual(key);
    expect(h.viewport().capture()?.follow_latest ?? false).toBe(false);
  });
  test("手动折叠结束显式定位，但保留点击捕获的布局锚点", () => {
    const h = navigationHarness([turn("one",1),turn("two",2),turn("three",3)]);
    act(() => h.state().navigateToTurn("two")); h.settle();
    h.toggleTurn("two");
    act(() => h.state().cancelMessageNavigation());
    expect(h.state().viewportAnchored).toBe(true);
    h.heights.set("one",250); h.resize();
    expect(h.scroller.scrollTop).toBe(250);
    expect(h.state().navigation).toBeNull();
  });
  test("恢复节点内偏移，布局变化不写持久默认位置", () => {
    const h=navigationHarness([turn("one",1),turn("two",2),turn("three",3)]);
    h.restore(position("two",35)); h.settle();
    expect(h.scroller.scrollTop).toBe(185);
    expect(h.positions).toEqual([]);
    h.heights.set("one",180);h.resize();
    expect(h.scroller.scrollTop).toBe(215);
    expect(h.positions).toEqual([]);
  });
  test("过程状态详情保存实际分段标题，旧无分段记录不误定位当前页首段", async () => {
    const item: ChatTranscriptItem = {kind:"execution_response",key:"response:segment",executionId:"exec",
      itemId:"segment",parts:[],bodyEvicted:false,firstSegment:true};
    const loader = mock<LoadAroundTurn>(async () => {});
    const h = navigationHarness([turn("one",1), item, turn("three",3)],loader);
    const source = {kind:"execution",id:"exec"} as const;
    const status = nodeKey(source,"status"), heading = nodeKey(source,"header:segment");
    const element = (key: typeof status, top: number, parent?: typeof status) => ({dataset:{
      transcriptNode:encodeNode(key), ...(parent ? {transcriptParent:encodeNode(parent)} : {}),
    }, getAttribute:()=>null, querySelectorAll:()=>[],
    getBoundingClientRect:()=>({top:top-h.scroller.scrollTop,bottom:top+40-h.scroller.scrollTop,height:40})}) as unknown as HTMLElement;
    h.setNodes([element(heading,100),element(status,160,heading)]);
    h.userScroll(165,"wheel");
    const saved = h.viewport().capture()!;
    expect(saved.reading_anchor?.node_key).toEqual(heading);
    expect(saved.reading_anchor?.content_position.offset_px).toBe(0);
    h.setNodes([element(heading,130)]);
    h.restore(saved); h.settle();
    expect(h.scroller.scrollTop).toBe(130);
    expect(h.state().viewportAnchored).toBe(true);
    expect(h.state().navigation).toBeNull();
    expect(loader).not.toHaveBeenCalled();
    expect(h.positions).toEqual([]);
    act(() => mounted!.unmount());
    const reopened = navigationHarness([item],loader);
    const legacy = { ...saved, reading_anchor:{...saved.reading_anchor!,node_key:status} };
    reopened.restore(legacy);
    await act(async()=>{}); reopened.settle();
    expect(reopened.state().navigation?.phase).toBe("unavailable");
    expect(reopened.viewport().capture()?.reading_anchor).toEqual(legacy.reading_anchor);
    expect(reopened.positions).toEqual([]);
  });
  test("活动组首 Item 不在窗口时仍能用成员的组坐标恢复，不补读相邻历史", () => {
    const item = turn("two",2);
    item.conversation.responseItems = [{id:"member",kind:"reasoning",projection:"summary",
      source:{message_sequence:2,item_id:"member",activity_group_item_id:"group-start"}}];
    const loader = mock<LoadAroundTurn>(async () => {});
    const h = navigationHarness([turn("one",1),item,turn("three",3)],loader);
    const key = nodeKey({kind:"item",id:"group-start"},"group");
    const heading = nodeKey({kind:"turn",id:"two"},"header");
    h.restore({reading_anchor:{node_key:key,content_position:{block:0,offset_px:0},viewport_offset_px:0},follow_latest:false});
    h.flush();
    expect(h.scroller.mountedId).toBe("two");
    h.setNodes([{dataset:{transcriptNode:encodeNode(heading),transcriptMembers:JSON.stringify([key])},
      getAttribute:()=>"false",querySelectorAll:()=>[],
      getBoundingClientRect:()=>({top:150-h.scroller.scrollTop,bottom:190-h.scroller.scrollTop,height:40})} as unknown as HTMLElement]);
    h.settle();
    expect(h.state().navigation).toBeNull();
    expect(h.scroller.scrollTop).toBe(150);
    expect(loader).not.toHaveBeenCalled();
  });
  test("虚拟列表临时高度不足时钳制，真实尺寸提交后仍持有原阅读点", () => {
    const h = navigationHarness([turn("one",1),turn("two",2),turn("three",3)]);
    h.scroller.clientHeight = 400;
    h.restore(position("two")); h.settle();
    expect(h.scroller.scrollTop).toBe(50);
    h.heights.set("three",400); h.resize();
    expect(h.scroller.scrollTop).toBe(150);
    expect(h.positions).toEqual([]);
  });
  test("加载失败不跳最新，不把请求错误解释成删除", async () => {
    const h=navigationHarness([turn("current",9)],async()=>{throw new Error("索引损坏 request_id=req-7");});
    h.restore(position("missing"));
    await act(async()=>{});h.settle();
    expect(h.state().navigation?.phase).toBe("error");
    expect(h.state().navigation?.message).toContain("req-7");
    expect(h.statuses).toEqual([]);
    expect(h.viewport().capture()?.follow_latest ?? false).toBe(false);
    expect(h.positions).toEqual([]);
  });
  test.each([true, false])("只有来源明确的 Item 不可用才结束普通恢复，带来源=%s", async verified => {
    const error = new HttpRequestError(404, "Not Found", "Item 不在当前视图", "/history", "req-missing",
      verified ? JSON.stringify({source:{component:"workspace_backend"}, stage:"history_locate", error_type:"HistoryItemUnavailableError",
        target:{item_id:"missing"}}) : null);
    const h = navigationHarness([turn("current",9)],async()=>{throw error;});
    h.restore({reading_anchor:{node_key:nodeKey({kind:"item",id:"missing"}),content_position:{block:0,offset_px:0},viewport_offset_px:0},follow_latest:false});
    await act(async()=>{});h.settle();
    expect(h.state().navigation?.phase).toBe(verified ? "unavailable" : "error");
    expect(h.state().navigation?.cause).toBe(error);
    expect(errorDiagnostic(h.state().navigation?.cause)).toContain("req-missing");
    expect(h.statuses).toEqual([]);
    expect(h.positions).toEqual([]);
    expect(h.scrolls).toEqual([]);
  });
  test("未挂载不会解释成删除，挂载回调继续定位", () => {
    const h=navigationHarness([turn("one",1),turn("two",2),turn("three",3)],undefined,false);
    act(()=>h.state().navigateToTurn("two"));h.flush();
    expect(h.state().navigation?.phase).not.toBe("error");
    h.scroller.mountedId="two";act(()=>h.state().scheduleAnchorAlignment());h.flush();
    expect(h.state().navigation?.phase).toBe("located");
  });
  test("消息搜索等待原文命中挂载，定位后不保存临时原文坐标", async () => {
    const reference = {item_id: "user-item", content_hash: "hash", start_codepoint: 0, end_codepoint: 2};
    const h = navigationHarness([turn("one", 1), turn("two", 2), turn("three", 3)], async () => ({
      turn_id: "two", role: "user", content: "你好", reference,
    }));
    act(() => h.state().navigateToTurn("two", false, reference));
    await act(async () => {}); h.settle();
    expect(h.state().navigation?.phase).toBe("positioning");
    expect(h.scroller.mountedId).toBe("two");
    h.setNodes([{dataset: {messageItemId: "user-item"}, querySelectorAll: () => [],
      getBoundingClientRect: () => ({top: 240 - h.scroller.scrollTop, height: 20})} as unknown as HTMLElement]);
    act(() => h.state().scheduleAnchorAlignment()); h.settle();
    expect(h.state().navigation?.message).toBe("已定位消息原文");
    expect(h.scroller.scrollTop).toBe(240);
    expect(h.positions).toEqual([]);
  });
  test.each([false, true])("折叠后的阅读位置使用所属标题，显式 Item 搜索仍须命中正文，显式搜索=%s", async explicit => {
    const pending = deferred();
    const part = {id: "part", kind: "text" as const, projection: "detail" as const, source: {message_sequence: 1, item_id: "item"}};
    const location: ThreadItemLocationDTO = {item_id: "item", turn_id: "one", semantic_kind: "assistant_text",
      content_hash: "hash", byte_length: 0};
    const h = navigationHarness([turn("one", 1)], async () => pending.promise);
    const key = responseNode(part), header = nodeKey({kind: "turn", id: "one"}, "header");
    const anchor = {reading_anchor: {node_key: key, content_position: {block: 0, offset_px: 0}, viewport_offset_px: 0}, follow_latest: false};
    act(() => explicit ? h.state().navigateToTurn("one", false, undefined, undefined, location)
      : h.viewport().navigate(anchor, false));
    const item = turn("one", 1); item.conversation.responseItems = [part];
    h.update([item]);
    h.setNodes([{dataset: {transcriptNode: encodeNode(header), transcriptMembers: JSON.stringify([key])},
      getAttribute: () => "false", querySelectorAll: () => [], getBoundingClientRect: () => ({top: 20, height: 25})} as unknown as HTMLElement]);
    await act(async () => { pending.resolve(); }); h.settle();
    expect(h.state().navigation?.phase).toBe(explicit ? "positioning" : "located");
    expect(h.positions).toHaveLength(explicit ? 0 : 1);
    if (!explicit) expect(h.positions[0].reading_anchor?.node_key).toEqual(header);
  });
  test("隐藏编辑器的历史读取完成后不启动定位超时，重新显示后继续原定位", async () => {
    const pending = deferred();
    const h = navigationHarness([turn("one", 1)], async () => pending.promise);
    act(() => h.state().navigateToTurn("two"));
    h.setVisible(false);
    h.update([turn("one", 1), turn("two", 2)]);
    await act(async () => { pending.resolve(); });
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 5100)); });
    expect(h.state().navigation?.phase).toBe("positioning");
    expect(h.scrolls).toEqual([]);
    h.setVisible(true);
    h.settle();
    expect(h.state().navigation?.phase).toBe("located");
    expect(h.statuses).toEqual([]);
  }, 10000);
  test("定位期间浏览器切后台，回到前台继续对齐同一个阅读目标", async () => {
    const page = Object.assign(new EventTarget(), { visibilityState: "visible" });
    Object.defineProperty(globalThis, "document", { configurable: true, value: page });
    const h = navigationHarness([turn("one", 1), turn("two", 2), turn("three", 3)]);
    act(() => h.state().navigateToTurn("two"));
    expect(h.state().navigation?.phase).toBe("positioning");
    page.visibilityState = "hidden";
    act(() => { page.dispatchEvent(new Event("visibilitychange")); });
    h.flush();
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 5100)); });
    expect(h.state().navigation?.phase).toBe("positioning");
    expect(h.scroller.mountedId).toBeNull();
    page.visibilityState = "visible";
    act(() => { page.dispatchEvent(new Event("visibilitychange")); });
    h.flush();
    expect(h.scroller.mountedId).toBe("two");
    h.resize();
    expect(h.state().navigation?.phase).toBe("located");
  }, 10000);
  test("定位超时只属于本次导航，取消后不遗留到会话通用状态", async () => {
    const pending = deferred();
    const h = navigationHarness([turn("one", 1)], async () => pending.promise, false);
    act(() => h.state().navigateToTurn("two"));
    h.update([turn("one", 1), turn("two", 2)]);
    await act(async () => { pending.resolve(); });
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 5100)); });
    expect(h.state().navigation?.phase).toBe("error");
    expect(h.state().navigation?.message).toContain("无法在聊天视口中完成定位");
    expect(h.statuses).toEqual([]);
    act(() => h.state().cancelMessageNavigation());
    expect(h.state().navigation).toBeNull();
  }, 10000);
  test("暖工具 Item 定位不复读，等待正确部位而不是工具标题、结果或占位", async () => {
    const part = {id:"tool-part",kind:"tool_call" as const,projection:"detail" as const,source:{message_sequence:1,item_id:"tool-item",}};
    const location: ThreadItemLocationDTO = {item_id:"tool-item",semantic_kind:"tool_call",turn_id:"one",execution_id:"exec",content_hash:"hash",byte_length:20};
    const item = turn("one",1); item.conversation.responseItems = [part];
    const loader = mock<LoadAroundTurn>(async () => location);
    const h = navigationHarness([item],loader);
    const animate = mock(() => ({} as Animation));
    const key = responseNode(part,"tool_input");
    h.setNodes([{dataset:{transcriptNode:encodeNode(responseNode(part,"tool_output"))},getAttribute:()=>null,
      getBoundingClientRect:()=>({top:20,bottom:60,height:40})} as unknown as HTMLElement,
    {dataset:{transcriptNode:encodeNode(key),transcriptPending:"true"},getAttribute:()=>null,
      getBoundingClientRect:()=>({top:20,bottom:60,height:40})} as unknown as HTMLElement]);
    act(() => h.state().navigateToTurn("one",false,undefined,undefined,location));
    await act(async()=>{});h.settle();
    expect(h.state().navigation?.phase).toBe("positioning");
    expect(h.positions).toEqual([]);
    const previousFailure = h.state().watchDetailFailure([key]);
    expect(previousFailure).toBeDefined();
    act(() => h.state().navigateToTurn("one",false,undefined,undefined,location));
    act(() => previousFailure?.(new Error("上一次工具补读失败")));
    expect(h.state().navigation?.phase).toBe("positioning");
    h.setNodes([{dataset:{transcriptNode:encodeNode(key)},getAttribute:()=>null,querySelectorAll:()=>[],animate,
      getBoundingClientRect:()=>({top:20,bottom:60,height:40})} as unknown as HTMLElement]);
    h.settle();
    expect(h.state().navigation?.phase).toBe("located");
    expect(h.positions.at(-1)?.reading_anchor?.node_key).toEqual(key);
    expect(animate).toHaveBeenCalledTimes(1);
    expect(loader).not.toHaveBeenCalled();
  });
  test("无 Turn 的独立回报定位使用真实 notice 部位", async () => {
    const location: ThreadItemLocationDTO = {item_id:"notice-item",semantic_kind:"runtime_notice",execution_id:"exec",content_hash:"hash",byte_length:20};
    const pending = deferred();
    const loader = mock<LoadAroundTurn>(async () => { await pending.promise; return location; });
    const h = navigationHarness([turn("one",1)],loader);
    const key = nodeKey({kind:"item",id:"notice-item"},"notice");
    h.setNodes([{dataset:{transcriptNode:encodeNode(key)},getAttribute:()=>null,querySelectorAll:()=>[],
      getBoundingClientRect:()=>({top:20,bottom:60,height:40})} as unknown as HTMLElement]);
    act(() => h.state().navigateToTurn("",false,undefined,undefined,location));
    h.update([{kind:"internal_execution", key:"notice",executionId:"exec",displayPart:{
      kind:"generated_session_result",text:"回报",item_id:"notice-item",item_sequence:100,logical_item_ordinal:100,
      created_at:"2026-11-23T00:00:00Z",provenance:{},
    }}]);
    await act(async () => { pending.resolve(); });
    await act(async()=>{}); h.settle();
    expect(h.state().navigation?.phase).toBe("located");
    expect(h.positions.at(-1)?.reading_anchor?.node_key).toEqual(key);
  });
  test.each(["tail", "notice", "header"] as const)("同 execution 的 %s 不替代早期分段，按真实段首 Item 恢复", async initialKind => {
    const segment = (id: string): Extract<ChatTranscriptItem, {kind: "execution_response"}> => ({
      kind: "execution_response", key: `response:${id}`, executionId: "exec", itemId: id, bodyEvicted: false, firstSegment: true,
      parts: [{id:`part:${id}`,kind:"reasoning",projection:"detail",text:id,
        source:{message_sequence:1,item_id:id,execution_id:"exec"}}],
    });
    const tail = segment("tail-item");
    const notice: ChatTranscriptItem = {kind:"internal_execution",key:"notice",executionId:"exec",displayPart:{
      kind:"generated_session_result",text:"回报",item_id:"notice-item",item_sequence:100,logical_item_ordinal:100,created_at:"2026-11-23T00:00:00Z",provenance:{},
    }};
    const pending = deferred();
    const loader = mock<LoadAroundTurn>(async () => pending.promise);
    const initial: ChatTranscriptItem = initialKind === "tail" ? tail : initialKind === "notice" ? notice
      : {kind:"execution_header",key:"execution:exec",executionId:"exec",status:"completed_empty",empty:true};
    const h = navigationHarness([initial],loader);
    const key = nodeKey({kind:"execution",id:"exec"},"header:early-item");
    h.restore({reading_anchor:{node_key:key,content_position:{block:0,offset_px:0},viewport_offset_px:0},follow_latest:false});
    h.settle();
    expect(loader).toHaveBeenCalledTimes(1);
    expect(loader.mock.calls[0]).toEqual(["",expect.any(AbortSignal),undefined,undefined,{item_id:"early-item",heading:true},undefined,undefined]);
    expect(h.scrolls).toEqual([]);
    h.update([segment("early-item"),tail,notice]);
    await act(async () => { pending.resolve(); });
    h.settle();
    expect(h.scrolls[0]?.index).toBe(0);
    h.setNodes([{dataset:{transcriptNode:encodeNode(key)},getAttribute:()=>null,querySelectorAll:()=>[],
      getBoundingClientRect:()=>({top:20,bottom:60,height:40})} as unknown as HTMLElement]);
    h.settle();
    expect(h.scrolls.every(scroll => scroll.index === 0)).toBe(true);
    expect(h.scroller.scrollTop).toBe(20);
    expect(h.positions).toEqual([]);
    expect(h.statuses).toEqual([]);
    expect(loader).toHaveBeenCalledTimes(1);
  });
  test("原 owner 补读确认 Item 的展示 slot 已不存在后结束恢复，不等待 DOM 或覆盖原记录", async () => {
    const item = turn("one",1);
    item.conversation.responseItems = [{id:"current",kind:"final_text",projection:"detail",text:"保留的正文",source:{message_sequence:1,item_id:"item",}}];
    const loader = mock(async()=>{});
    const h = navigationHarness([item],loader);
    h.restore({reading_anchor:{node_key:nodeKey({kind:"item",id:"item"},"tool_output"),content_position:{block:0,offset_px:0},viewport_offset_px:0},follow_latest:false});
    await act(async()=>{});h.settle();
    expect(loader).toHaveBeenCalledTimes(1);
    expect(h.state().navigation?.phase).toBe("unavailable");
    expect(h.positions).toEqual([]);
    h.resize();h.settle();
    expect(h.state().navigation?.phase).toBe("unavailable");
    expect(loader).toHaveBeenCalledTimes(1);
  });
  test("已存在的执行分段标题不因正文被释放而补读隐藏正文", () => {
    const segment: ChatTranscriptItem = {kind:"execution_response",key:"response:segment",executionId:"exec",itemId:"segment",parts:[],bodyEvicted:true,firstSegment:true};
    const loader = mock<LoadAroundTurn>(async () => {});
    const h = navigationHarness([segment],loader);
    const key = nodeKey({kind:"execution",id:"exec"},"header:segment");
    h.setNodes([{dataset:{transcriptNode:encodeNode(key)},getAttribute:()=>null,querySelectorAll:()=>[],
      getBoundingClientRect:()=>({top:20,bottom:60,height:40})} as unknown as HTMLElement]);
    h.restore({reading_anchor:{node_key:key,content_position:{block:0,offset_px:0},viewport_offset_px:0},follow_latest:false});
    h.settle();
    expect(loader).not.toHaveBeenCalled();
    expect(h.scroller.scrollTop).toBe(0);
    expect(h.positions).toEqual([]);
    expect(h.statuses).toEqual([]);
  });
  test.each(["turn", "execution"] as const)("%s 的页外上下文标记按消费请求定点恢复，不遍历元数据续页", async kind => {
    const notice = {id:"late-context",kind:"context_notice" as const,projection:"summary" as const,
      source:{message_sequence:0,...(kind === "turn" ? {turn_id:"one"} : {execution_id:"exec"})},
      context_model_call_id:"late-call",context_anchor:"before_model_call" as const,context_before_item_id:"later-item"};
    const key = contextNode(notice);
    const pending = deferred();
    const loader = mock<LoadAroundTurn>(async () => pending.promise);
    const h = navigationHarness([turn("one",1)],loader);
    h.restore({reading_anchor:{node_key:key,content_position:{block:0,offset_px:0},viewport_offset_px:0},follow_latest:false});
    expect(loader.mock.calls[0]?.[0]).toBe(kind === "turn" ? "one" : "");
    expect(loader.mock.calls[0]?.[5]).toBe(kind === "execution" ? "exec" : undefined);
    expect(loader.mock.calls[0]?.[6]).toEqual({model_call_id:"late-call",anchor:"before_model_call"});
    const target = turn("one",1); target.conversation.responseItems = [notice];
    h.update(kind === "turn" ? [target] : [{kind:"context_event",key:"late-notice",notices:[notice]}]);
    h.setNodes([{dataset:{transcriptNode:encodeNode(key)},getAttribute:()=>null,querySelectorAll:()=>[],
      getBoundingClientRect:()=>({top:20,bottom:60,height:40})} as unknown as HTMLElement]);
    await act(async () => { pending.resolve(); }); h.settle();
    expect(h.state().viewportAnchored).toBe(true);
    expect(h.positions).toEqual([]);expect(h.statuses).toEqual([]);
    expect(loader).toHaveBeenCalledTimes(1);
  });
  test("上下文输出从占位序号结算成真实 Item 后仍是同一展示节点", () => {
    const pending = {id:"notice",kind:"context_notice" as const,projection:"summary" as const,
      source:{message_sequence:0,execution_id:"exec"},context_model_call_id:"call",context_anchor:"before_model_call" as const,
      context_anchor_ordinal:12};
    expect(contextNode({...pending,context_before_item_id:"committed-output",context_anchor_ordinal:18})).toEqual(contextNode(pending));
    expect(contextNode({...pending,context_model_call_id:"another-call"})).not.toEqual(contextNode(pending));
  });
  test("上下文 owner 确认标记不可用时结束恢复，保留记录和请求来源", async () => {
    const id = JSON.stringify(["gone-call","before_model_call"]);
    const failure = new HttpRequestError(404,"Not Found","标记不可见","/history","request-context-gone",
      JSON.stringify({source:{component:"workspace_backend"},stage:"history_locate",error_type:"HistoryContextUnavailableError",
        target:{model_call_id:"gone-call",anchor:"before_model_call"}}));
    const h = navigationHarness([turn("one",1)],async () => { throw failure; });
    h.restore({reading_anchor:{node_key:nodeKey({kind:"context",id,process:{kind:"turn",id:"one"}},"marker"),
      content_position:{block:0,offset_px:0},viewport_offset_px:0},follow_latest:false});
    await act(async () => {});h.settle();
    expect(h.state().navigation?.phase).toBe("unavailable");
    expect(h.state().navigation?.cause).toBe(failure);
    expect(errorDiagnostic(h.state().navigation?.cause)).toContain("request-context-gone");
    expect(h.statuses).toEqual([]);
    expect(h.positions).toEqual([]);expect(h.scrolls).toEqual([]);
  });
  test("空执行标题已被真实分段替换时结束恢复，保留原记录且不误选尾段", async () => {
    const segment: ChatTranscriptItem = {kind:"execution_response",key:"response:segment",executionId:"exec",itemId:"segment",parts:[],bodyEvicted:false,firstSegment:true};
    const loader = mock<LoadAroundTurn>(async () => {});
    const h = navigationHarness([segment],loader);
    h.restore({reading_anchor:{node_key:nodeKey({kind:"execution",id:"exec"},"header"),content_position:{block:0,offset_px:0},viewport_offset_px:0},follow_latest:false});
    await act(async () => {}); h.settle();
    expect(loader.mock.calls[0]?.[5]).toBe("exec");
    expect(h.state().navigation?.phase).toBe("unavailable");
    expect(h.scrolls).toEqual([]);
    expect(h.positions).toEqual([]);
    expect(h.state().navigation?.message).toContain("位置");
    expect(h.statuses).toEqual([]);
    h.settle();
    expect(loader).toHaveBeenCalledTimes(1);
    expect(h.statuses).toEqual([]);
  });
  test("切换 Thread 后取消旧请求，迟到响应不移动新编辑器", async () => {
    const wait=deferred();let signal:AbortSignal|undefined;
    const h=navigationHarness([turn("current",9)],async(_id,abort)=>{signal=abort;await wait.promise;});
    act(()=>h.state().navigateToTurn("older"));
    h.update([turn("new",1)],"other-thread");
    expect(signal?.aborted).toBe(true);
    await act(async()=>{wait.resolve();await wait.promise;});h.settle();
    expect(h.state().navigation).toBeNull();expect(h.positions).toEqual([]);
  });
  test("最新请求失败保留错误及退出跟随意图", async () => {
    const h=navigationHarness([turn("one",1)],undefined,true,undefined,{hasNewerMessages:true,loadLatestMessages:async()=>{throw new Error("网络中断");}});
    await act(async()=>h.state().scrollToLatest());
    expect(h.statuses.at(-1)).toContain("网络中断");
    expect(h.viewport().capture()?.follow_latest ?? false).toBe(false);
    expect(h.positions).toEqual([]);
  });
  test("后台布局滑到本页末尾不读下一页，用户滚到底才读取", async () => {
    const loadNewerMessages = mock(async () => {});
    const h = navigationHarness([turn("one",1),turn("two",2)],undefined,true,undefined,{hasNewerMessages:true,loadNewerMessages});
    h.userScroll(100);
    expect(loadNewerMessages).not.toHaveBeenCalled();
    h.userScroll(0);
    h.userScroll(100,"keydown");
    await act(async () => {});
    expect(loadNewerMessages).toHaveBeenCalledTimes(1);
    h.userScroll(100);
    expect(loadNewerMessages).toHaveBeenCalledTimes(1);
  });
  test("主动跳最新更新宿主位置，程序恢复不抢写默认记录", async () => {
    const h=navigationHarness([turn("one",1),turn("two",2)]);
    act(()=>h.state().navigateToTurn("one"));h.settle();
    await act(async()=>h.state().scrollToLatest());
    expect(h.positions.at(-1)).toEqual({reading_anchor:null,follow_latest:true});
    const count=h.positions.length;
    act(()=>h.viewport().navigate({reading_anchor:null,follow_latest:true},true));
    h.settle();
    expect(h.positions.length).toBe(count);
  });
  test.each(["wheel","keydown","touchstart"] as const)("%s 释放锁定，后续布局不重放旧位置", input=>{
    const h=navigationHarness([turn("one",1),turn("two",2),turn("three",3)]);
    act(()=>h.state().navigateToTurn("two"));h.settle();
    h.userScroll(25,input);h.heights.set("one",180);h.resize();
    expect(h.scroller.scrollTop).toBe(25);expect(h.state().viewportAnchored).toBe(false);
  });
  test.each(["pointerdown","mousedown","pointermove","mousemove"] as const)("%s 发生在按钮或图标时不误判原生滚动条", type=>{
    const h=navigationHarness([turn("one",1),turn("two",2),turn("three",3)]);
    act(()=>h.state().navigateToTurn("two"));h.settle();
    h.childInput(type,"button");h.childInput(type,"icon");
    expect(h.state().viewportAnchored).toBe(true);
  });
  test("原生滚动条按下未移动保持跟随，只在拖到真正尾端时恢复跟随",()=>{
    const h=navigationHarness([turn("one",1),turn("two",2),turn("three",3)]);h.settle();
    h.scrollbarDown();expect(h.viewport().capture()?.follow_latest ?? false).toBe(false);
    h.scrollbarUp();expect(h.viewport().capture()?.follow_latest).toBe(true);
    h.scrollbarDown();h.userScroll(40);h.scrollbarUp();
    expect(h.viewport().capture()?.follow_latest ?? false).toBe(false);
    h.scrollbarDown();h.userScroll(h.scroller.scrollHeight - h.scroller.clientHeight);h.scrollbarUp();
    expect(h.viewport().capture()?.follow_latest).toBe(true);
  });
  test("拖动期间前插冻结索引，释放只补偿一次",()=>{
    const h=navigationHarness([turn("two",2),turn("three",3),turn("four",4)]);h.settle();
    const index=h.state().firstItemIndex;h.scrollbarDown();h.userScroll(60);
    h.update([turn("one",1),turn("two",2),turn("three",3),turn("four",4)]);
    expect(h.state().firstItemIndex).toBe(index);h.scrollbarUp();
    expect(h.state().firstItemIndex).toBe(index-1);
    h.scroller.scrollTop=210;h.flush();expect(h.scroller.scrollTop).toBe(60);
    h.userScroll(25,"wheel");h.resize();expect(h.scroller.scrollTop).toBe(25);
  });
  test("预览与布局不发布持久位置，用户接受才发布",()=>{
    const h=navigationHarness([turn("one",1),turn("two",2),turn("three",3)]);
    act(()=>h.viewport().navigate(position("one"),true));h.settle();expect(h.positions).toEqual([]);
    act(()=>h.state().navigateToTurn("two"));h.settle();
    expect(h.positions.at(-1)?.reading_anchor?.node_key.source_ref.id).toBe("two");
  });
});
