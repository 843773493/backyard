import React from "react";
import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { act, create } from "react-test-renderer";
import ComposerModelControl from "./ComposerModelControl";

const ready = { invalid: false, pending: false, unconfirmed: false };

describe("ComposerModelControl", () => {
  test("Agent 默认方案只显示默认，实际名称留在悬停提示", () => {
    const renderer = create(<ComposerModelControl {...ready} isAgentDefault name="通用方案" onOpen={() => {}} />);
    try {
      expect(renderer.root.findAllByType("span").at(1)?.children).toEqual(["默认"]);
      expect(renderer.root.findByType("button").props["aria-label"]).toContain("通用方案");
    } finally { act(() => renderer.unmount()); }
  });

  test("显示方案名称，选择交给宿主", async () => {
    let opened = 0;
    const renderer = create(<ComposerModelControl {...ready} name="备用方案" onOpen={() => { opened++; }} />);
    try {
      expect(renderer.root.findAllByType("span").at(1)?.children).toEqual(["备用方案"]);
      await act(async () => { await renderer.root.findByType("button").props.onClick({ currentTarget: {}, shiftKey: false }); });
      expect(opened).toBe(1);
      expect(renderer.root.findAllByProps({ role: "menuitemradio" })).toHaveLength(0);
    } finally { act(() => renderer.unmount()); }
  });
  test("普通点击传入原按钮，Shift 点击省略锚点进入快捷选择", async () => {
    const anchors: unknown[] = [];
    const anchor = {};
    const renderer = create(<ComposerModelControl {...ready} name="主方案" onOpen={value => { anchors.push(value); }} />);
    try {
      for (const shiftKey of [false, true]) await act(async () => {
        await renderer.root.findByType("button").props.onClick({ currentTarget: anchor, shiftKey });
      });
      expect(anchors).toEqual([anchor, undefined]);
      expect(renderer.root.findByType("button").props["aria-expanded"]).toBe(false);
    } finally { act(() => renderer.unmount()); }
  });
  test("失效绑定显示错误及重选入口，界面隐藏方案身份", () => {
    const html = renderToStaticMarkup(<ComposerModelControl {...ready}
      invalid isAgentDefault name="removed-plan" onOpen={() => {}} />);
    expect(html).not.toContain("removed-plan");
    expect(html).toContain("请重新选择");
    expect(html).toContain("configuration-error");
    expect(html).not.toContain('disabled=""');
  });

  test("确认中的方案不能重复开启选择器", async () => {
    let opened = 0;
    const renderer = create(<ComposerModelControl {...ready} pending name="主方案" onOpen={() => { opened++; }} />);
    try {
      const button = renderer.root.findByType("button");
      expect(button.props["aria-busy"]).toBe(true);
      await act(async () => { await button.props.onClick({ currentTarget: {}, shiftKey: false }); });
      expect(opened).toBe(0);
    } finally { act(() => renderer.unmount()); }
  });
});
