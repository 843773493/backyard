import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { afterEach, describe, expect, spyOn, test } from "bun:test";
import React from "react";
import * as ReactDOM from "react-dom";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as gatewayApi from "../../gatewayApi";
import * as sessionApi from "../../api/session/sessions";
import * as catalogApi from "../../api/session/sessionCatalog";
import { ReportedError } from "../../utils/errorMessage";
import { HttpRequestError } from "../../api/http";
import type { GatewayRuntimeGroupRequest, GatewayWorkspace, SessionForkRequest, SessionForkResult, SessionForkSourcePoint } from "../../types/backend";
import SessionContextForkDialog from "../../components/overlays/SessionContextForkDialog";
import { useSessionCatalogActions } from "./useSessionCatalogActions";
import { setLocaleResources } from "../../../../shared/core/i18n/index.js";
import english from "../../../../shared/core/i18n/messages/en.json";
import chinese from "../../../../shared/core/i18n/messages/zh-cn.json";

const workspaceKey = (workspaceId: string) => gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: workspaceId });

/**
 * 会话目录编排链路的契约：新建会话只在没有激活工作区时才回退系统默认 home；
 * 重命名走对话框确认，失败文案必须可见；删除工作区必须等用户确认后才发起。
 */

interface MountOptions {
  activeGatewayWorkspaceId?: string | null;
  activeSessionId?: string | null;
  gatewayWorkspaces?: GatewayWorkspace[];
  confirmResult?: boolean;
  confirm?: () => Promise<boolean>;
  confirmResults?: boolean[];
  removalFailure?: Error | ((force: boolean) => Error | undefined);
  deleteSession?: Parameters<typeof useSessionCatalogActions>[0]["deleteSession"];
  renameSession?: Parameters<typeof useSessionCatalogActions>[0]["renameSession"];
  forkSessionContext?: Parameters<typeof useSessionCatalogActions>[0]["forkSessionContext"];
  onForkCreated?: Parameters<typeof useSessionCatalogActions>[0]["onForkCreated"];
  readSessionSelectionIntent?: () => number;
  renderForkDialog?: boolean;
}

const mountedRenderers: ReactTestRenderer[] = [];
const spies: Array<{ mockRestore: () => void }> = [];

afterEach(() => {
  for (const spy of spies.splice(0)) spy.mockRestore();
  for (const renderer of mountedRenderers.splice(0)) {
    act(() => renderer.unmount());
  }
  setLocaleResources("zh-cn", chinese);
});

function workspace(overrides: Partial<GatewayWorkspace>): GatewayWorkspace {
  return {
    gateway_id: "gateway-test",
    workspace_id: "ws",
    name: "工作区",
    system_default: false,
    connection_kind: "local",
    status: "ready",
    ...overrides,
  } as unknown as GatewayWorkspace;
}

function mountHook(options: MountOptions = {}) {
  const created: Array<[string | undefined, string | null | undefined, string | null | undefined]> = [];
  const activated: string[] = [];
  const removed: string[] = [];
  const removalRequests: Array<[string, GatewayRuntimeGroupRequest | undefined, boolean | undefined]> = [];
  const confirmations: Array<{ message: string; confirmText: string }> = [];
  const deleted: Array<[string, string | null | undefined]> = [];
  const renamed: Array<[string, string, string | null | undefined]> = [];
  const statuses: string[] = [];
  const errors: string[] = [];
  let renameShouldFail = false;
  let hook: ReturnType<typeof useSessionCatalogActions> | undefined;

  function Probe(): React.ReactNode {
    hook = useSessionCatalogActions({
      apiPort: 8014,
      activeGatewayWorkspaceId: "activeGatewayWorkspaceId" in options
        ? options.activeGatewayWorkspaceId!
        : workspaceKey("ws-active"),
      activeSessionId: "activeSessionId" in options
        ? options.activeSessionId!
        : "ses-active",
      gatewayWorkspaces: options.gatewayWorkspaces ?? [],
      confirm: async (input) => {
        confirmations.push(input);
        if (options.confirm) return options.confirm();
        return options.confirmResults?.[confirmations.length - 1] ?? options.confirmResult ?? true;
      },
      setStatus: (text) => statuses.push(text),
      onError: (text) => errors.push(text),
      activateGatewayWorkspace: async (workspaceId) => {
        activated.push(workspaceId);
      },
      createSession: async (title, workspaceId, folderId) => {
        created.push([title, workspaceId, folderId]);
        return {} as never;
      },
      openWorkspaceSession: async () => {},
      removeGatewayWorkspace: async (workspaceId, request, force) => {
        removed.push(workspaceId);
        removalRequests.push([workspaceId, request, force]);
        const failure = typeof options.removalFailure === "function"
          ? options.removalFailure(force ?? false)
          : !force ? options.removalFailure : undefined;
        if (failure) throw failure;
      },
      deleteSession: async (sessionId, workspaceId) => {
        deleted.push([sessionId, workspaceId]);
        await options.deleteSession?.(sessionId, workspaceId);
      },
      renameSession: async (sessionId, title, workspaceId, expectedRevision) => {
        renamed.push([sessionId, title, workspaceId]);
        if (renameShouldFail) {
          throw new Error("重命名被后端拒绝");
        }
        await options.renameSession?.(sessionId, title, workspaceId, expectedRevision);
      },
      forkSessionContext: options.forkSessionContext ?? (async () => { throw new Error("此目录测试未装配 fork"); }),
      onForkCreated: options.onForkCreated,
      readSessionSelectionIntent: options.readSessionSelectionIntent ?? (() => 0),
      setSessionParent: async () => {},
    });
    return options.renderForkDialog ? <SessionContextForkDialog state={hook.forkDialog} workspaces={options.gatewayWorkspaces ?? []}
      showWorkspaceMenu={() => () => {}} onCancel={hook.closeForkDialog} onSubmit={hook.submitForkDialog} onSelectionChange={hook.updateForkDialogSelection} /> : null;
  }

  let renderer: ReactTestRenderer | undefined;
  return {
    mount: async () => {
      await act(async () => {
        renderer = create(<Probe />);
      });
      mountedRenderers.push(renderer!);
    },
    hook: () => hook!,
    renderer: () => renderer!,
    created,
    activated,
    removed,
    removalRequests,
    confirmations,
    deleted,
    renamed,
    statuses,
    errors,
    setRenameShouldFail: (value: boolean) => {
      renameShouldFail = value;
    },
  };
}

