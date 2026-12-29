import React, { useMemo, useRef } from "react";
import { afterEach, describe, expect, spyOn, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { ComposerContext, type ComposerContextType } from "../../hooks/app/appContext";
import {
  reuseComposerStateSnapshot,
  selectComposerState,
  type ComposerStateSnapshot,
} from "../../state/composerState";
import WarmConfirmProvider from "../shell/WarmConfirmProvider";
import type { AppState } from "../../types/frontend";
import type { Agent } from "../../types/backend";
import { MessageSubmissionRejectedError, MessageSubmissionUnknownError } from "../../api/session/sessionMessages";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { sessionScopeKey } from "../../state/session/sessionScope";
import { freezeMessageSubmission } from "../../state/messageSubmissions/storage";
import Composer from "./Composer";
import { composerReferenceAt } from "./ComposerReferences";
import { messageSelection, messageSkills, referenceLabel } from "../../api/composerReferences";
import { flushComposerPersistence, installComposerTestGlobals, settleComposerDraftReads } from "./composerTestFixtures";
import * as executionApi from "../../api/jobs";

test("插件提及和文件、技能分开解析，仅发送已选目录 ID", () => {
  expect(composerReferenceAt("找 @@chat", 5, 5)).toEqual({ prefix: "@@", query: "c", start: 2, end: 8 });
  expect(composerReferenceAt("@readme", 7, 7)?.prefix).toBe("@");
  expect(composerReferenceAt("mail@@example", 13, 13)).toBeUndefined();
  expect(messageSelection([])).toEqual({ skill_refs: [], plugin_refs: [] });
  const plugin = { id: "plugin:v1:" + "a".repeat(64), name: "Chat · sample/chat · 1.0 · workspace" };
  const skill = { id: "skill-entry:plugin:setup", name: "Setup" };
  const selected = messageSkills({ message_skills: [skill], message_plugins: [plugin] });
  expect(selected.map(referenceLabel)).toEqual(["$Setup", "@@" + plugin.name]);
  expect(messageSelection(selected.map(item => item.id))).toEqual({ skill_refs: [skill.id], plugin_refs: [plugin.id] });
});

const WORKSPACE_ID = "00000000-0000-0000-0000-000000000001";
const WORKSPACE_KEY = gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: WORKSPACE_ID });
const SESSION_ID = "session";
const THREAD_ID = "thr_00000000700070008000000000000001";
const SCOPE_KEY = sessionScopeKey(WORKSPACE_KEY, SESSION_ID);

const agent = (agentId: string): Agent => ({
  agent_id: agentId,
  name: agentId,
  default_model_plan_id: "default",
  tools: [],
  capabilities: [],
  workspace_default: false,
}) as unknown as Agent;

function appState(): AppState {
  return {
    apiPort: 8014,
    activeGatewayWorkspaceId: WORKSPACE_KEY,
    currentSession: {
      session_id: SESSION_ID,
      thread_id: THREAD_ID,
      workspace_id: WORKSPACE_ID,
      title: "发送闸门",
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    },
    threadSelection: { session_id: SESSION_ID, thread_id: THREAD_ID, revision: 1,
      agent_id: "default", model_plan_id: "default" },
    currentSessionWorkspaceId: WORKSPACE_KEY,
    contentView: "default",
    uiSettings: {
      layout: {},
      session_sidebar: {},
      workspace_file_tree: { expanded_paths_by_workspace: {} },
      gateway_console: { view: "routing" },
    },
    agents: [agent("default")],
    pendingConversations: new Map(),
    activeJobIdsByThreadScope: new Map(),
    turnTimelinesByThreadScope: new Map(),
    currentGoal: null,
    currentGoalSessionId: null,
    goalLoading: false,
    goalError: null,
    compactLoading: false,
  } as unknown as AppState;
}

type Actions = Omit<ComposerContextType, "state">;

