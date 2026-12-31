import { expect, spyOn, test } from "bun:test";

import { setLocaleResources } from "../../../../shared/core/i18n/index";
import english from "../../../../shared/core/i18n/messages/en.json";
import chinese from "../../../../shared/core/i18n/messages/zh-cn.json";
import { actionLabel, groupSummary } from "./toolActivity";
import type { TimelineItem } from "../timeline/timelineTypes";
import {
  deriveToolRowDisplay,
  terminalToolTarget,
} from "./toolDisplay";

type AggregatedToolItem = Extract<TimelineItem, { kind: "aggregated_tool" }>;

function toolItem(toolName: string): AggregatedToolItem {
  return {
    kind: "aggregated_tool",
    id: `tool_${toolName}`,
    toolName,
    ui: { presentation: "terminal" },
    inputText: "",
    resultText: "",
    timestamp: null,
    rawStart: {
      args: {
        cmd: "pwd",
        workdir: "/workspace",
        yield_time_ms: 10000,
      },
    },
    rawEnd: {
      result: {
        chunk_id: "08f1b4",
        exit_code: 0,
        output: "/workspace",
        original_token_count: 2,
      },
    },
    active: false,
  };
}

function newProtocolToolItem(
  toolName: string,
  input: Record<string, unknown>,
  result: Record<string, unknown>,
): AggregatedToolItem {
  return {
    ...toolItem(toolName),
    inputText: JSON.stringify(input),
    resultText: JSON.stringify(result),
    rawStart: {},
    rawEnd: {},
  };
}

test("统一结果保留终端命令输出与资源身份，不嵌套解包业务字段", () => {
  const item = newProtocolToolItem("exec_command", { cmd: "pwd" }, {
    status: "success", result: { uri: "backyard://gateway_019b94653e71714b8d406f83ab3d2b3b/workspace/00000000-0000-4000-8000-000000000001/resources/terminal/term_0123456789abcdef0123456789abcdef", exit_code: 0, output: "/workspace", status: "success", result: "data" },
  });
  const display = deriveToolRowDisplay(item, true);
  expect(display.previewText).toBe("");
  expect(display.detailsContent?.result).toContain("term_0123456789abcdef0123456789abcdef");
  expect(display.detailsContent?.result).toContain("/workspace");
});

test("单次命令结束后区分终端 URI 与输出块 ID，不承诺可以重开终端", () => {
  const item = toolItem("exec_command");
  const display = deriveToolRowDisplay(item, true);

  expect(display.previewText).toBe("");
  expect(display.detailsContent?.result).not.toContain("终端 URI");
  expect(display.detailsContent?.result).toContain("输出块 ID：08f1b4");
  expect(display.detailsContent?.result).not.toContain("重新打开终端");
  expect(display.detailsContent?.result).toContain("/workspace");
  expect(display.detailsContent?.input).toContain("10000");
});

test("exec_command 优先使用新协议的参数和结果字段，并识别 exit_code 为 0", () => {
  const item = newProtocolToolItem(
    "exec_command",
    { cmd: "ls -la", workdir: ".", yield_time_ms: 10000 },
    {
      chunk_id: "b13a0c",
      output: "README.md",
      exit_code: 0,
      status: "success",
    },
  );
  const display = deriveToolRowDisplay(item, true);

  expect(display.previewText).toBe("");
  expect(display.detailsContent?.input).toContain("ls -la");
  expect(display.detailsContent?.result).toContain("README.md");
  expect(display.detailsContent?.result).toContain("命令已结束");
  expect(display.detailsContent?.result).not.toContain("终端 URI");
});

test("展开终端工具行时预览和详情共用一次参数与结果解析", () => {
  const item = newProtocolToolItem(
    "exec_command",
    { cmd: "bun run dev", workdir: "/workspace" },
    { output: "x".repeat(100_000), exit_code: 0 },
  );
  const observation = (() => {
    const parse = spyOn(JSON, "parse");
    try {
      return {
        display: deriveToolRowDisplay(item, true),
        parsedPayloads: parse.mock.calls.map(([payload]) => payload),
      };
    } finally {
      parse.mockRestore();
    }
  })();

  expect(observation.parsedPayloads).toHaveLength(2);
  expect(observation.parsedPayloads.filter((payload) => payload === item.inputText)).toHaveLength(1);
  expect(observation.parsedPayloads.filter((payload) => payload === item.resultText)).toHaveLength(1);
  expect(observation.display.previewText).toBe("");
  expect(observation.display.detailsContent?.input).toContain("bun run dev");
  expect(observation.display.detailsContent?.result).toContain("x".repeat(100_000));
});