describe("会话目录编排链路", () => {
  test("没有激活工作区时使用本机默认，不使用远端投影的默认工作区", async () => {
    const mounted = mountHook({
      activeGatewayWorkspaceId: null as unknown as undefined,
      gatewayWorkspaces: [
        workspace({ workspace_id: "ws-other" }),
        workspace({ workspace_id: "ws-remote", system_default: true, connection_kind: "remote_gateway" }),
        workspace({ workspace_id: "ws-selected", system_default: true }),
      ],
    });
    await mounted.mount();

    await act(async () => {
      await mounted.hook().createSessionInCatalog();
    });

    expect(mounted.created).toEqual([["新会话", workspaceKey("ws-selected"), undefined]]);
    // 当前没有激活工作区，创建前必须先把它激活成当前工作区。
    expect(mounted.activated).toEqual([workspaceKey("ws-selected")]);
  });

  test("没有激活或默认工作区时明确失败，不静默建到别处", async () => {
    const mounted = mountHook({
      activeGatewayWorkspaceId: null as unknown as undefined,
      gatewayWorkspaces: [workspace({ workspace_id: "ws-other" })],
    });
    await mounted.mount();

    await expect(mounted.hook().createSessionInCatalog()).rejects.toThrow(
      "未找到本机默认工作区",
    );
    expect(mounted.created).toEqual([]);
    expect(mounted.statuses).toEqual([
      "创建会话失败: 未找到本机默认工作区，无法创建会话",
    ]);
  });

  test("指定其它工作区和目录父节点时，先激活再在指定节点下创建", async () => {
    const mounted = mountHook({ activeGatewayWorkspaceId: workspaceKey("ws-active") });
    await mounted.mount();

    await act(async () => {
      await mounted.hook().createSessionInCatalog(workspaceKey("ws-remote"), "ses-parent");
    });

    expect(mounted.activated).toEqual([workspaceKey("ws-remote")]);
    expect(mounted.created).toEqual([["新会话", workspaceKey("ws-remote"), "ses-parent"]]);
  });

  test("重命名对话框：失败时错误留在对话框且不关闭", async () => {
    spies.push(spyOn(catalogApi, "readSessionNameSuggestionPolicy").mockResolvedValue({ enabled: false, revision: 1 }));
    const mounted = mountHook({ gatewayWorkspaces: [workspace({ workspace_id: "ws-1" })] });
    await mounted.mount();

    act(() => { void mounted.hook().openRenameDialog("ses-1", "旧标题", workspaceKey("ws-1")); });
    expect(mounted.hook().nameDialog).toEqual({
      sessionId: "ses-1",
      workspaceId: workspaceKey("ws-1"),
      initialTitle: "旧标题",
    });

    mounted.setRenameShouldFail(true);
    await act(async () => {
      mounted.hook().submitNameDialog("新标题");
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(mounted.renamed).toEqual([["ses-1", "新标题", workspaceKey("ws-1")]]);
    expect(mounted.hook().nameDialogError).toBe("重命名被后端拒绝");
    expect(mounted.hook().nameDialog).not.toBeNull();
    expect(mounted.hook().nameDialogSubmitting).toBe(false);
  });

  test("保存建议时将原目录版本交给写入方，成功后关闭对话框", async () => {
    const revisions: Array<number | undefined> = [];
    spies.push(spyOn(catalogApi, "readSessionNameSuggestionPolicy").mockResolvedValue({ enabled: true, revision: 7 }));
    const suggest = spyOn(catalogApi, "suggestSessionName").mockResolvedValue({ title: "新标题", task_id: "derived-suggestion" });
    spies.push(suggest);
    const mounted = mountHook({
      gatewayWorkspaces: [workspace({ workspace_id: "ws-1" })],
      renameSession: async (_sessionId, _title, _workspaceId, revision) => { revisions.push(revision); },
    });
    await mounted.mount();

    act(() => { void mounted.hook().openRenameDialog("ses-1", "旧标题", workspaceKey("ws-1")); });
    await act(async () => {
      await Promise.resolve();
    });
    const generate = mounted.hook().nameDialog?.suggest;
    expect(generate).toBeFunction();
    expect(suggest).not.toHaveBeenCalled();
    const proposed = await generate!(new AbortController().signal);
    expect(suggest.mock.calls[0][3].expected_revision).toBe(7);
    await act(async () => {
      mounted.hook().submitNameDialog(proposed.title, proposed.revision);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(mounted.hook().nameDialog).toBeNull();
    expect(mounted.renamed).toEqual([["ses-1", "新标题", workspaceKey("ws-1")]]);
    expect(revisions).toEqual([7]);
    expect(mounted.hook().sessionCatalogRefreshVersions.size).toBe(0);
  });

  test("重命名命令在原对话框取消后才释放，取消不写目录", async () => {
    const mounted = mountHook();
    await mounted.mount();
    let completed = false;
    act(() => { void mounted.hook().openRenameDialog("ses-1", "旧标题", workspaceKey("ws-1")).then(() => { completed = true; }); });
    await Promise.resolve();
    expect(completed).toBe(false);
    await act(async () => { mounted.hook().closeNameDialog(); });
    expect(completed).toBe(true);
    expect(mounted.renamed).toEqual([]);
  });

  test("重命名提交前身份失效保留原对话框，不能写入新身份", async () => {
    const mounted = mountHook();
    await mounted.mount();
    let valid = true;
    act(() => { void mounted.hook().openRenameDialog("ses-1", "旧标题", workspaceKey("ws-1"), () => {
      if (!valid) throw new Error("发起身份已失效");
    }); });
    valid = false;
    await act(async () => { mounted.hook().submitNameDialog("新标题"); });
    expect(mounted.renamed).toEqual([]);
    expect(mounted.hook().nameDialogError).toBe("发起身份已失效");
    expect(mounted.hook().nameDialog?.sessionId).toBe("ses-1");
  });

  test("已受理重命名仍等原 writer 结算，不因身份改变重放或撤销", async () => {
    let release!: () => void;
    const accepted = new Promise<void>(resolve => { release = resolve; });
    const mounted = mountHook({ renameSession: () => accepted });
    await mounted.mount();
    let valid = true, completed = false;
    act(() => { void mounted.hook().openRenameDialog("ses-1", "旧标题", workspaceKey("ws-1"), () => {
      if (!valid) throw new Error("身份失效");
    }).then(() => { completed = true; }); });
    await act(async () => { mounted.hook().submitNameDialog("新标题"); });
    valid = false;
    act(() => { mounted.hook().closeNameDialog(); });
    expect(completed).toBe(false);
    expect(mounted.hook().nameDialogSubmitting).toBe(true);
    await act(async () => { release(); });
    expect(completed).toBe(true);
    expect(mounted.renamed).toEqual([["ses-1", "新标题", workspaceKey("ws-1")]]);
    expect(mounted.hook().nameDialogError).toBeNull();
  });

  test("删除确认期间身份失效，不调用原 writer", async () => {
    let release!: (confirmed: boolean) => void;
    const mounted = mountHook({ confirm: () => new Promise(resolve => { release = resolve; }) });
    await mounted.mount();
    let valid = true;
    const pending = mounted.hook().removeSession("ses-1", "标题", workspaceKey("ws-1"), () => {
      if (!valid) throw new Error("删除发起身份已失效");
    });
    valid = false;
    await act(async () => { release(true); await pending; });
    expect(mounted.deleted).toEqual([]);
    expect(mounted.errors).toEqual([`删除会话失败 (${workspaceKey("ws-1")}/ses-1): 删除发起身份已失效`]);
  });

  test("删除命令只等待原 owner 结算，不额外刷新或重放", async () => {
    let release!: () => void;
    const accepted = new Promise<void>(resolve => { release = resolve; });
    const mounted = mountHook({ deleteSession: () => accepted });
    await mounted.mount();
    let completed = false;
    const pending = mounted.hook().removeSession("ses-1", "标题", workspaceKey("ws-1")).then(() => { completed = true; });
    await act(async () => { await Promise.resolve(); });
    expect(completed).toBe(false);
    await act(async () => { release(); await pending; });
    expect(completed).toBe(true);
    expect(mounted.deleted).toEqual([["ses-1", workspaceKey("ws-1")]]);
    expect(mounted.hook().sessionCatalogRefreshVersions.size).toBe(0);
  });

  test("删除工作区必须等用户确认后才发起", async () => {
    const declined = mountHook({ confirmResult: false });
    await declined.mount();
    await act(async () => {
      declined.hook().removeWorkspace(workspaceKey("ws-1"), "工作区一");
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(declined.removed).toEqual([]);

    const accepted = mountHook({ confirmResult: true });
    await accepted.mount();
    await act(async () => {
      accepted.hook().removeWorkspace(workspaceKey("ws-1"), "工作区一");
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(accepted.removed).toEqual([workspaceKey("ws-1")]);
  });

  test("owner 删除复合失败保留原反馈，提交前快照失败仍由 caller 显示", async () => {
    const managed = workspace({
      workspace_id: "ws-managed",
      managed: true,
      connection_kind: "local",
    });
    const repairFailure = new Error("删除已提交但目录排空失败");
    const refreshFailure = new Error("新活动工作区刷新失败");
    const ownerFailure = new AggregateError(
      [repairFailure, refreshFailure],
      `${repairFailure.message}；${refreshFailure.message}`,
    );
    const precommitFailure = new Error("读取工作区快照失败");
    const snapshot = spyOn(gatewayApi, "listGatewayWorkspaces")
      .mockResolvedValueOnce({ active_workspace: { gateway_id: "gateway-test", workspace_id: "ws-active" }, items: [managed] })
      .mockRejectedValueOnce(precommitFailure);
    spies.push(snapshot);
    const ownerFailureMount = mountHook({
      gatewayWorkspaces: [managed],
      removalFailure: ownerFailure,
    });
    await ownerFailureMount.mount();

    await act(async () => {
      ownerFailureMount.hook().removeWorkspace(workspaceKey("ws-managed"), "工作区");
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(ownerFailureMount.removed).toEqual([workspaceKey("ws-managed")]);
    expect(ownerFailureMount.statuses).toEqual([]);

    const precommitMount = mountHook({ gatewayWorkspaces: [managed] });
    await precommitMount.mount();

    await act(async () => {
      precommitMount.hook().removeWorkspace(workspaceKey("ws-managed"), "工作区");
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(precommitMount.confirmations).toEqual([]);
    expect(precommitMount.removed).toEqual([]);
    expect(precommitMount.statuses).toEqual([
      `移除工作区失败：${precommitFailure.message}`,
    ]);
    expect(precommitMount.errors).toEqual([
      `移除工作区失败（${workspaceKey("ws-managed")}）：${precommitFailure.message}`,
    ]);
    expect(ownerFailureMount.errors).toEqual([]);
  });

  test("删除会话确认后本地收敛，不再叠加强制刷新目录", async () => {
    const mounted = mountHook();
    await mounted.mount();

    await act(async () => {
      mounted.hook().removeSession("ses-1", "标题", workspaceKey("ws-1"));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(mounted.deleted).toEqual([["ses-1", workspaceKey("ws-1")]]);
    // §10.3 前端半边：删除成功路径 MUST NOT 无条件重拉会话列表或强制刷新目录树；
    // 会话列表已在 deleteSession 内本地收敛，目录树由会话集合派生的 sync key 驱动。
    expect(mounted.hook().sessionCatalogRefreshVersions.get(workspaceKey("ws-1"))).toBeUndefined();
  });

  test("删除会话外层提示保留排空修复与分支刷新两项失败", async () => {
    const repair = new Error("会话目录操作 op_repair 删除已提交但排空失败，需修复: 日期目录隔离失败");
    const refresh = new Error("父分支读取失败");
    const failure = new AggregateError([repair, refresh], `${repair.message}；目录分支刷新失败: ${refresh.message}`);
    const mounted = mountHook({ deleteSession: async () => { throw failure; } });
    await mounted.mount();
    await act(async () => {
      mounted.hook().removeSession("ses-1", "标题", workspaceKey("ws-1"));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mounted.deleted).toEqual([["ses-1", workspaceKey("ws-1")]]);
    expect(mounted.statuses[mounted.statuses.length - 1]).toBe(`删除会话失败: ${failure.message}`);
    expect(mounted.errors).toEqual([`删除会话失败 (${workspaceKey("ws-1")}/ses-1): ${failure.message}`]);
    expect(mounted.hook().sessionCatalogRefreshVersions.get(workspaceKey("ws-1"))).toBeUndefined();
  });

  test.each([false, true])("删除错误已报告后，新增回读失败仍须可见：%s", async (refreshReported) => {
    const repair = new ReportedError("目录排空失败");
    const refresh = refreshReported ? new ReportedError("父分支读取失败") : new Error("父分支读取失败");
    const failure = new AggregateError([repair, refresh], `${repair.message}；${refresh.message}`);
    const mounted = mountHook({ deleteSession: async () => { throw failure; } });
    await mounted.mount();
    await act(async () => {
      mounted.hook().removeSession("ses-source", "标题", workspaceKey("ws-source"));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mounted.errors).toEqual(refreshReported ? [] : [
      `删除会话失败 (${workspaceKey("ws-source")}/ses-source): ${failure.message}`,
    ]);
    expect(mounted.statuses[mounted.statuses.length - 1]).toBe(`删除会话失败: ${failure.message}`);
  });
});

describe("上下文分支候选与冻结重试", () => {
  const sourcePointFixture = (overrides: Partial<SessionForkSourcePoint> = {}): SessionForkSourcePoint => ({
    source_uri: "backyard://workspace/ws-source/resources/session/ses-source/threads/tid-source",
    source_view_id: "view-source", source_view_revision: 9, anchor_item_id: "item-source",
    child_container_uri: "backyard://workspace/ws-source/resources/session/ses-source",
    main_container_uri: "backyard://workspace/ws-source/resources/session",
    title: "用户来源名称-1", source_title: "用户来源名称", source_agent_id: "default", goal_available: false, resources: [], live_resources: [],
    resource_mode: "view_prefix_fork", resource_anchor_mode: "inclusive", ...overrides,
  });

  const forkRequest = (): SessionForkRequest => ({
    idempotency_key: "command-fork", source_uri: sourcePointFixture().source_uri,
    source_view_id: "view-source", source_view_revision: 9, anchor_item_id: "item-source",
    mode: "view_prefix_fork", anchor_mode: "inclusive", target_container_uri: sourcePointFixture().child_container_uri,
    creation_kind: "new_child_thread", relationship: "detached", resources: [],
  });

  test("命令沿原对话框等待取消，权威标题与精确child不依赖目录缓存", async () => {
    const read = spyOn(sessionApi, "getSessionForkSourcePoint").mockResolvedValue(sourcePointFixture());
    spies.push(read);
    const mounted = mountHook(); await mounted.mount();
    let completed = false;
    await act(async () => {
      void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source", { threadId: "tid-source" },
        { assertAccess() {} }).then(() => { completed = true; });
    });
    expect(completed).toBe(false);
    expect(mounted.hook().forkDialog!.sourcePoint?.source_title).toBe("用户来源名称");
    expect(read.mock.calls[0]).toEqual([8014, "ses-source", { threadId: "tid-source" }, workspaceKey("ws-source")]);
    await act(async () => { mounted.hook().closeForkDialog(); });
    expect(completed).toBe(true); expect(mounted.hook().forkDialog).toBeNull();
  });

  test("来源仍在读取时取消立即释放命令，迟到回执不重新显示", async () => {
    let finish!: (point: SessionForkSourcePoint) => void;
    const read = spyOn(sessionApi, "getSessionForkSourcePoint").mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    spies.push(read);
    const mounted = mountHook(); await mounted.mount();
    let completed = false;
    await act(async () => { void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source").then(() => { completed = true; }); });
    expect(mounted.hook().forkDialog!.loading).toBe(true);
    await act(async () => { mounted.hook().closeForkDialog(); });
    expect(completed).toBe(true); expect(mounted.hook().forkDialog).toBeNull();
    await act(async () => { finish(sourcePointFixture()); });
    expect(mounted.hook().forkDialog).toBeNull();
  });

  test("提交前身份失效留在原对话框，不冻结未接受请求或调用writer", async () => {
    const read = spyOn(sessionApi, "getSessionForkSourcePoint").mockResolvedValue(sourcePointFixture());
    spies.push(read);
    const submitted: SessionForkRequest[] = [];
    const mounted = mountHook({ forkSessionContext: async (_workspace, _source, request) => {
      submitted.push(request); throw new Error("不应调用writer");
    } });
    await mounted.mount();
    let invalidated = false;
    await act(async () => {
      void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source", {}, { assertAccess() {
        if (invalidated) throw new Error("访问凭据已改变");
      } });
    });
    invalidated = true;
    await act(async () => { await mounted.hook().submitForkDialog(forkRequest()); });
    expect(submitted).toEqual([]);
    expect(mounted.hook().forkDialog!.error).toBe("访问凭据已改变");
    expect(mounted.hook().forkDialog!.frozenRequest).toBeNull();
    await act(async () => { mounted.hook().closeForkDialog(); });
  });

  test("owner接受后身份改变不撤销或重放，等待原回执并拒绝替换和关闭", async () => {
    const read = spyOn(sessionApi, "getSessionForkSourcePoint").mockResolvedValue(sourcePointFixture());
    spies.push(read);
    let finish!: (result: SessionForkResult) => void;
    let selectionIntent = 0;
    const submitted: SessionForkRequest[] = [], opened: SessionForkResult[] = [];
    const mounted = mountHook({ forkSessionContext: async (_workspace, _source, request) => {
      selectionIntent += 1;
      submitted.push(request); return new Promise(resolve => { finish = resolve; });
    }, readSessionSelectionIntent: () => selectionIntent, onForkCreated: async (_workspace, result, intent) => {
      expect(intent).toBe(selectionIntent);
      opened.push(result);
    } });
    await mounted.mount();
    let invalidated = false, completed = false;
    await act(async () => {
      void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source", {}, { assertAccess() {
        if (invalidated) throw new Error("访问凭据已改变");
      } }).then(() => { completed = true; });
    });
    let pending!: Promise<void>;
    const request: SessionForkRequest = {
      ...forkRequest(), creation_kind: "new_session_main",
      target_container_uri: "backyard://gateway-remote/workspace/ws-target/resources/session",
    };
    await act(async () => { pending = mounted.hook().submitForkDialog(request); });
    invalidated = true;
    await act(async () => { mounted.hook().closeForkDialog(); });
    expect(mounted.hook().forkDialog!.submitting).toBe(true); expect(completed).toBe(false);
    await expect(mounted.hook().forkSession(workspaceKey("ws-other"), "other")).rejects.toThrow("正在提交");
    const point = sourcePointFixture();
    const sessionUri = "backyard://gateway-remote/workspace/ws-target/resources/session/ses-target";
    const result: SessionForkResult = {
      thread_id: "published-thread", thread_uri: `${sessionUri}/threads/published-thread`,
      title: "用户来源名称-1", resources: [], creation_kind: "new_session_main", target_gateway_id: "gateway-remote",
      source_uri: point.source_uri, source_view_id: point.source_view_id, source_view_revision: point.source_view_revision,
      anchor_item_id: point.anchor_item_id, mode: request.mode, goal_id: null,
      session: {
        session_id: "ses-target", thread_id: "published-thread", workspace_id: "ws-target",
        resource_identity: "session:ws-target:ses-target", uri: sessionUri, scope: "workspace",
        created_at: "2026-12-17T00:00:00Z", updated_at: "2026-12-17T00:00:00Z",
        title: "用户来源名称-1", title_source: "default", kind: "normal", archived_at: undefined,
      },
    };
    await act(async () => { finish(result); await pending; });
    expect(submitted).toEqual([request]); expect(opened).toEqual([result]);
    expect([...mounted.hook().sessionCatalogRefreshVersions]).toEqual([[JSON.stringify(["gateway-remote", "ws-target"]), 1]]);
    expect(completed).toBe(true); expect(mounted.hook().forkDialog).toBeNull();
  });

  test("来源读取迟到时保留身份错误，取消后不重新显示旧对话框", async () => {
    let finish!: (point: SessionForkSourcePoint) => void;
    const read = spyOn(sessionApi, "getSessionForkSourcePoint").mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    spies.push(read);
    const mounted = mountHook(); await mounted.mount();
    let invalidated = false, completed = false;
    await act(async () => {
      void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source", {}, { assertAccess() {
        if (invalidated) throw new Error("访问凭据已改变");
      } }).then(() => { completed = true; });
    });
    invalidated = true;
    await act(async () => { finish(sourcePointFixture()); });
    expect(mounted.hook().forkDialog!.error).toBe("访问凭据已改变");
    expect(mounted.hook().forkDialog!.sourcePoint).toBeNull(); expect(completed).toBe(false);
    await act(async () => { mounted.hook().closeForkDialog(); });
    expect(completed).toBe(true); expect(mounted.hook().forkDialog).toBeNull();
  });

  test("首次消息点击使用展示快照与来源 owner，409 不改取活动 head", async () => {
    const read = spyOn(sessionApi, "getSessionForkSourcePoint")
      .mockRejectedValue(new HttpRequestError(409, "Conflict",
        { message: "展示快照已失效", reason: "source-mismatch" }, "/api/v1/sessions/ses-source/fork-source-point", null));
    spies.push(read);
    const mounted = mountHook({ activeSessionId: "ses-other", activeGatewayWorkspaceId: workspaceKey("ws-other") });
    await mounted.mount();
    const selection = { threadId: "tid-source", turnId: "turn-source", sourceViewId: "view-display", sourceViewRevision: 8 };
    await act(async () => { void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source", selection); });
    expect(read.mock.calls).toEqual([[8014, "ses-source", selection, workspaceKey("ws-source")]]);
    expect(mounted.hook().forkDialog!.sourcePoint).toBeNull();
    expect(mounted.hook().forkDialog!.error).toContain("展示快照已失效");
    expect(mounted.hook().forkDialog!.sourceThreadId).toBe("tid-source");
  });

  test("范围与目标编辑拒绝迟到候选，读取期间禁止提交，失败后重试首次请求", async () => {
    let finishOld!: (value: SessionForkSourcePoint) => void;
    let finishCurrent!: (value: SessionForkSourcePoint) => void;
    const oldRead = new Promise<SessionForkSourcePoint>((resolve) => { finishOld = resolve; });
    const currentRead = new Promise<SessionForkSourcePoint>((resolve) => { finishCurrent = resolve; });
    const read = spyOn(sessionApi, "getSessionForkSourcePoint")
      .mockResolvedValueOnce(sourcePointFixture())
      .mockImplementationOnce(() => oldRead)
      .mockImplementationOnce(() => currentRead);
    spies.push(read);
    const submissions: SessionForkRequest[] = [];
    const mounted = mountHook({ forkSessionContext: async (_workspace, _source, request) => {
      submissions.push(request);
      throw new Error("目标暂时不可达");
    } });
    await mounted.mount();
    await act(async () => { void mounted.hook().forkSession(workspaceKey("ws-route"), "ses-source", {
      threadId: "tid-source", itemId: "item-source", sourceViewId: "view-source", sourceViewRevision: 9,
    }); });
    let pendingOld!: Promise<void>;
    let pendingCurrent!: Promise<void>;
    await act(async () => { pendingOld = mounted.hook().updateForkDialogSelection({ mode: "last_completed_turn_fork" }); });
    await act(async () => { pendingCurrent = mounted.hook().updateForkDialogSelection({ mode: "full_rollout_copy" }); });
    await act(async () => { await mounted.hook().updateForkDialogSelection({ targetContainerUri: "backyard://gateway-c/workspace/ws-target/resources/session" }); });
    expect(read.mock.calls).toHaveLength(3);
    const request: SessionForkRequest = {
      idempotency_key: mounted.hook().forkDialog!.idempotencyKey,
      source_uri: sourcePointFixture().source_uri, source_view_id: "view-source", source_view_revision: 9,
      anchor_item_id: null, mode: "full_rollout_copy", anchor_mode: "inclusive",
      target_container_uri: mounted.hook().forkDialog!.targetContainerUri,
      creation_kind: "new_session_main", relationship: "detached", resources: [],
    };
    await act(async () => { await mounted.hook().submitForkDialog(request); });
    expect(submissions).toEqual([]);
    const current = sourcePointFixture({ anchor_item_id: null, resource_mode: "full_rollout_copy", resources: [{
      resource_uri: "backyard://workspace/019d1b4a-1111-7000-8000-000000000001/resources/session/ses_526468c69b637b128bacbc68e83b284b/attachments/att_b7ce3abba40fd6a19282a0da38ea7c9d", name: "当前附件",
      content_type: "text/plain", availability: "available", required_for_context: false,
    }] });
    await act(async () => { finishCurrent(current); await pendingCurrent; });
    await act(async () => { finishOld(sourcePointFixture({ anchor_item_id: "item-completed", resource_mode: "last_completed_turn_fork" })); await pendingOld; });
    expect(mounted.hook().forkDialog!.sourcePoint).toBe(current);
    expect(mounted.hook().forkDialog!.targetContainerUri).toBe(request.target_container_uri);
    expect(read.mock.calls[2]![2]).toEqual({
      threadId: "tid-source", itemId: undefined, sourceViewId: "view-source", sourceViewRevision: 9,
      mode: "full_rollout_copy", anchorMode: "inclusive",
    });
    await act(async () => { await mounted.hook().submitForkDialog(request); });
    expect(mounted.hook().forkDialog!.error).toBe("目标暂时不可达");
    await act(async () => { await mounted.hook().submitForkDialog({ ...request, title: "迟到编辑" }); });
    expect(submissions).toEqual([request, request]);
    expect(submissions[0]).toBe(submissions[1]);
  });

  test("完整历史无需截止消息，切回前缀仍使用首次点击点", async () => {
    const read = spyOn(sessionApi, "getSessionForkSourcePoint")
      .mockResolvedValueOnce(sourcePointFixture())
      .mockResolvedValueOnce(sourcePointFixture({ anchor_item_id: null, resource_mode: "full_rollout_copy" }))
      .mockResolvedValueOnce(sourcePointFixture({ anchor_item_id: "item-completed", resource_mode: "last_completed_turn_fork" }))
      .mockResolvedValueOnce(sourcePointFixture());
    spies.push(read);
    const mounted = mountHook();
    await mounted.mount();
    await act(async () => { void mounted.hook().forkSession(workspaceKey("ws-route"), "ses-source", {
      itemId: "item-source", sourceViewId: "view-source", sourceViewRevision: 9,
    }); });
    await act(async () => { await mounted.hook().updateForkDialogSelection({ mode: "full_rollout_copy" }); });
    expect(mounted.hook().forkDialog!.sourcePoint!.anchor_item_id).toBeNull();
    await act(async () => { await mounted.hook().updateForkDialogSelection({ mode: "last_completed_turn_fork" }); });
    expect(mounted.hook().forkDialog!.sourcePoint!.anchor_item_id).toBe("item-completed");
    await act(async () => { await mounted.hook().updateForkDialogSelection({ mode: "view_prefix_fork" }); });
    expect(mounted.hook().forkDialog!.error).toBeNull();
    expect(read.mock.calls[3]![2]).toEqual({
      threadId: undefined, itemId: "item-source", sourceViewId: "view-source", sourceViewRevision: 9,
      mode: "view_prefix_fork", anchorMode: "inclusive",
    });
  });

  test("无默认锚点时显示冻结来源且拒绝前缀提交，允许显式完整历史", async () => {
    const read = spyOn(sessionApi, "getSessionForkSourcePoint")
      .mockResolvedValueOnce(sourcePointFixture({ anchor_item_id: null }))
      .mockResolvedValueOnce(sourcePointFixture({ anchor_item_id: null, resource_mode: "full_rollout_copy" }));
    spies.push(read);
    const submitted: SessionForkRequest[] = [];
    const mounted = mountHook({ forkSessionContext: async (_workspace, _source, request) => {
      submitted.push(request);
      throw new Error("保留原请求");
    } });
    await mounted.mount();
    await act(async () => { void mounted.hook().forkSession(workspaceKey("ws-route"), "ses-source"); });
    const request: SessionForkRequest = {
      idempotency_key: mounted.hook().forkDialog!.idempotencyKey, source_uri: sourcePointFixture().source_uri,
      source_view_id: "view-source", source_view_revision: 9, anchor_item_id: null,
      mode: "view_prefix_fork", anchor_mode: "inclusive", target_container_uri: sourcePointFixture().child_container_uri,
      creation_kind: "new_child_thread", relationship: "detached", resources: [],
    };
    await act(async () => { await mounted.hook().submitForkDialog(request); });
    expect(submitted).toEqual([]);
    expect(mounted.hook().forkDialog!.mode).toBe("view_prefix_fork");
    await act(async () => { await mounted.hook().updateForkDialogSelection({ mode: "full_rollout_copy" }); });
    expect(mounted.hook().forkDialog!.error).toBeNull();
    await act(async () => { await mounted.hook().submitForkDialog({ ...request, mode: "full_rollout_copy" }); });
    expect(submitted).toEqual([{ ...request, mode: "full_rollout_copy" }]);
  });

  test("前缀预览接受尾部推进的revision，保持显式view与锚点约束", async () => {
    const read = spyOn(sessionApi, "getSessionForkSourcePoint")
      .mockResolvedValueOnce(sourcePointFixture({ source_view_revision: 10 }))
      .mockResolvedValueOnce(sourcePointFixture({ source_view_revision: 11, resource_anchor_mode: "before" }))
      .mockResolvedValueOnce(sourcePointFixture({ source_view_id: "wrong-view", source_view_revision: 12, resource_anchor_mode: "inclusive" }));
    spies.push(read);
    const mounted = mountHook({});
    await mounted.mount();
    await act(async () => { void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source", {
      threadId: "tid-source", itemId: "item-source", sourceViewId: "view-source", sourceViewRevision: 9,
    }); });
    expect(mounted.hook().forkDialog!.error).toBeNull();
    expect(mounted.hook().forkDialog!.sourcePoint!.source_view_revision).toBe(10);
    await act(async () => { await mounted.hook().updateForkDialogSelection({ anchorMode: "before" }); });
    expect(mounted.hook().forkDialog!.error).toBeNull();
    expect(mounted.hook().forkDialog!.sourcePoint!.source_view_revision).toBe(11);
    expect(mounted.hook().forkDialog!.sourcePoint!.anchor_item_id).toBe("item-source");
    await act(async () => { await mounted.hook().updateForkDialogSelection({ anchorMode: "inclusive" }); });
    expect(mounted.hook().forkDialog!.error).toContain("附件候选回执与冻结的来源");
  });

  test("英文分支对话框翻译标签并保留用户名称、Thread身份和复制范围协议值", async () => {
    setLocaleResources("en", english);
    const priorWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
    const priorDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
    Object.defineProperty(globalThis, "window", { configurable: true, value: { addEventListener() {}, removeEventListener() {} } });
    Object.defineProperty(globalThis, "document", { configurable: true, value: { body: {} } });
    const portal = spyOn(ReactDOM, "createPortal").mockImplementation((children) => children as React.ReactPortal);
    spies.push(portal);
    const read = spyOn(sessionApi, "getSessionForkSourcePoint").mockImplementation(async (_port, _session, selection) => sourcePointFixture({
      resource_mode: selection?.mode ?? "view_prefix_fork",
      resource_anchor_mode: selection?.anchorMode ?? "inclusive",
      anchor_item_id: selection?.mode === "full_rollout_copy" ? null : "item-source",
    }));
    spies.push(read);
    const submitted: SessionForkRequest[] = [];
    const mounted = mountHook({ renderForkDialog: true, forkSessionContext: async (_workspace, _source, request) => {
      submitted.push(request);
      throw new Error("原始 writer 诊断");
    } });
    try {
      await mounted.mount();
      await act(async () => {
        void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source", { threadId: "tid-source" },
          { assertAccess() {} });
      });
      const paragraphs = mounted.renderer().root.findAllByType("p").map((paragraph) => paragraph.children
        .map((child) => typeof child === "string" ? child : child.children.join("")).join(""));
      expect(mounted.renderer().root.findByType("strong").children).toEqual(["用户来源名称"]);
      expect(paragraphs).toContain("Copy through ‘this history item’, including this item");
      expect(mounted.renderer().root.findAllByType("code")).toHaveLength(0);
      const name = mounted.renderer().root.findAllByType("input").find(input => input.props.autoFocus)!;
      expect(name.props.value).toBe("用户来源名称-1");
      await act(async () => { name.props.onChange({ target: { value: "用户原始名称" } }); });
      const range = () => mounted.renderer().root.findByProps({ "aria-label": "Copy range" });
      expect(range().props.value).toBe("view_prefix_fork");
      expect(range().findAllByType("option").find((option) => option.props.value === "full_rollout_copy")!.children)
        .toEqual(["Full Thread history"]);
      await act(async () => { range().props.onChange({ target: { value: "before_selected_message" } }); });
      expect(range().props.value).toBe("before_selected_message");
      expect(range().props.title).toContain("excluding, the selected message");
      expect(read.mock.calls[1]![2]).toMatchObject({ threadId: "tid-source", mode: "view_prefix_fork", anchorMode: "before" });
      await act(async () => { range().props.onChange({ target: { value: "full_rollout_copy" } }); });
      expect(range().props.value).toBe("full_rollout_copy");
      expect(read.mock.calls[2]![2]).toMatchObject({ threadId: "tid-source", mode: "full_rollout_copy", anchorMode: "inclusive" });
      await act(async () => { mounted.renderer().root.findByType("form").props.onSubmit({ preventDefault() {} }); });
      expect(submitted).toHaveLength(1);
      expect(submitted[0]).toMatchObject({ source_uri: sourcePointFixture().source_uri,
        source_view_id: "view-source", source_view_revision: 9, anchor_item_id: null,
        mode: "full_rollout_copy", anchor_mode: "inclusive", creation_kind: "new_child_thread", title: "用户原始名称" });
      expect(mounted.renderer().root.findByProps({ role: "alert" }).children).toEqual(["原始 writer 诊断"]);
    } finally {
      act(() => mounted.renderer().unmount());
      mountedRenderers.splice(mountedRenderers.indexOf(mounted.renderer()), 1);
      portal.mockRestore();
      if (priorWindow) Object.defineProperty(globalThis, "window", priorWindow); else Reflect.deleteProperty(globalThis, "window");
      if (priorDocument) Object.defineProperty(globalThis, "document", priorDocument); else Reflect.deleteProperty(globalThis, "document");
    }
  });

  test("真实分支对话框默认不关联，显选发送typed身份，部分失败打开目标并冻结原请求", async () => {
    const priorWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
    const priorDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
    Object.defineProperty(globalThis, "window", { configurable: true, value: { addEventListener() {}, removeEventListener() {} } });
    Object.defineProperty(globalThis, "document", { configurable: true, value: { body: {} } });
    // renderer 只替换 Portal 容器，选择、提交及错误展示仍由真实组件和 hook 执行。
    const portal = spyOn(ReactDOM, "createPortal").mockImplementation((children) => children as React.ReactPortal);
    spies.push(portal);
    const candidate = { resource_id: "term-live", workspace_id: "ws-source", kind: "terminal", retention_scope: "workspace",
      source_thread: { session_id: "ses-source", thread_id: "tid-source" }, thread_associations: [{ session_id: "ses-source", thread_id: "tid-source" }],
      owner_revision: 7, status: "running", reconciliation_status: "verified", available_actions: ["attach"], metadata: {},
      created_at: "2026-10-15T00:00:00Z", updated_at: "2026-10-15T00:00:00Z" };
    const read = spyOn(sessionApi, "getSessionForkSourcePoint").mockResolvedValue(sourcePointFixture({ live_resources: [candidate] }));
    spies.push(read);
    const submitted: SessionForkRequest[] = [];
    const opened: SessionForkResult[] = [];
    const result: SessionForkResult = {
      title: "用户来源名称-1",
      session: { session_id: "ses-source", workspace_id: "ws-source", resource_identity: "session:ws-source:ses-source",
        uri: sourcePointFixture().child_container_uri, scope: "workspace", title: "来源", archived_at: undefined, created_at: "2026-10-15T00:00:00Z", updated_at: "2026-10-15T00:00:00Z", title_source: "default", kind: "normal" },
      thread_id: "tid-published", thread_uri: "backyard://workspace/ws-source/resources/session/ses-source/threads/tid-published",
      target_gateway_id: "gateway_test",
      creation_kind: "new_child_thread", source_uri: sourcePointFixture().source_uri, source_view_id: "view-source", source_view_revision: 9,
      anchor_item_id: "item-source", mode: "view_prefix_fork", goal_id: null, resources: [{
        owner_reference: { kind: "terminal", resource_id: "term-live", workspace_id: "ws-source", expected_revision: 7 },
        owner_resource: candidate, action: "reuse_reference", availability: "unavailable", target_uri: null,
        operation_state: "dispatching", reason: "关联回执待核实",
      }],
    };
    const mounted = mountHook({ renderForkDialog: true, forkSessionContext: async (_workspace, _source, request) => {
      submitted.push(request);
      if (request.resources.length === 0) throw new Error("保留默认请求供检查");
      return result;
    }, onForkCreated: async (_workspace, created) => { opened.push(created); } });
    try {
      await mounted.mount();
      await act(async () => { void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source"); });
      const checkbox = () => mounted.renderer().root.findByProps({ "aria-label": "关联终端 term-live" });
      expect(checkbox().props.checked).toBe(false);
      await act(async () => { mounted.renderer().root.findByType("form").props.onSubmit({ preventDefault() {} }); });
      expect(submitted[0]!.resources).toEqual([]);
      await act(async () => { mounted.hook().closeForkDialog(); });
      await act(async () => { void mounted.hook().forkSession(workspaceKey("ws-source"), "ses-source"); });
      await act(async () => { checkbox().props.onChange({ target: { checked: true } }); });
      await act(async () => { mounted.renderer().root.findByType("form").props.onSubmit({ preventDefault() {} }); });
      const selected = submitted[1]!;
      expect(selected.resources).toEqual([{ action: "reuse_reference", owner_reference: {
        kind: "terminal", resource_id: "term-live", workspace_id: "ws-source", expected_revision: 7,
      } }]);
      expect(opened).toEqual([result]);
      expect(mounted.hook().sessionCatalogRefreshVersions.size).toBe(0);
      expect(mounted.hook().forkDialog!.frozenRequest).toBe(selected);
      expect(mounted.renderer().root.findByProps({ role: "alert" }).children.join("")).toContain("目标已创建（tid-published），运行资源关联失败或待核实：term-live：关联回执待核实");
      await act(async () => { mounted.renderer().root.findByType("form").props.onSubmit({ preventDefault() {} }); });
      expect(submitted[2]).toBe(selected);
      expect(mounted.hook().forkDialog!.idempotencyKey).toBe(selected.idempotency_key);
    } finally {
      act(() => mounted.renderer().unmount());
      mountedRenderers.splice(mountedRenderers.indexOf(mounted.renderer()), 1);
      portal.mockRestore();
      if (priorWindow) Object.defineProperty(globalThis, "window", priorWindow); else Reflect.deleteProperty(globalThis, "window");
      if (priorDocument) Object.defineProperty(globalThis, "document", priorDocument); else Reflect.deleteProperty(globalThis, "document");
    }
  });
});


describe("托管工作区目标级删除", () => {
  const members = [
    workspace({ workspace_id: "ws-a", name: "A", managed: true, connection_kind: "local", backend_generation: "generation-1", affected_workspace_ids: ["ws-a", "ws-b"] }),
    workspace({ workspace_id: "ws-b", name: "B", managed: true, connection_kind: "local", backend_generation: "generation-1", affected_workspace_ids: ["ws-a", "ws-b"] }),
  ];
  function snapshot() {
    const spy = spyOn(gatewayApi, "listGatewayWorkspaces").mockResolvedValue({ active_workspace: { gateway_id: "gateway-test", workspace_id: "ws-b" }, items: members });
    spies.push(spy);
    return spy;
  }
  const blocked = () => new HttpRequestError(409, "删除被阻塞", {
    gateway_id: "gateway-test", workspace_id: "ws-a", status: "blocked", backend_generation: "generation-1", affected_workspace_ids: ["ws-a"],
    blockers: [{ gateway_id: "gateway-test", workspace_id: "ws-a", kind: "job", resource_id: "job-a", detail: "Job 正在执行" }],
  }, "/api/gateway/workspaces/ws-a", null);
  test("safe 只请求移除目标，不发送整组确认", async () => {
    snapshot();
    const mounted = mountHook({ gatewayWorkspaces: members });
    await mounted.mount();
    await act(async () => { mounted.hook().removeWorkspace(workspaceKey("ws-a"), "A"); });
    expect(mounted.removalRequests).toEqual([[workspaceKey("ws-a"), undefined, undefined]]);
    expect(mounted.confirmations[0]?.message).not.toContain("ws-b");
  });
  test("safe 阻塞后单独确认 force，并原样保留已确认合同", async () => {
    const listed = snapshot();
    const mounted = mountHook({ gatewayWorkspaces: members, removalFailure: blocked(), confirmResults: [true, true] });
    await mounted.mount();
    await act(async () => { mounted.hook().removeWorkspace(workspaceKey("ws-a"), "A"); });
    expect(listed).toHaveBeenCalledTimes(1);
    expect(mounted.removalRequests.length).toBe(2);
    expect(mounted.removalRequests[0]?.[1]).toBeUndefined();
    expect(mounted.removalRequests[1]?.[1]).toEqual({
      expected_backend_generation: "generation-1", expected_workspace_ids: ["ws-a", "ws-b"],
    });
    expect(mounted.removalRequests[1]?.[2]).toBe(true);
    expect(mounted.confirmations[1]?.message).toContain("Job 正在执行");
    expect(mounted.confirmations[1]?.message).toContain("仅中断目标工作区的活动任务");
  });
  test("force 删除失败时由 owner 保持错误归属，caller 不二写通用失败状态", async () => {
    snapshot();
    const forceFailure = new Error("强制删除后活动工作区加载失败");
    const mounted = mountHook({
      gatewayWorkspaces: members,
      removalFailure: (force) => force ? forceFailure : blocked(),
      confirmResults: [true, true],
    });
    await mounted.mount();
    await act(async () => { mounted.hook().removeWorkspace(workspaceKey("ws-a"), "A"); });
    expect(mounted.removalRequests.map(([, , force]) => force)).toEqual([undefined, true]);
    expect(mounted.statuses).toEqual([]);
  });
  test("阻塞回执重复成员时拒绝 force 确认", async () => {
    snapshot();
    const duplicateMemberFailure = new HttpRequestError(409, "删除被阻塞", {
      gateway_id: "gateway-test",
      workspace_id: "ws-a",
      status: "blocked",
      backend_generation: "generation-1",
      affected_workspace_ids: ["ws-a", "ws-a"],
      blockers: [{ gateway_id: "gateway-test", workspace_id: "ws-a", kind: "job", resource_id: "job-a", detail: "Job 正在执行" }],
    }, "/api/gateway/workspaces/ws-a", null);
    const mounted = mountHook({
      gatewayWorkspaces: members,
      removalFailure: duplicateMemberFailure,
      confirmResults: [true, true],
    });
    await mounted.mount();

    await act(async () => { mounted.hook().removeWorkspace(workspaceKey("ws-a"), "A"); });

    expect(mounted.removalRequests).toHaveLength(1);
    expect(mounted.removalRequests[0]?.[2]).toBeUndefined();
    expect(mounted.confirmations).toHaveLength(1);
    expect(mounted.statuses).toEqual([
      "移除工作区失败：删除阻塞回执与已确认的 Backend 完整合同不匹配",
    ]);
  });
  test("取消 force 保留阻塞删除结果，陈旧409不触发 force", async () => {
    snapshot();
    const declined = mountHook({ gatewayWorkspaces: members, removalFailure: blocked(), confirmResults: [true, false] });
    await declined.mount();
    await act(async () => { declined.hook().removeWorkspace(workspaceKey("ws-a"), "A"); });
    expect(declined.removalRequests.length).toBe(1);
    const stale = mountHook({ gatewayWorkspaces: members, removalFailure: new HttpRequestError(409, "generation 已陈旧", "generation 已陈旧", "/api/gateway/workspaces/ws-a", null) });
    await stale.mount();
    await act(async () => { stale.hook().removeWorkspace(workspaceKey("ws-a"), "A"); });
    expect(stale.removalRequests.length).toBe(1);
    expect(stale.confirmations.length).toBe(1);
    expect(stale.statuses).toEqual([]);
  });
});