function baseActions(overrides: Partial<Actions> = {}): Actions {
  return {
    getLatestAssistantContent: () => null,
    setStatus: () => undefined,
    sendMessage: async () => undefined,
    refreshTurnHistory: () => undefined,
    compactSession: async () => ({} as never),
    refreshGoal: async () => null,
    updateGoal: async () => undefined,
    clearGoal: async () => undefined,
    switchAgent: async () => undefined,
    switchModelPlan: async () => undefined,
    refreshAgents: async () => [],
    setWorkspaceDefaultAgent: async () => undefined,
    setWorkspaceDefaultModelPlan: async () => undefined,
    switchContentView: () => undefined,
    createSession: async () => undefined,
    renameSession: async () => undefined,
    updateUiSettings: async () => undefined,
    ...overrides,
  } as unknown as Actions;
}

async function mountComposer(state: AppState, actions: Actions, props?: React.ComponentProps<typeof Composer>): Promise<ReactTestRenderer> {
  let renderer: ReactTestRenderer | undefined;
  function Boundary({ children }: { children: React.ReactNode }) {
    const ref = useRef<ComposerStateSnapshot | null>(null);
    const snapshot = reuseComposerStateSnapshot(
      ref.current,
      selectComposerState(state, SCOPE_KEY),
    );
    ref.current = snapshot;
    const value = useMemo<ComposerContextType>(
      () => ({ ...actions, state: snapshot }),
      [snapshot],
    );
    return <ComposerContext.Provider value={value}>{children}</ComposerContext.Provider>;
  }
  act(() => {
    renderer = create(
      <WarmConfirmProvider>
        <Boundary>
          <Composer {...props} />
        </Boundary>
      </WarmConfirmProvider>,
    );
  });
  if (!renderer) {
    throw new Error("Composer 未渲染");
  }
  await settleComposerDraftReads();
  return renderer;
}

let restoreComposerGlobals = () => {};

function installComposerEnvironment(): void {
  const restoreGlobals = installComposerTestGlobals();
  const observe = spyOn(executionApi, "observeThreadExecution").mockResolvedValue(undefined);
  restoreComposerGlobals = () => {
    observe.mockRestore();
    restoreGlobals();
  };
}

afterEach(() => {
  restoreComposerGlobals();
  restoreComposerGlobals = () => {};
});

function typeInput(renderer: ReactTestRenderer, value: string): void {
  act(() => {
    renderer.root.findByProps({ id: "input" }).props.onChange({
      target: { value },
    });
  });
}

