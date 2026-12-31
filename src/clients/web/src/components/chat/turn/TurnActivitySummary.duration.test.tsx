import { expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { TranscriptTestView } from "../../../tests/fixtures/transcriptView";
import { formatActivityDuration, ProcessActivity } from "./TurnActivitySummary";

test("摘要只展示两个相邻时间单位，次级单位补零，不提前跨档", () => {
  for (const [ms, text] of [
    [350, "350ms"], [1_000, "1.0s"], [1_234, "1.2s"], [26_397, "26.3s"],
    [59_999, "59.9s"], [60_000, "1m00s"], [74_000, "1m14s"], [755_000, "12m35s"],
    [3_599_999, "59m59s"], [3_600_000, "1h00m"], [4_980_000, "1h23m"],
    [86_399_999, "23h59m"], [86_400_000, "1d00h"], [219_600_000, "2d13h"],
  ] as const) expect(formatActivityDuration(ms)).toBe(`耗时 ${text}`);
});

test("执行中按起点对齐下一次刷新，恢复可见时追上，结束后使用后端耗时并释放时钟", () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "document");
  const original = { setTimeout, clearTimeout, now: Date.now };
  const page = Object.assign(new EventTarget(), { visibilityState: "visible" });
  let now = 323;
  let tick: (() => void) | undefined;
  let delay = 0;
  let renderer: ReactTestRenderer | undefined;
  const view = (settled: boolean) => <TranscriptTestView>
    <ProcessActivity process={{kind:"turn", id:"duration"}} groups={[]} settled={settled}
      startedAt={new Date(0).toISOString()} stats={{duration_ms: settled ? 74_000 : null}} showRawDetails={false} />
  </TranscriptTestView>;
  const check = (text: string, next: number) => {
    expect(JSON.stringify(renderer!.toJSON())).toContain(`耗时 ${text}`);
    expect(delay).toBe(next);
  };
  try {
    Object.defineProperty(globalThis, "document", { configurable: true, value: page });
    Date.now = () => now;
    Object.defineProperty(globalThis, "setTimeout", { value: (callback: () => void, ms: number) => {
      tick = callback; delay = ms; return 1;
    } });
    Object.defineProperty(globalThis, "clearTimeout", { value: () => { tick = undefined; } });
    act(() => { renderer = create(view(false)); });
    check("323ms", 27);
    now = 1_339;
    act(() => tick!());
    check("1.3s", 61);
    now = 1_400;
    act(() => tick!());
    check("1.4s", 100);
    page.visibilityState = "hidden";
    act(() => { page.dispatchEvent(new Event("visibilitychange")); });
    expect(tick).toBeUndefined();
    now = 75_234;
    page.visibilityState = "visible";
    act(() => { page.dispatchEvent(new Event("visibilitychange")); });
    check("1m15s", 766);
    act(() => { renderer!.update(view(true)); });
    expect(tick).toBeUndefined();
    expect(JSON.stringify(renderer!.toJSON())).toContain("耗时 1m14s");
  } finally {
    act(() => renderer?.unmount());
    Date.now = original.now;
    Object.assign(globalThis, { setTimeout: original.setTimeout, clearTimeout: original.clearTimeout });
    if (previous) Object.defineProperty(globalThis, "document", previous);
    else Reflect.deleteProperty(globalThis, "document");
  }
});
