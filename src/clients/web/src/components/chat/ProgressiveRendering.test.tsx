import { TranscriptTestView } from "../../tests/fixtures/transcriptView";
import { describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { renderToStaticMarkup } from "react-dom/server";
import MarkdownContent, {
  LARGE_MARKDOWN_DEFER_THRESHOLD,
} from "./MarkdownContent";
import { ProcessActivity } from "./turn/TurnActivitySummary";
import OriginalToolRow from "./ToolRow";
import { responseItemsToTimelineItems } from "../../state/timeline/responseItems";
import ProgressiveUserMessage, {
  LARGE_USER_MESSAGE_RENDER_LIMIT,
} from "./turn/ProgressiveUserMessage";

describe("渐进 Markdown 渲染", () => {
  test("大型 Markdown 首次提交只渲染轻量文本", () => {
    const value = `# 标题\n\n${"包含表格和代码的正文 ".repeat(LARGE_MARKDOWN_DEFER_THRESHOLD)}`;
    const html = renderToStaticMarkup(<MarkdownContent value={value} />);

    expect(html).toContain('data-markdown-rendering="lightweight"');
    expect(html).toContain("# 标题");
    expect(html).not.toContain("<h1>");
    expect(html.length).toBeLessThan(value.length);

    const streaming = renderToStaticMarkup(<MarkdownContent value={`${value}最新尾部`} streaming />);
    expect(streaming).toContain("最新尾部");
    expect(streaming).not.toContain("# 标题");
    expect(streaming).toContain("展开全文");
    expect(streaming.length).toBeLessThan(value.length);
    const historical = renderToStaticMarkup(<MarkdownContent value={`${value}最新尾部`} preview="tail" />);
    expect(historical).toContain("最新尾部");
    expect(historical).not.toContain("# 标题");
  });

  test("大型 Markdown 在调度后原位增强", async () => {
    const value = `# 延迟标题\n\n${"正文 ".repeat(LARGE_MARKDOWN_DEFER_THRESHOLD)}`;
    let renderer: ReactTestRenderer | null = null;

    await act(async () => {
      renderer = create(<MarkdownContent value={value} />);
    });
    // 先提交组件并运行 effect，再等待它注册的增强任务，避免等待先于任务注册结束。
    await act(async () => {
      await new Promise<void>((resolve) => globalThis.setTimeout(resolve, 10));
    });

    expect(renderer!.root.findAll(
      (node) => node.props["data-markdown-rendering"] === "enhanced",
    )).toHaveLength(1);
    expect(renderer!.root.findAllByType("h1")).toHaveLength(1);
    const expand = renderer!.root.findByType("button");
    expect(expand.children.join("")).toContain("展开全文");
    expect(expand.props.className.split(" ")).toContain("button-with-icon");
    renderer!.unmount();
  });

  test("summary 的短文本也保持轻量模式，等待 full detail 替换", () => {
    const html = renderToStaticMarkup(
      <MarkdownContent value="**摘要正文**" renderMode="plain" />,
    );

    expect(html).toContain('data-markdown-rendering="lightweight"');
    expect(html).not.toContain("<strong>");
  });

  test("响应来源变化时刷新 Markdown 根节点的来源标记", async () => {
    let renderer: ReactTestRenderer | null = null;

    await act(async () => {
      renderer = create(
        <MarkdownContent value="同一段 Markdown" responseSources="来源 A" />,
      );
    });
    const markdownRoot = () => renderer!.root.findByProps({ className: "chat-markdown" });
    expect(markdownRoot().props["data-response-sources"]).toBe("来源 A");

    await act(async () => {
      renderer!.update(
        <MarkdownContent value="同一段 Markdown" responseSources="来源 B" />,
      );
    });

    expect(markdownRoot().props["data-response-sources"]).toBe("来源 B");
    renderer!.unmount();
  });

  test("超大用户输入只挂载有界预览", () => {
    const hiddenTail = "USER_MESSAGE_HIDDEN_TAIL";
    const content = `用户输入${"x".repeat(LARGE_USER_MESSAGE_RENDER_LIMIT)}${hiddenTail}`;
    const html = renderToStaticMarkup(
      <ProgressiveUserMessage content={content} internalLabel={null} />,
    );

    expect(html).toContain("显示完整输入");
    expect(html).not.toContain(hiddenTail);
  });

  test("长用户输入截断不留下半个 emoji，展开后恢复完整原文", async () => {
    const content = `${"x".repeat(LARGE_USER_MESSAGE_RENDER_LIMIT - 1)}😀tail`;
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<ProgressiveUserMessage content={content} internalLabel={null} />); });
    try {
      const text = () => renderer.root.findByProps({ className: "chat-user-text" }).children.filter(value => typeof value === "string").join("");
      expect(text()).toBe(`${"x".repeat(LARGE_USER_MESSAGE_RENDER_LIMIT - 1)}\n\n…`);
      await act(async () => renderer.root.findByType("button").props.onClick());
      expect(text()).toBe(content);
    } finally { act(() => renderer.unmount()); }
  });
});