describe("Composer 提交闸门：同一次提交不得被重复触发", () => {
  test("同一事件循环内连按三次发送只提交一次", async () => {
    installComposerEnvironment();
    const sent: Array<{ content: string; policy: string }> = [];
    const renderer = await mountComposer(
      appState(),
      baseActions({
        sendMessage: async (content: string, _attachments, policy) => {
          sent.push({ content, policy: policy ?? "after_execution" });
        },
      }),
    );
    typeInput(renderer, "连按测试");

    const sendButton = () => renderer.root.findByProps({ id: "sendButton" });
    // 三次触发发生在同一次事件循环提交里：接纳回执尚未返回，
    // 三次回调拿到的是同一份闭包输入——正是真实浏览器里连按 Enter 的场景。
    await act(async () => {
      sendButton().props.onClick();
      sendButton().props.onClick();
      sendButton().props.onClick();
      await flushComposerPersistence();
    });

    expect(sent.length).toBe(1);
    expect(sent[0]).toEqual({ content: "连按测试", policy: "after_execution" });
    act(() => renderer.unmount());
  });

  test("Enter 连按三次同样只提交一次", async () => {
    installComposerEnvironment();
    const sent: string[] = [];
    const renderer = await mountComposer(
      appState(),
      baseActions({
        sendMessage: async (content: string) => {
          sent.push(content);
        },
      }),
    );
    typeInput(renderer, "回车连按");

    const pressEnter = () => {
      renderer.root.findByProps({ id: "input" }).props.onKeyDown({
        key: "Enter",
        keyCode: 13,
        shiftKey: false,
        ctrlKey: false,
        metaKey: false,
        altKey: false,
        nativeEvent: { isComposing: false },
        preventDefault: () => undefined,
        currentTarget: { selectionStart: 4, selectionEnd: 4 },
      });
    };
    await act(async () => {
      pressEnter();
      pressEnter();
      pressEnter();
      await flushComposerPersistence();
    });

    expect(sent.length).toBe(1);
    expect(sent[0]).toBe("回车连按");
    act(() => renderer.unmount());
  });

  test("提交成功后同样的内容可以再次排队（闸门不误挡合法排队）", async () => {
    installComposerEnvironment();
    const sent: string[] = [];
    const renderer = await mountComposer(
      appState(),
      baseActions({
        sendMessage: async (content: string) => {
          sent.push(content);
        },
      }),
    );

    typeInput(renderer, "排队消息");
    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
    });
    expect(sent.length).toBe(1);

    // 第二次是用户在生成中显式追加的同内容消息：属受支持的排队语义，
    // 闸门必须在上一笔落定后放行，不得把合法排队一并挡掉。
    typeInput(renderer, "排队消息");
    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
    });
    expect(sent.length).toBe(2);
    act(() => renderer.unmount());
  });

  test("提交失败回填后，同一内容的重试不被闸门挡住", async () => {
    installComposerEnvironment();
    const sent: string[] = [];
    let shouldFail = true;
    const renderer = await mountComposer(
      appState(),
      baseActions({
        sendMessage: async (content: string) => {
          sent.push(content);
          if (shouldFail) throw new Error("请求失败 500 : 上游不可用");
        },
      }),
    );

    typeInput(renderer, "重试内容");
    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
      await flushComposerPersistence();
    });
    expect(sent.length).toBe(1);
    const system = renderer.root.findByProps({ "data-status-section": "system" });
    expect(system.props["aria-label"]).toBe("提示 1");
    expect(system.props["aria-expanded"]).toBe(false);
    act(() => system.props.onClick());
    const detail = renderer.root.findByProps({ "data-status-panel": "system" });
    expect(detail.props.hidden).toBe(false);
    expect(detail.findAllByType("strong").some(heading => heading.children.includes("发送受阻"))).toBe(true);
    expect(detail.findAllByType("p").some(row => row.children.includes("请求失败 500 : 上游不可用"))).toBe(true);

    // 后端恢复后用户重发同一条：失败已回填并清空闸门，必须能发出去。
    shouldFail = false;
    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
      await flushComposerPersistence();
    });
    expect(sent.length).toBe(2);
    expect(renderer.root.findAllByProps({ "data-status-section": "system" })).toHaveLength(0);
    act(() => renderer.unmount());
  });

  test("冻结提交结果未知时不把原输入回填成可能重复发送的新操作", async () => {
    installComposerEnvironment();
    const sent: string[] = [];
    const renderer = await mountComposer(appState(), baseActions({
      sendMessage: async (content, _attachments, _policy, _skills, operationId, composerScope, _onFrozen, source) => {
        sent.push(content);
        await freezeMessageSubmission({ workspaceKey: WORKSPACE_KEY, sessionId: SESSION_ID, threadId: THREAD_ID }, {
          operation_id: operationId!, message: { role: "user", content },
          run: { mode: "single_agent", response_mode: "stream", async: true, delivery: "after_execution" },
        }, composerScope, source);
        throw new MessageSubmissionUnknownError(operationId!, new TypeError("连接在回执前中断"));
      },
    }));
    typeInput(renderer, "结果未知的输入");

    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
      await flushComposerPersistence();
    });

    expect(sent).toEqual(["结果未知的输入"]);
    expect(renderer.root.findByProps({ id: "input" }).props.value).toBe("");
    expect(renderer.root.findByProps({ id: "sendButton" }).props["aria-disabled"]).toBe(true);
    const pending = renderer.root.findAllByProps({ role: "listitem" }).filter(row => row.props["data-operation-id"]);
    expect(pending).toHaveLength(1);
    expect(pending[0].findAllByProps({ tooltip: "结果未知的输入" }).length).toBeGreaterThan(0);
    expect(renderer.root.findAllByProps({ "data-status-section": "system" })).toHaveLength(0);
    act(() => renderer.unmount());
  });

  test("提交被明确拒绝时默认草稿保留，拒绝详情由恢复入口展示", async () => {
    installComposerEnvironment();
    const renderer = await mountComposer(appState(), baseActions({
      sendMessage: async () => { throw new MessageSubmissionRejectedError("op_rejected", new Error("消息格式无效")); },
    }));
    typeInput(renderer, "被拒绝的输入");

    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
      await flushComposerPersistence();
    });

    expect(renderer.root.findByProps({ id: "input" }).props.value).toBe("被拒绝的输入");
    // 此替身只模拟返回；实际拒绝原因由恢复组件读取持久提交记录。
    expect(JSON.stringify(renderer.toJSON())).not.toContain("消息格式无效");
    act(() => renderer.unmount());
  });
});

