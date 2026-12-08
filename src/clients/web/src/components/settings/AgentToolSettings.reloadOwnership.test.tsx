import { afterEach, describe, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";

import { invalidateGatewayToken } from "../../api/http";
import {
  apiSuccessResponse,
  installGatewayFetch,
  restoreGatewayTestEnvironment,
  type GatewayFetchRequest,
} from "../../tests/fixtures/session/gatewayEnvironment";
import { installComposerTestGlobals } from "../composer/composerTestFixtures";
import AgentToolSettings from "./AgentToolSettings";
import { type GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";

const OWNERS = [
  { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" },
  { gatewayId: "gateway_00000000000040008000000000000002", workspaceId: "00000000-0000-4000-8000-000000000001" },
];
const TARGETS = OWNERS.map(owner => ({ gateway_id: owner.gatewayId, workspace_id: owner.workspaceId }));

/**
 * 工具面板的 owner 归属契约。
 *
 * AgentToolSettings 的加载与进度观察都带着发起时的 owner（agentId / workspaceId）。
 * 这两个 prop 会在浮层保持打开时被外部改写（Gateway 状态刷新、另一窗口激活
 * 工作区等）。旧实现没有归属守卫：先发起的旧请求返回更晚时会覆盖新 owner 的
 * 状态，界面于是稳定显示另一个 Agent 的工具开关、或把旧工作区的测试进度写进
 * 新工作区。
 *
 */

let intervalCallbacks = new Map<number, () => void>();

let restoreComposerEnvironment = () => {};

function installComposerTestEnvironment(): void {
  invalidateGatewayToken(49_501);
  intervalCallbacks.clear();

  restoreComposerEnvironment = installComposerTestGlobals({
    port: 49_501,
    intervalController: {
      setInterval: (callback: () => void) => {
        const id = intervalCallbacks.size + 1;
        intervalCallbacks.set(id, callback);
        return id;
      },
      clearInterval: (id: number) => {
        intervalCallbacks.delete(id);
      },
    },
  });
}

afterEach(() => {
  restoreComposerTestEnvironment();
  restoreGatewayTestEnvironment();
});

function restoreComposerTestEnvironment(): void {
  restoreComposerEnvironment();
  restoreComposerEnvironment = () => {};
  intervalCallbacks.clear();
}

function modelPlanResponse(request: GatewayFetchRequest) {
  if (!request.path.endsWith("/model-plans")) return undefined;
  return apiSuccessResponse({
    workspace_id: OWNERS[0].workspaceId,
    plans: [],
    configured_models: [{
      model_ref: { provider_id: "test-provider", model_id: "default" },
      model: "test-model", custom_llm_provider: "openai", available: true,
    }],
  });
}

interface Deferred {
  resolve: (value: Response) => void;
}

/** 工具目录响应按 agent 分别受控：返回 pending 句柄供用例决定完成顺序。 */
function installToolCatalogFetch(catalogs: Record<string, Deferred>): void {
  installGatewayFetch((request: GatewayFetchRequest) => {
    const headers = new Headers(request.init?.headers);
    expect(headers.get("X-BoxTeam-Target-Gateway-Id")).toBe(OWNERS[0].gatewayId);
    expect(headers.get("X-BoxTeam-Workspace-Id")).toBe(OWNERS[0].workspaceId);
    if (request.path === "/api/v1/tools") {
      const agentId = new URL(request.url, "http://localhost").searchParams.get("agent_id");
      const deferred = agentId ? catalogs[agentId] : undefined;
      if (!deferred) return undefined;
      return new Promise<Response>((resolve) => {
        deferred.resolve = (value) => resolve(value);
      });
    }
    if (request.path === "/api/v1/tools/tests") {
      return apiSuccessResponse({ items: [], next_cursor: null, has_more: false });
    }
    if (request.path === "/api/v1/agents") {
      return apiSuccessResponse(["agent_a", "agent_b"].map(agent_id => ({
        agent_id, name: agent_id, model: "test-model", tools: [], capabilities: [],
        models: [{ model_ref: { provider_id: "test-provider", model_id: "default" }, model: "test-model", custom_llm_provider: "openai", available: true }],
      })));
    }
    return modelPlanResponse(request);
  }, { token: "tool-reload-token" });
}

function toolCatalogPayload(toolId: string) {
  return [{
    tool_id: toolId,
    name: toolId,
    origin: "builtin",
    description: `${toolId} description`,
    parameters: {},
    category: "general",
    group_id: toolId,
    group_name: toolId,
    kind: "default",
    execution_enabled: true,
    model_visible: true,
    test_supported: true,
    execution_locked: false,
    model_visibility_locked: false,
  }];
}

function toolTestRunPayload(runId: string, status: "queued" | "running" | "completed", progress = 0) {
  const completed = status === "completed" ? 1 : 0;
  return {
    run_id: runId,
    tool_name: "shared_tool",
    status,
    progress,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    repetitions: 1,
    models: [{
      model_ref: { provider_id: "test-provider", model_id: "default" },
      model: "test-model",
      status,
      total: 1,
      completed,
      passed: completed,
      failed: 0,
      model_calls: 0,
      reasoning_only_calls: 0,
      transient_retries: 0,
      success_rate: completed * 100,
    }],
    attempts: [],
  };
}

function findButton(renderer: ReactTestRenderer, className: string) {
  return renderer.root.find(
    (node) => node.type === "button"
      && String(node.props.className ?? "").includes(className),
  );
}

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

async function renderAndOpen(props: {
  agentId: string;
  target: GatewayWorkspaceRequestTarget;
}): Promise<ReactTestRenderer> {
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(
      <AgentToolSettings
        apiPort={49_501}
        agentId={props.agentId}
        target={props.target}
      />,
    );
  });
  await act(async () => {
    renderer.root.findByType("details").props.onToggle({ currentTarget: { open: true } });
  });
  await flush();
  return renderer;
}

async function confirmToolTest(renderer: ReactTestRenderer): Promise<void> {
  await act(async () => { findButton(renderer, "composer-tool-test-button").props.onClick(); });
  const testInputs = renderer.root.findAll((node) => node.type === "input");
  await act(async () => {
    testInputs[0]?.props.onChange({ target: { checked: true } });
    testInputs[1]?.props.onChange({ target: { value: "1" } });
    testInputs[2]?.props.onChange({ target: { checked: true } });
  });
  const confirm = renderer.root.find((node) => node.type === "button"
    && node.children.join("").includes("开始测试"));
  await act(async () => { confirm.props.onClick(); });
  await flush();
}

describe("工具目录加载的 owner 归属", () => {
  test("切换 Agent 后旧请求晚到不得覆盖新 Agent 的工具目录", async () => {
    installComposerTestEnvironment();
    const catalogs: Record<string, Deferred> = {
      agent_a: {} as Deferred,
      agent_b: {} as Deferred,
    };
    installToolCatalogFetch(catalogs);

    const renderer = await renderAndOpen({ agentId: "agent_a", target: TARGETS[0] });
    // agent_a 的目录请求此刻仍在途；外部把 Agent 切到 agent_b 并触发重新加载。
    await act(async () => {
      renderer.update(
        <AgentToolSettings
          apiPort={49_501}
          agentId="agent_b"
          target={TARGETS[0]}
        />,
      );
    });
    await flush();

    // 新 Agent 的目录先返回。
    await act(async () => {
      catalogs.agent_b.resolve(apiSuccessResponse(toolCatalogPayload("beta_tool")));
    });
    await flush();
    expect(JSON.stringify(renderer.toJSON())).toContain("beta_tool");

    // 旧 Agent 的目录后返回：必须被归属守卫丢弃。
    await act(async () => {
      catalogs.agent_a.resolve(apiSuccessResponse(toolCatalogPayload("alpha_tool")));
    });
    await flush();
    expect(JSON.stringify(renderer.toJSON())).not.toContain("alpha_tool");
    expect(JSON.stringify(renderer.toJSON())).toContain("beta_tool");
    act(() => renderer.unmount());
    restoreComposerTestEnvironment();
  });
});

function readyResponse(run: ReturnType<typeof toolTestRunPayload> | object): Response {
  return new Response('event: ready\ndata: ' + JSON.stringify(run) + '\n\n', {
    headers: { "Content-Type": "text/event-stream" },
  });
}

describe("工具测试进度的 owner 归属", () => {
  test("切换工作区后丢弃旧观察读入的进度", async () => {
    installComposerTestEnvironment();
    const catalogs: Record<string, Deferred> = { agent_a: {} as Deferred };
    const runObservation: Deferred = { resolve: () => undefined };
    let runObservationRequests = 0;

    installGatewayFetch((request: GatewayFetchRequest) => {
      const headers = new Headers(request.init?.headers);
      expect(headers.get("X-BoxTeam-Workspace-Id")).toBe(OWNERS[0].workspaceId);
      expect(OWNERS.some(owner => owner.gatewayId === headers.get("X-BoxTeam-Target-Gateway-Id"))).toBe(true);
      if (request.path === "/api/v1/tools") {
        return new Promise<Response>((resolve) => {
          catalogs.agent_a.resolve = resolve;
        });
      }
      if (request.path === "/api/v1/tools/tests") {
        return apiSuccessResponse({ items: [], next_cursor: null, has_more: false });
      }
      if (request.path === "/api/v1/tools/alpha_tool/tests") {
        return apiSuccessResponse({
          run_id: "tooltest_1",
          tool_name: "alpha_tool",
          status: "running",
          progress: 10,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          repetitions: 1,
          models: [],
          attempts: [],
        });
      }
      if (request.path === "/api/v1/tools/tests/tooltest_1/events") {
        expect(headers.get("X-BoxTeam-Target-Gateway-Id")).toBe(OWNERS[0].gatewayId);
        runObservationRequests += 1;
        return new Promise<Response>((resolve) => {
          runObservation.resolve = resolve;
        });
      }
      return modelPlanResponse(request);
    }, { token: "tool-observe-token" });

    const renderer = await renderAndOpen({ agentId: "agent_a", target: TARGETS[0] });
    await act(async () => {
      catalogs.agent_a.resolve(apiSuccessResponse(toolCatalogPayload("alpha_tool")));
    });
    await flush();

    await act(async () => {
      findButton(renderer, "composer-tool-test-button").props.onClick();
    });
    const testInputs = renderer.root.findAll((node) => node.type === "input");
    await act(async () => {
      testInputs[0]?.props.onChange({ target: { checked: true } });
      testInputs[1]?.props.onChange({ target: { value: "1" } });
      testInputs[2]?.props.onChange({ target: { checked: true } });
    });
    const confirm = renderer.root.find((node) => node.type === "button"
      && node.children.join("").includes("开始测试"));
    await act(async () => { confirm.props.onClick(); });
    await flush();

    expect(runObservationRequests).toBe(1);
    expect(intervalCallbacks.size).toBe(0);

    // 切到另一 Gateway 的同 UUID 工作区，旧观察仍在等响应头。
    await act(async () => {
      renderer.update(
        <AgentToolSettings
          apiPort={49_501}
          agentId="agent_a"
          target={TARGETS[1]}
        />,
      );
    });
    await flush();

    await act(async () => {
      runObservation.resolve(readyResponse({
        run_id: "tooltest_1",
        tool_name: "alpha_tool",
        status: "completed",
        progress: 100,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
        repetitions: 1,
        models: [{
          model_ref: { provider_id: "p", model_id: "default" },
          model: "m",
          status: "completed",
          total: 7,
          completed: 7,
          passed: 7,
          failed: 0,
          model_calls: 0,
          reasoning_only_calls: 0,
          transient_retries: 0,
          success_rate: 100,
        }],
        attempts: [],
      }));
    });
    await flush();

    const html = JSON.stringify(renderer.toJSON());
    expect(html).not.toContain("成功率 100% · 7/7 通过");
    expect(html).not.toContain("测试进度读取失败");
    act(() => renderer.unmount());
    restoreComposerTestEnvironment();
  });

  test("Agent和工作区切换后，旧测试启动回执不得进入当前控制面", async () => {
    installComposerTestEnvironment();
    let resolveStart!: (value: Response) => void;
    let startRequest: GatewayFetchRequest | undefined;
    let renderer!: ReactTestRenderer;
    installGatewayFetch((request) => {
      const headers = new Headers(request.init?.headers);
      if (request.path === "/api/v1/tools") return apiSuccessResponse(toolCatalogPayload("shared_tool"));
      if (request.path === "/api/v1/tools/tests") {
        return apiSuccessResponse({ items: [], next_cursor: null, has_more: false });
      }
      if (request.path === "/api/v1/tools/shared_tool/tests" && request.method === "POST") {
        startRequest = request;
        return new Promise<Response>((resolve) => { resolveStart = resolve; });
      }
      return modelPlanResponse(request);
    }, { token: "tool-start-owner-token" });

    renderer = await renderAndOpen({ agentId: "agent_a", target: TARGETS[0] });
    await confirmToolTest(renderer);
    expect(startRequest).toBeDefined();
    const originalHeaders = new Headers(startRequest?.init?.headers);
    expect(originalHeaders.get("X-BoxTeam-Target-Gateway-Id")).toBe(OWNERS[0].gatewayId);
    expect(originalHeaders.get("X-BoxTeam-Workspace-Id")).toBe(OWNERS[0].workspaceId);
    expect(JSON.parse(String(startRequest?.init?.body)).agent_id).toBe("agent_a");

    await act(async () => {
      renderer.update(
        <AgentToolSettings
          apiPort={49_501}
          agentId="agent_b"
          target={TARGETS[1]}
        />,
      );
    });
    await flush();
    expect(JSON.stringify(renderer.toJSON())).toContain("shared_tool");

    await act(async () => { resolveStart(apiSuccessResponse(toolTestRunPayload("tooltest_old_owner", "queued"))); });
    await flush();
    const html = JSON.stringify(renderer.toJSON());
    expect(html).not.toContain("等待测试");
    expect(html).not.toContain("进度 0%");
    expect(html).not.toContain("已启动");
    act(() => renderer.unmount());
  });

  test("关闭观察取消读取，新页面按原 ID 继续观察", async () => {
    installComposerTestEnvironment();
    let observations = 0;
    let cancelled = false;
    const running = toolTestRunPayload("tooltest_same_agent", "running", 25);
    installGatewayFetch((request) => {
      const headers = new Headers(request.init?.headers);
      expect(headers.get("X-BoxTeam-Target-Gateway-Id")).toBe(OWNERS[0].gatewayId);
      expect(headers.get("X-BoxTeam-Workspace-Id")).toBe(OWNERS[0].workspaceId);
      if (request.path === "/api/v1/tools") return apiSuccessResponse(toolCatalogPayload("shared_tool"));
      if (request.path === "/api/v1/tools/tests") {
        return apiSuccessResponse({ items: [running], next_cursor: null, has_more: false });
      }
      if (request.path === "/api/v1/tools/tests/tooltest_same_agent/events") {
        observations += 1;
        if (observations === 1) {
          return new Response(new ReadableStream({ cancel: () => { cancelled = true; } }), {
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        return readyResponse(toolTestRunPayload("tooltest_same_agent", "completed", 100));
      }
      return modelPlanResponse(request);
    }, { token: "tool-resume-owner-token" });

    const firstPage = await renderAndOpen({ agentId: "agent_a", target: TARGETS[0] });
    expect(intervalCallbacks.size).toBe(0);
    await act(async () => { firstPage.root.findByType("details").props.onToggle({ currentTarget: { open: false } }); });
    await flush();
    expect(intervalCallbacks.size).toBe(0);
    expect(cancelled).toBe(true);
    act(() => firstPage.unmount());

    const newPage = await renderAndOpen({ agentId: "agent_a", target: TARGETS[0] });
    expect(intervalCallbacks.size).toBe(0);
    expect(observations).toBe(2);
    expect(JSON.stringify(newPage.toJSON())).toContain("100%");
    act(() => newPage.unmount());
    expect(intervalCallbacks.size).toBe(0);
  });
});
