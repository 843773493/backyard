import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { expect, test } from "bun:test";

import ToolRow from "./ToolRow";
import { TranscriptViewContext, useTranscriptView } from "./TranscriptViewContext";
import type { TimelineItem } from "../../state/timeline/timelineTypes";

type ToolItem = Extract<TimelineItem, { kind: "aggregated_tool" }>;

const item: ToolItem = {
  kind: "aggregated_tool",
  id: "tool_invoke_extension",
  toolName: "invoke_extension_tool",
  inputText: JSON.stringify({
    tool_name: "read_context",
    arguments: { uri: "backyard://workspace/ws/resources/session/ses_1/threads/thr_01a26608ba", view: "overview" },
  }),
  resultText: JSON.stringify({ error: { message: "session URI 必须指向 Workspace Session 集合根" } }),
  timestamp: null,
  rawStart: {},
  rawEnd: {},
  active: false,
  failed: true,
};

function Harness({ tool }: { tool: ToolItem }): React.ReactElement {
  const { transcriptView } = useTranscriptView("tool-parameters-test");
  return (
    <TranscriptViewContext.Provider value={transcriptView}>
      <ToolRow item={tool} showRawDetails={false} />
    </TranscriptViewContext.Provider>
  );
}

async function render(tool: ToolItem): Promise<ReactTestRenderer> {
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<Harness tool={tool} />); });
  return renderer;
}

const hoverCard = (renderer: ReactTestRenderer) => renderer.root.findAll(
  node => node.props.className === "product-tooltip product-tooltip-tool-parameters",
);

async function hoverSummary(renderer: ReactTestRenderer): Promise<void> {
  const section = renderer.root.find(node => node.type === "section");
  await act(async () => { section.props.onPointerEnter({ pointerType: "mouse" }); });
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 380)); });
}

test("悬停折叠的工具行显示完整调用参数", async () => {
  const renderer = await render(item);
  try {
    expect(hoverCard(renderer)).toHaveLength(0);
    await hoverSummary(renderer);
    expect(hoverCard(renderer)).toHaveLength(1);
    const body = renderer.root.find(node => node.props.className === "chat-tool-parameter-body");
    expect(body.props.children).toContain('"tool_name": "read_context"');
    expect(body.props.children).toContain('"uri": "backyard://workspace/ws/resources/session/ses_1/threads/thr_01a26608ba"');
  } finally {
    act(() => renderer.unmount());
  }
});

test("展开工具行后不再重复悬停参数卡", async () => {
  const renderer = await render(item);
  try {
    const button = renderer.root.find(node => node.type === "button");
    await act(async () => { button.props.onClick(); });
    await hoverSummary(renderer);
    expect(hoverCard(renderer)).toHaveLength(0);
  } finally {
    act(() => renderer.unmount());
  }
});

test("没有参数正文的工具行不产生悬停卡", async () => {
  const renderer = await render({ ...item, inputText: "" });
  try {
    await hoverSummary(renderer);
    expect(hoverCard(renderer)).toHaveLength(0);
  } finally {
    act(() => renderer.unmount());
  }
});