test("Composer 在发送前区分选择指令、执行指令和未知指令", async () => {
  installComposerEnvironment();
  const titles: Array<string | undefined> = [];
  const sent: string[] = [];
  const state = appState();
  const renderer = await mountComposer(state, baseActions({
    createSession: async title => { titles.push(title); return state.currentSession!; },
    sendMessage: async content => { sent.push(content); },
  }));
  const input = () => renderer.root.findByType("textarea");
  const send = () => renderer.root.findAllByType("button").find(button => button.props.id === "sendButton")!;
  const hint = () => renderer.root.findAllByType("span")
    .find(element => element.props.role === "status" && element.props.className?.includes("composer-slash-status"))?.children;
  const pressEnter = () => act(() => input().props.onKeyDown({
    key: "Enter", nativeEvent: {}, preventDefault() {}, stopPropagation() {},
  }));
  try {
    typeInput(renderer, "/new");
    expect(hint()).toEqual(["Enter 选择 · /new"]);
    pressEnter();
    expect(input().props.value).toBe("/new ");
    expect(titles).toEqual([]);
    expect(hint()).toEqual(["Enter 执行 · /new"]);

    typeInput(renderer, "/NEW 输入的标题");
    expect(hint()).toEqual(["Enter 执行 · /new"]);
    expect(send().props["aria-label"]).toBe("执行指令");
    await act(async () => { send().props.onClick(); });
    expect(titles).toEqual(["输入的标题"]);
    expect(sent).toEqual([]);

    typeInput(renderer, "/init");
    expect(hint()).toEqual(["/init 暂未接入 Web 前端"]);
    typeInput(renderer, "/unknown-command 参数");
    expect(hint()).toEqual(["未找到指令"]);
    pressEnter();
    expect(input().props.value).toBe("/unknown-command 参数");
    expect(sent).toEqual([]);
    const notice = renderer.root.findByProps({ "data-status-section": "system" });
    expect(notice.props["aria-label"]).toBe("提示 1");
    expect(notice.props["aria-expanded"]).toBe(false);
    act(() => notice.props.onClick());
    const details = renderer.root.findByProps({ "data-status-panel": "system" });
    expect(details.props.hidden).toBe(false);
    expect(details.findByType("p").children).toEqual(["未知指令：/unknown-command"]);
    act(() => details.findByProps({ "aria-label": "关闭提示" }).props.onClick());
    expect(renderer.root.findAllByProps({ "data-status-section": "system" })).toHaveLength(0);
    expect(input().props.value).toBe("/unknown-command 参数");
    pressEnter();
    expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-expanded"]).toBe(false);

    typeInput(renderer, "普通聊天");
    expect(hint()).toBeUndefined();
    expect(send().props["aria-label"]).toBe("发送消息");
  } finally {
    act(() => renderer.unmount());
  }
});

test("缓存历史期间本地草稿保存失败仍有折叠提示", async () => {
  installComposerEnvironment();
  const renderer = await mountComposer(appState(), baseActions(), { status: {
    conversations: [], timeline: null, active: true,
    availability: { kind: "cached", message: "正在显示本机历史缓存" },
  } });
  try {
    const input = "草稿".repeat(50_001);
    await act(async () => typeInput(renderer, input));
    const notice = renderer.root.findByProps({ "data-status-section": "system" });
    expect(notice.props["aria-expanded"]).toBe(false);
    expect(renderer.root.findByType("textarea").props.value).toBe(input);
    act(() => notice.props.onClick());
    const detail = renderer.root.findByProps({ "data-status-panel": "system" });
    expect(detail.findByType("p").children.join("")).toContain("100000");
  } finally {
    act(() => renderer.unmount());
  }
});
