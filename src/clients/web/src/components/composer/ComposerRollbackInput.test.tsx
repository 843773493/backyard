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
import Composer from "./Composer";
import { flushComposerPersistence, installComposerTestGlobals, settleComposerDraftReads } from "./composerTestFixtures";
import * as executionApi from "../../api/jobs";
import * as transfers from "../../api/workspaceFileTransfers";

const WORKSPACE_UUID = "00000000-0000-0000-0000-000000000001";
const WORKSPACE_ID = JSON.stringify(["gateway-test", WORKSPACE_UUID]);
const SESSION_ID = "session";
const THREAD_ID = "thr_00000000700070008000000000000001";
const SCOPE_KEY = `["gateway-test","${WORKSPACE_UUID}"]::${SESSION_ID}`;

const agent = (): Agent => ({
  agent_id: "default",
  name: "default",
  default_model_plan_id: "default",
  tools: [],
  capabilities: [],
  workspace_default: false,
}) as unknown as Agent;

function appState(sessionId: string = SESSION_ID): AppState {
  return {
    apiPort: 8014,
    activeGatewayWorkspaceId: WORKSPACE_ID,
    currentSession: {
      session_id: sessionId,
      thread_id: THREAD_ID,
      workspace_id: WORKSPACE_UUID,
      title: "回填不覆盖",
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    },
    currentSessionWorkspaceId: WORKSPACE_ID,
    threadSelection: { session_id: sessionId, thread_id: THREAD_ID, revision: 1,
      agent_id: "default", model_plan_id: "default" },
    contentView: "default",
    uiSettings: {
      layout: {},
      session_sidebar: {},
      workspace_file_tree: { expanded_paths_by_workspace: {} },
      gateway_console: { view: "routing" },
    },
    agents: [agent()],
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

async function mountComposer(actions: Actions, sessionId: string = SESSION_ID): Promise<ReactTestRenderer> {
  const state = appState(sessionId);
  function Boundary(): React.ReactElement {
    const ref = useRef<ComposerStateSnapshot | null>(null);
    const snapshot = reuseComposerStateSnapshot(
      ref.current,
      selectComposerState(state, `["gateway-test","${WORKSPACE_UUID}"]::${sessionId}`),
    );
    ref.current = snapshot;
    const value = useMemo<ComposerContextType>(
      () => ({ ...actions, state: snapshot }),
      [snapshot],
    );
    return (
      <ComposerContext.Provider value={value}>
        <Composer />
      </ComposerContext.Provider>
    );
  }
  let renderer: ReactTestRenderer | undefined;
  act(() => {
    renderer = create(
      <WarmConfirmProvider>
        <Boundary />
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

function inputValue(renderer: ReactTestRenderer): string {
  return renderer.root.findByProps({ id: "input" }).props.value;
}
function setInputValue(renderer: ReactTestRenderer, value: string): void {
  act(() => {
    renderer.root.findByProps({ id: "input" }).props.onChange({ target: { value } });
  });
}

describe("Composer 草稿保留：提交只释放已接纳的版本", () => {
  test("提交冻结写入失败时恢复输入，阻止发送前丢失草稿", async () => {
    installComposerEnvironment();
    let attempts = 0;
    const renderer = await mountComposer(baseActions({
      sendMessage: async () => {
        attempts += 1;
        throw new DOMException("本地提交记录写入失败", "QuotaExceededError");
      },
    }), "session_freeze_storage_failure");
    setInputValue(renderer, "必须保留的输入");

    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
      await flushComposerPersistence();
    });

    expect(attempts).toBe(1);
    expect(inputValue(renderer)).toBe("必须保留的输入");
    expect(JSON.stringify(renderer.toJSON())).toContain("本地提交记录写入失败");
    act(() => renderer.unmount());
  });

  test("在途失败保留默认草稿的新文字", async () => {
    installComposerEnvironment();
    let rejectSend: (error: unknown) => void = () => undefined;
    const renderer = await mountComposer(baseActions({
      sendMessage: () => new Promise<void>((_resolve, reject) => {
        rejectSend = reject;
      }),
    }), "session_rollback_input");

    setInputValue(renderer, "第一条");
    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
    });
    expect(inputValue(renderer)).toBe("第一条");

    // 第一条仍在途，用户已经输入了下一条（合支持的排队语义，输入框可继续用）。
    setInputValue(renderer, "第二条");

    await act(async () => {
      rejectSend(new Error("网络中断"));
      await flushComposerPersistence();
      await flushComposerPersistence();
    });

    expect(inputValue(renderer)).toBe("第二条");
    act(() => renderer.unmount());
  });

  test("在途失败保留默认草稿新加的附件和原引用", async () => {
    installComposerEnvironment();
    const committed = new Map<string, transfers.AttachmentTransferReceipt>();
    const upload = spyOn(transfers, "sendAttachmentTransfer").mockImplementation(async (
      _port, _workspaceId, operationId, file, _target, _signal, beforeWrite,
    ) => {
      beforeWrite?.();
      const receipt: transfers.AttachmentTransferReceipt = {
        operation_id: operationId, kind: "attachment", state: "committed",
        receipt_revision: 1, queue_seq: 1,
        result: { file_id: operationId, name: file.name, content_type: file.type },
      };
      committed.set(operationId, receipt);
      return receipt;
    });
    const read = spyOn(transfers, "getAttachmentTransfer").mockImplementation(async (_port, _workspaceId, operationId) => {
      const receipt = committed.get(operationId);
      if (!receipt) throw new Error("测试附件尚未提交");
      return receipt;
    });
    const observe = spyOn(transfers, "observeWorkspaceFileTransfers").mockReturnValue(() => {});
    const restoreEnvironment = restoreComposerGlobals;
    restoreComposerGlobals = () => {
      upload.mockRestore();
      read.mockRestore();
      observe.mockRestore();
      restoreEnvironment();
    };
    let rejectSend: (error: unknown) => void = () => undefined;
    const sentAttachmentNames: (string | null | undefined)[] = [];
    const renderer = await mountComposer(baseActions({
      sendMessage: (_content, attachments) => new Promise<void>((_resolve, reject) => {
        sentAttachmentNames.push(...(attachments ?? []).map(attachment => attachment.name));
        rejectSend = reject;
      }),
    }), "session_rollback_attachments");
    const pasteFile = async (name: string) => {
      await act(async () => {
        renderer.root.findByProps({ id: "input" }).props.onPaste({
          clipboardData: {
            files: [new File(["test"], name, { type: "text/plain" })],
            items: [],
          },
          preventDefault: () => undefined,
        });
        await flushComposerPersistence();
        await flushComposerPersistence();
      });
    };

    await pasteFile("a.txt");
    expect(JSON.stringify(renderer.toJSON())).toContain("a.txt");
    expect(renderer.root.findByProps({ id: "sendButton" }).props["aria-disabled"]).toBe(false);
    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
    });
    expect(sentAttachmentNames).toEqual(["a.txt"]);
    expect(JSON.stringify(renderer.toJSON())).toContain("a.txt");

    await pasteFile("b.txt");

    await act(async () => {
      rejectSend(new Error("网络中断"));
      await flushComposerPersistence();
      await flushComposerPersistence();
    });

    const rendered = JSON.stringify(renderer.toJSON());
    expect(rendered).toContain("b.txt");
    expect(rendered).toContain("a.txt");
    act(() => renderer.unmount());
  });
});
