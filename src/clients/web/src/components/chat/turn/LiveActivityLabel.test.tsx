import { expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import LiveActivityLabel, { formatItemDuration } from "./LiveActivityLabel";
import { TranscriptVisibilityContext } from "../TranscriptViewContext";
import type { LiveActivityItem } from "../../../state/timeline/liveActivitySummary";
import { ProcessActivity } from "./TurnActivitySummary";
import { TranscriptTestView } from "../../../tests/fixtures/transcriptView";
import type { RenderGroup } from "../../../state/timeline/chatResponseGroups";

test("标题计时仅持有当前 Item，隐藏／断线／卸载释放 timer 与 listener", async () => {
  const previousDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  const previousInterval = globalThis.setInterval;
  const previousClear = globalThis.clearInterval;
  const listeners = new Set<EventListenerOrEventListenerObject>();
  const timers = new Set<number>();
  let sequence = 0;
  const documentStub = {
    visibilityState: "visible",
    addEventListener: (_name: string, listener: EventListenerOrEventListenerObject) => listeners.add(listener),
    removeEventListener: (_name: string, listener: EventListenerOrEventListenerObject) => listeners.delete(listener),
  };
  Object.defineProperty(globalThis, "document", {configurable: true, value: documentStub});
  Object.defineProperty(globalThis, "setInterval", {configurable: true, value: () => { timers.add(++sequence); return sequence; }});
  Object.defineProperty(globalThis, "clearInterval", {configurable: true, value: (timer: number) => timers.delete(timer)});
  let renderer: ReactTestRenderer | undefined;
  const item: LiveActivityItem = {id:"A", kind:"tool", toolName:"read", startedAt:"2026-11-26T00:00:00Z",
    sampleCurrent:true,receivedAt:performance.now(),elapsed:{elapsed_ms:61000},ui:{activity:{running:{"zh-cn":"正在读取文件",en:"Reading files"}}}};
  try {
    await act(async () => { renderer = create(<LiveActivityLabel item={item} running />); });
    expect(timers.size).toBe(1);
    expect(listeners.size).toBe(1);
    expect(JSON.stringify(renderer!.toJSON())).toContain("1分01秒");
    documentStub.visibilityState = "hidden";
    await act(async () => { for (const listener of listeners) if (typeof listener === "function") listener(new Event("visibilitychange")); });
    expect(timers.size).toBe(0);
    documentStub.visibilityState = "visible";
    await act(async () => { for (const listener of listeners) if (typeof listener === "function") listener(new Event("visibilitychange")); });
    expect(timers.size).toBe(1);
    for (const status of ["waiting", "stopping", "paused", "unknown"]) {
      await act(async () => { renderer!.update(<LiveActivityLabel item={{...item,status}} running />); });
      expect(timers.size).toBe(0);
      expect(JSON.stringify(renderer!.toJSON())).not.toContain("1分01秒");
    }
    await act(async () => { renderer!.update(<LiveActivityLabel item={{...item,id:"B",sampleCurrent:false}} running />); });
    expect(timers.size).toBe(0);
    expect(JSON.stringify(renderer!.toJSON())).not.toContain("1分01秒");
    await act(async () => { renderer!.update(<LiveActivityLabel item={{...item,elapsed:{elapsed_ms:1000}}} running />); });
    expect(timers.size).toBe(1);
    await act(async () => { renderer!.update(<TranscriptVisibilityContext.Provider value={false}><LiveActivityLabel item={item} running /></TranscriptVisibilityContext.Provider>); });
    expect(timers.size).toBe(0);
    await act(async () => { renderer!.unmount(); });
    renderer = undefined;
    expect(listeners.size).toBe(0);
    expect(formatItemDuration(7_389_000)).toBe("2时03分09秒");

    const groups: RenderGroup[] = [{kind:"work",id:"work",items:["B","A"].map(id => ({
      kind:"aggregated_tool",id,toolName:id,toolCallId:id,inputText:"",resultText:"",timestamp:null,
      rawStart:{},rawEnd:{},active:true,
    }))}];
    const second: LiveActivityItem = {...item,id:"B",startedAt:"2026-11-26T00:00:05Z",sampleCurrent:false,
      ui:{activity:{running:{"zh-cn":"正在编辑代码"}}}};
    const process = (current: LiveActivityItem, settled = false) => <TranscriptTestView><ProcessActivity
      process={{kind:"turn",id:"fold-clock"}} groups={groups} settled={settled} showRawDetails={false}
      activityItems={settled ? [] : [second,current]} itemRunning={!settled}
    /></TranscriptTestView>;
    await act(async () => { renderer = create(process(item)); });
    const top = () => renderer!.root.find(node => node.type === "button"
      && node.parent?.props.className === "chat-process-header");
    const group = () => renderer!.root.findByProps({className:"chat-activity-group"});
    expect(top().findAllByProps({className:"chat-live-activity-description"})).toHaveLength(0);
    expect(group().findByProps({className:"chat-live-activity-description"}).children.join("")).toBe("正在读取文件");
    expect(timers.size).toBe(1);
    // 原开始样本已不再是最新帧；切换位置仍使用同一个本地基线。
    const cached = {...item,sampleCurrent:false,receivedAt:undefined};
    await act(async () => { renderer!.update(process(cached)); });
    await act(async () => { top().props.onClick(); });
    expect(renderer!.root.findAllByProps({className:"chat-activity-group"})).toHaveLength(0);
    expect(top().findByProps({className:"chat-live-activity-description"}).children.join("")).toBe("正在读取文件");
    expect(top().findByProps({className:"chat-live-activity-duration"}).children.join("")).toContain("1分");
    expect(timers.size).toBe(1);
    await act(async () => { top().props.onClick(); });
    expect(top().findAllByProps({className:"chat-live-activity-description"})).toHaveLength(0);
    expect(group().findByProps({className:"chat-live-activity-duration"}).children.join("")).toContain("1分");
    expect(timers.size).toBe(1);
    await act(async () => { renderer!.update(process(cached, true)); });
    expect(timers.size).toBe(0);
    await act(async () => { renderer!.unmount(); });
    renderer = undefined;
    expect(listeners.size).toBe(0);
  } finally {
    if (renderer) await act(async () => { renderer!.unmount(); });
    if (previousDocument) Object.defineProperty(globalThis, "document", previousDocument);
    else Reflect.deleteProperty(globalThis, "document");
    Object.defineProperty(globalThis, "setInterval", {value:previousInterval});
    Object.defineProperty(globalThis, "clearInterval", {value:previousClear});
  }
});