describe("折叠详情按需解析", () => {
  test("扩展工具按声明展示原始结果，折叠时不推断配置数量", async () => {
    const result = JSON.stringify({
      ok: true, scope: "workspace", configurations: [{ name: "debug_demo", script_path: "debug_demo.mjs" }],
      diagnostics: "x".repeat(13_000),
    });
    const [item] = responseItemsToTimelineItems([
      { id: "debug-input", kind: "tool_call", projection: "detail", status: "completed",
        tool_call_id: "debug-call", tool_name: "invoke_extension_tool",
        arguments: '{"arguments":{},"tool_name":"list_debug_configurations"}',
        source: { item_id: "debug-call-item", model_call_id: "debug-model-call", message_sequence: 1 } },
      { id: "debug-output", kind: "tool_result", projection: "detail", status: "completed",
        tool_call_id: "debug-call", tool_name: "invoke_extension_tool", result, ui: { presentation: "raw" },
        source: { item_id: "debug-result-item", model_call_id: "debug-model-call", message_sequence: 2 } },
    ]);
    if (item.kind !== "aggregated_tool") throw new Error("缺少调试工具行");
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<ToolRow item={item} showRawDetails={false} />); });
    const header = () => renderer.root.findAllByType("button").find(button => button.props.className === "chat-tool-summary")!;
    const rawResults = () => renderer.root.findAllByType("pre").filter(node => node.props["aria-label"] === "原始工具结果");
    try {
      expect(header().props["aria-expanded"]).toBe(false);
      expect(renderer.root.findByProps({ className: "chat-tool-label" }).children).toEqual(["已运行 invoke_extension_tool"]);
      expect(renderer.root.findByProps({ className: "chat-tool-preview" }).children.join("")).toBe("");
      expect(rawResults()).toHaveLength(0);
      await act(async () => header().props.onClick());
      expect(rawResults()[0].children).toEqual([result]);
      await act(async () => header().props.onClick());
      expect(rawResults()).toHaveLength(0);
    } finally { act(() => renderer.unmount()); }
  });

  test("后续思考更新不补读已展开的实时工具失败结果", async () => {
    const parts = [{
      id: "live-read", kind: "tool_result" as const, projection: "streaming" as const,
      status: "failed" as const, tool_call_id: "read-call", tool_name: "read_file",
      result: "目录不能作为文件读取", source: { message_sequence: 0, model_call_id: "model-first" },
    }];
    const row = () => {
      const [item] = responseItemsToTimelineItems(parts);
      if (item.kind !== "aggregated_tool") throw new Error("缺少实时工具行");
      return <ToolRow showRawDetails={false} item={item}
        onLoadDetails={async () => { loads++; }} />;
    };
    let loads = 0;
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(row()); });
    const header = () => renderer.root.findByProps({ className: "chat-tool-summary" });
    try {
      await act(async () => { header().props.onClick(); });
      // 后续流帧会重新派生工具行以及补读回调。
      await act(async () => { renderer.update(row()); });
      expect(loads).toBe(0);
      expect(header().props["aria-expanded"]).toBe(true);
      expect(header().props["aria-busy"]).toBe(false);
      expect(renderer.root.findByProps({ className: "chat-tool-preview" }).children.join(""))
        .not.toContain("目录不能作为文件读取");
      expect(JSON.stringify(renderer.toJSON())).toContain("目录不能作为文件读取");
    } finally { act(() => renderer.unmount()); }
  });

  test("历史工具摘要在补读时保留预览，补读失败后显示原因", async () => {
    let rejectDetails!: (reason: Error) => void;
    const load = new Promise<void>((_, reject) => { rejectDetails = reject; });
    let renderer: ReactTestRenderer | null = null;
    await act(async () => {
      renderer = create(
        <ToolRow
          showRawDetails={false}
          item={{
            kind: "aggregated_tool",
            id: "tool-load-failure",
            toolName: "custom_tool",
            toolCallId: "call-load-failure",
            inputText: "",
            resultText: "已有错误摘要",
            ui: { activity: { category: "read", target: "src/demo.ts", running: {} } },
            timestamp: null,
            rawStart: {},
            rawEnd: {},
            active: false,
            failed: true,
            responseSources: [{
              id: "tool-load-failure", kind: "tool_result", projection: "summary",
              source: { item_id: "item-tool-load-failure", message_sequence: 1 },
            }],
          }}
          onLoadDetails={() => load}
        />,
      );
    });

    const summary = renderer!.root.findByProps({ className: "chat-tool-summary" });
    await act(async () => {
      await summary.props.onClick();
    });

    expect(summary.props["aria-expanded"]).toBe(true);
    expect(summary.props["aria-busy"]).toBe(true);
    expect(renderer!.root.findByProps({ className: "chat-tool-preview" }).children.join("")).toBe("src/demo.ts");
    expect(renderer!.root.findByProps({ className: "codicon codicon-error" })).toBeTruthy();
    await act(async () => { rejectDetails(new Error("详情读取超时")); });
    expect(summary.props["aria-busy"]).toBe(false);
    const issue = renderer!.root.findByProps({ className: "chat-tool-detail-state", role: "status" });
    expect(issue.findAll(node => node.props.tooltip === "详情读取超时").length).toBeGreaterThan(0);
    renderer!.unmount();
  });

  test("折叠 reasoning 不挂载完整 Markdown", () => {
    const hiddenTail = "REASONING_HIDDEN_TAIL";
    const html = renderToStaticMarkup(
      <TranscriptTestView><ProcessActivity
        process={{kind:"turn",id:"turn"}} settled stats={{duration_ms:7100,item_count:4}}
        showRawDetails={false}
        groups={[{kind:"work",id:"group",items:[{
          kind: "aggregated_text",
          id: "reasoning-1",
          text: `${"思考 ".repeat(80)}${hiddenTail}`,
          partKind: "reasoning",
          active: false,
          timestamp: null,
          eventCount: 1,
          rawEvents: [],
        }]}]}
      /></TranscriptTestView>,
    );

    expect(html).toContain('aria-expanded="false"');
    expect(html).toContain("codicon-chevron-right");
    expect(html).toContain("7.1");
    expect(html).not.toContain("思考 思考");
    expect(html).not.toContain(hiddenTail);
  });

  test("无 Turn 的 execution 使用同一活动标题，历史证据不启动本地时钟", () => {
    const html = renderToStaticMarkup(<TranscriptTestView><ProcessActivity
      process={{kind:"execution",id:"internal-execution"}} settled={false} showRawDetails={false}
      groups={[{kind:"work",id:"internal-group",items:[{kind:"aggregated_text",id:"thinking",
        text:"内部思考",partKind:"reasoning",active:true,timestamp:null,eventCount:1,rawEvents:[]}]}]}
      activityItems={[{id:"thinking",kind:"thinking",startedAt:"2026-11-26T00:00:00Z",
        sampleCurrent:false,elapsed:{elapsed_ms:5000}}]}
    /></TranscriptTestView>);
    expect(html).toContain("正在思考");
    expect(html).toContain("internal-execution");
    expect(html).not.toContain("chat-live-activity-duration");
  });

  test("展开 reasoning 使用向下箭头", () => {
    const html = renderToStaticMarkup(
      <TranscriptTestView><ProcessActivity
        process={{kind:"turn",id:"turn"}} settled={false}
        showRawDetails={false}
        groups={[{kind:"work",id:"group",items:[{
          kind: "aggregated_text",
          id: "reasoning-2",
          text: "正在思考",
          partKind: "reasoning",
          active: true,
          timestamp: null,
          eventCount: 1,
          rawEvents: [],
        }]}]}
      /></TranscriptTestView>,
    );

    expect(html).toContain('aria-expanded="true"');
    expect(html).toContain("codicon-chevron-down");
  });

  test("折叠工具结果不挂载大型输出", () => {
    const hiddenTail = "TOOL_HIDDEN_TAIL";
    const html = renderToStaticMarkup(
      <ToolRow
        showRawDetails={false}
        item={{
          kind: "aggregated_tool",
          id: "tool-1",
          toolName: "custom_tool",
          inputText: "{}",
          resultText: `${"输出 ".repeat(80)}${hiddenTail}`,
          timestamp: null,
          rawStart: {},
          rawEnd: {},
          active: false,
        }}
      />,
    );

    expect(html).toContain('aria-expanded="false"');
    expect(html).toContain("codicon-chevron-right");
    expect(html).not.toContain(hiddenTail);
  });

  test("展开工具结果使用向下箭头", async () => {
    let renderer: ReactTestRenderer | null = null;

    await act(async () => {
      renderer = create(
        <ToolRow
          showRawDetails={false}
          item={{
            kind: "aggregated_tool",
            id: "tool-2",
            toolName: "custom_tool",
            inputText: "{}",
            resultText: "输出",
            timestamp: null,
            rawStart: {},
            rawEnd: {},
            active: false,
          }}
        />,
      );
    });

    const summary = renderer!.root.findByProps({ className: "chat-tool-summary" });
    expect(summary.props["aria-expanded"]).toBe(false);
    expect(renderer!.root.findByProps({ className: "codicon codicon-chevron-right" }))
      .toBeTruthy();

    await act(async () => {
      summary.props.onClick();
    });

    expect(summary.props["aria-expanded"]).toBe(true);
    expect(renderer!.root.findByProps({ className: "codicon codicon-chevron-down" }))
      .toBeTruthy();
    renderer!.unmount();
  });
});

function ToolRow(props: React.ComponentProps<typeof OriginalToolRow>) { return <TranscriptTestView><OriginalToolRow {...props} /></TranscriptTestView>; }
