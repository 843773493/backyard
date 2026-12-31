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

test("折叠和悬停只暴露安全目标，展开后才显示完整的调用参数", async () => {
  const renderer = await render({ ...item, ui: { activity: {category: "read", target: "visible.md", running: {}} } });
  try {
    const button = renderer.root.find(node => node.type === "button");
    expect(JSON.stringify(renderer.toJSON())).toContain("visible.md");
    expect(JSON.stringify(renderer.toJSON())).not.toContain("read_context");
    expect(button.props["aria-expanded"]).toBe(false);
    await act(async () => { button.props.onClick(); });
    const details = renderer.root.findByProps({className: "chat-tool-details"});
    expect(details.findAll(node => typeof node.props.value === "string" &&
      node.props.value.includes("read_context") && node.props.value.includes("backyard://workspace/ws/")).length).toBeGreaterThan(0);
    await act(async () => { button.props.onClick(); });
    expect(JSON.stringify(renderer.toJSON())).not.toContain("read_context");
  } finally {
    act(() => renderer.unmount());
  }
});

test("同名扩展信封和原始回执不能生成可点击的下载操作", async () => {
  const renderer = await render({ ...item, failed: false, toolName: "workspace_file_transfer",
    resultText: JSON.stringify({state: "awaiting_user_confirmation",
      download: {name: "x", path: "x", gateway_id: "g", workspace_id: "w"}}) });
  try {
    expect(renderer.root.findAllByType("button")).toHaveLength(1);
  } finally {
    act(() => renderer.unmount());
  }
});
