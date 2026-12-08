import { describe, expect, test } from "bun:test";
import React from "react";
import { act, create } from "react-test-renderer";
import ChatHistoryPageHeader from "./ChatHistoryPageHeader";

describe("ChatHistoryPageHeader", () => {
  test("历史页头保持同一容器，加载只切换不占布局的进度图标", () => {
    const renderer = create(<ChatHistoryPageHeader loadingOlderMessages={false} />);
    const header = renderer.root.findByProps({ className: "chat-history-page-header" });
    expect(header.children).toHaveLength(0);
    act(() => { renderer.update(<ChatHistoryPageHeader loadingOlderMessages />); });
    expect(renderer.root.findByProps({ className: "chat-history-page-header" })).toBe(header);
    expect(renderer.root.findByProps({ role: "status" }).props["aria-label"]).toBe("正在加载更早消息…");
    act(() => { renderer.update(<ChatHistoryPageHeader loadingOlderMessages={false} />); });
    expect(header.children).toHaveLength(0);
    renderer.unmount();
  });
});