test("后台 exec_command 返回运行状态与 URI 时显示仍在运行", () => {
  const item = newProtocolToolItem(
    "exec_command",
    { cmd: "bun run dev", yield_time_ms: 1000 },
    {
      uri: "backyard://gateway_019b94653e71714b8d406f83ab3d2b3b/workspace/00000000-0000-4000-8000-000000000001/resources/terminal/term_0123456789abcdef0123456789abcdef", status: "running",
      output: "服务已启动",
    },
  );
  const display = deriveToolRowDisplay(item, true);

  expect(display.previewText).toBe("");
  expect(display.detailsContent?.result).toContain("命令运行中");
  expect(display.detailsContent?.result).toContain("term_0123456789abcdef0123456789abcdef");
});

test("终端失败显示退出码或拒绝原因，并保留结果详情", () => {
  const command = {
    ...newProtocolToolItem("exec_command", { cmd: "ls" }, { exit_code: 2, output: "文件不存在" }),
    failed: true,
  };
  const rejected = {
    ...newProtocolToolItem("write_stdin", { uri: "closed" }, {}),
    failed: true,
    resultText: "终端插件不可用，命令尚未提交",
  };
  const completedCommand = deriveToolRowDisplay(command, true);
  expect(completedCommand.previewText).toBe("");
  expect(completedCommand.detailsContent?.result).toContain("命令失败");
  expect(completedCommand.detailsContent?.result).toContain("文件不存在");
  const rejectedCommand = deriveToolRowDisplay(rejected, true);
  expect(rejectedCommand.previewText).toBe("");
  expect(rejectedCommand.detailsContent?.result).toContain(rejected.resultText);
  expect(deriveToolRowDisplay({ ...rejected, outcomeUnknown: true }, false).previewText).toBe("");
});

test("结构化工具失败不把原始错误暴露在折叠行", () => {
  for (const error of ["页面已关闭", { code: "closed", message: "页面已关闭" }]) {
    const item = newProtocolToolItem("invoke_extension_tool", {}, { status: "error", error, stdout: "先前输出" });
    item.failed = true;
    expect(deriveToolRowDisplay(item, false).previewText).toBe("");
  }
});

test("直接投影的调试配置调用失败时不把旧状态快照当成本次结果", () => {
  const item = newProtocolToolItem("list_debug_configurations", {}, {
    ok: false,
    error: { code: "debug_not_available", message: "调试服务不可用" },
    state: { status: "exited", active_configuration_name: "demo", configurations: [{ name: "demo" }] },
  });
  item.failed = true;
  item.ui = { presentation: "raw" };
  expect(deriveToolRowDisplay(item, true)).toMatchObject({
    previewText: "",
    detailsContent: { rawResult: true, result: item.resultText },
  });
});

test("write_stdin 的调用参数与回执引用同一终端时只展示一次终端 URI", () => {
  const item = toolItem("write_stdin");
  item.rawStart.args = {
    uri: "backyard://gateway_019b94653e71714b8d406f83ab3d2b3b/workspace/00000000-0000-4000-8000-000000000001/resources/terminal/term_0123456789abcdef0123456789abcdef",
    chars: "yes\r",
  };
  item.rawEnd.result = {
    chunk_id: "8f3e9d",
    status: "running", uri: "backyard://gateway_019b94653e71714b8d406f83ab3d2b3b/workspace/00000000-0000-4000-8000-000000000001/resources/terminal/term_0123456789abcdef0123456789abcdef",
    output: "yes",
    wall_time_seconds: 0.25,
  };
  const display = deriveToolRowDisplay(item, true);

  expect(display.previewText).toBe("");
  expect(display.detailsContent?.input).not.toContain("backyard://gateway_019b94653e71714b8d406f83ab3d2b3b/workspace/00000000-0000-4000-8000-000000000001/resources/terminal/term_0123456789abcdef0123456789abcdef");
  expect(display.detailsContent?.result).toContain("终端 URI：`backyard://gateway_019b94653e71714b8d406f83ab3d2b3b/workspace/00000000-0000-4000-8000-000000000001/resources/terminal/term_0123456789abcdef0123456789abcdef`");
  expect(display.detailsContent?.result).toContain("yes");
  const interactive = newProtocolToolItem("write_stdin", { uri: "backyard://gateway_019b94653e71714b8d406f83ab3d2b3b/workspace/00000000-0000-4000-8000-000000000001/resources/terminal/term_0123456789abcdef0123456789abcdef", chars: "" }, {
    uri: "backyard://gateway_019b94653e71714b8d406f83ab3d2b3b/workspace/00000000-0000-4000-8000-000000000001/resources/terminal/term_0123456789abcdef0123456789abcdef", status: "interactive",
  });
  expect(deriveToolRowDisplay(interactive, false).previewText).toBe("");
});

test("未知工具结果不使用会误导为成功的折叠文案", () => {
  const item = toolItem("read_file");
  item.outcomeUnknown = true;

  expect(deriveToolRowDisplay(item, false).previewText).toBe("");
});

test("普通文件读取不按路径推断 Skill 来源或宣称已加载", () => {
  const item = toolItem("read_file");
  item.rawStart.args = {
    path: ".bkyd/skills/guide.md",
  };

  item.ui = undefined;
  expect(deriveToolRowDisplay(item, false).previewText).toBe("");
});

test("Skill 加载错误回执不进入折叠标题", () => {
  const item = toolItem("skill_load");
  item.resultText = '{"status":"error","name":"browser-control"}';
  item.rawEnd.result = item.resultText;
  item.ui = undefined;
  expect(deriveToolRowDisplay(item, false).previewText).toBe("");
});

test("折叠行与悬停只消费安全投影，不解析调用输入和结果", () => {
  const item = toolItem("read_file");
  item.ui = {activity: {category: "read", target: "src/main.py", running: {}}};
  Object.defineProperty(item, "inputText", { get() { throw new Error("越界读取参数"); } });
  Object.defineProperty(item, "resultText", { get() { throw new Error("越界读取结果"); } });
  expect(deriveToolRowDisplay(item, false)).toEqual({ toolLabel: "读取文件", previewText: "src/main.py", detailsContent: null });
});

test("相同工具名和相同正文不能伪造操作，异名工具按资源回执展示", () => {
  const mcp = { gateway_id: "gateway", workspace_id: "workspace", server_id: "server", registration_id: "frozen",
    display_name: "工具库", persistent: false };
  const download = { gateway_id: "gateway", workspace_id: "workspace", path: "work/a", name: "a" };
  const item = newProtocolToolItem("invoke_extension_tool", { tool_name: "connections.manage" }, {
    authorization_layer: "server", registration: mcp, target: mcp,
  });
  expect(deriveToolRowDisplay(item, false).mcp).toBeUndefined();
  expect(terminalToolTarget(toolItem("exec_command"))).toBeUndefined();
  item.toolName = "future_tool";
  item.ui = { mcp };
  expect(deriveToolRowDisplay(item, false).mcp).toEqual({ gatewayId: "gateway", workspaceId: "workspace", serverId: "server",
    registrationId: "frozen", displayName: "工具库", persistent: false });
  item.ui = { download };
  expect(deriveToolRowDisplay(item, false).download).toEqual(download);
  expect(deriveToolRowDisplay({...item, outcomeUnknown: true}, false).download).toBeUndefined();
  item.ui = { terminal: { resource_id: "term_123", single_command: false } };
  expect(terminalToolTarget(item)).toEqual({resourceId: "term_123", singleCommand: false});
});

test("编排按登记序合并成功类别，区分部分完成和子项异常", () => {
  const first = { ...toolItem("run_code"), failed: true, ui: { program: {
    states: { succeeded: 3, failed: 1 }, categories: [
      { category: "write", count: 1, first: 2 }, { category: "edit", count: 1, first: 1 },
      { category: "read", count: 1, first: 0 },
    ],
  } } };
  const second = { ...toolItem("run_code"), id: "second", failed: true, ui: { program: {
    states: { succeeded: 3, unknown: 1 }, categories: [
      { category: "write", count: 2, first: 0 }, { category: "future", count: 1, first: 2 },
    ],
  } } };
  const { children, text } = groupSummary([first, second]);
  expect(children).toBe(8);
  expect(text).toContain("已写入文件、读取文件、编辑文件等");
  expect(text).toContain("1 项部分完成");
  expect(text).toContain("1 项结果未知");
  expect(text).toContain("1 项子调用失败");
  expect(text).toContain("1 项子调用结果未知");
  const ui = { activity: {category: "future", running: {"zh-cn": "正在工作"}} };
  try {
    setLocaleResources("en", english);
    expect(actionLabel(ui, "future_tool", true)).toBe("Calling tool · future_tool");
    expect(groupSummary([second]).text).toContain("Call tool");
  } finally {
    setLocaleResources("zh-cn", chinese);
  }
});
