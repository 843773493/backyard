import { gatewayWorkspaceKey } from "../workspaceIdentity";
import { afterEach, describe, expect, test } from "bun:test";
import { HttpRequestError } from "../http";
import {
  isSessionUnavailableError,
  forkSessionContext,
  getSessionForkSourcePoint,
  getSessionMainThread,
  listChildThreads,
  listSessions,
} from "./sessions";
import {
  installSessionApiFetchMock,
  unwrapSessionApiFetch,
} from "./sessionApiFetchMock";

function installFetchMock(
  respond: (init: RequestInit | undefined, url: string) => Response,
): void {
  installSessionApiFetchMock(({ init, url }) => respond(init, url), {
    credentialToken: "child-threads-token",
  });
}

afterEach(() => {
  unwrapSessionApiFetch();
});

describe("main thread API", () => {
  test("返回 catalog 冻结的 canonical thread 并编码 session id", async () => {
    let requestUrl = "";
    installFetchMock((_init, url) => {
      requestUrl = url;
      return Response.json({
        data: {
          session_id: "ses/owner",
          thread_id: "thr_00000000700070008000000000000001",
        },
        request_id: "req-main-thread",
      });
    });

    const result = await getSessionMainThread(48_310, "ses/owner", { gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" });

    expect(result.thread_id).toBe("thr_00000000700070008000000000000001");
    expect(requestUrl).toContain("/api/v1/sessions/ses%2Fowner/main-thread");
  });

  test("响应 owner 不匹配时直接失败", async () => {
    installFetchMock(() => Response.json({
      data: {
        session_id: "ses_other",
        thread_id: "thr_00000000700070008000000000000001",
      },
      request_id: "req-main-thread-mismatch",
    }));

    await expect(getSessionMainThread(48_311, "ses_owner", { gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" }))
      .rejects.toThrow("main thread 协议响应");
  });
});

describe("child thread 列表 API", () => {
  test("成功：返回 ChildThreadList 并携带工作区头与编码后的会话 id", async () => {
    let requestInit: RequestInit | undefined;
    let requestUrl = "";
    installFetchMock((init, url) => {
      requestInit = init;
      requestUrl = url;
      return Response.json({
        data: {
          parent_session_id: "ses/needs encoding", generation: "a", revision: 1, removed_thread_ids: [],
          items: [
            {
              thread_id: "thr_child_1",
              delegation_id: "del_child_1",
              title: "委派：修复构建",
              created_at: "2026-09-15T12:00:00Z",
              admission_state: "bound",
              sort_at: "2026-09-15T12:00:00Z",
              activity: { thread_id: "thr_child_1", status: "running", paused: false },
              subagent_type: "general-purpose",
            },
          ],
          total: 1,
        },
        request_id: "req-child-threads",
      });
    });

    const list = await listChildThreads(48_301, "ses/needs encoding", gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" }));
    expect(list.parent_session_id).toBe("ses/needs encoding");
    expect(list.total).toBe(1);
    expect(list.items[0]?.thread_id).toBe("thr_child_1");
    expect(list.items[0]?.admission_state).toBe("bound");
    expect(list.items[0]?.activity.status).toBe("running");
    expect(requestUrl).toContain(
      "/api/v1/sessions/ses%2Fneeds%20encoding/child-threads",
    );
    expect(new Headers(requestInit?.headers).get("X-Backyard-Workspace-Id"))
      .toBe("00000000-0000-4000-8000-000000000001");
  });

  test("协议状态未知时直接失败", async () => {
    installFetchMock(() => Response.json({
      data: {
        parent_session_id: "ses_parent", generation: "a", revision: 1, removed_thread_ids: [],
        items: [{
          thread_id: "thr_child_1",
          created_at: "2026-09-15T12:00:00Z",
          activity: { thread_id: "thr_child_1", status: "stalled", paused: false },
        }],
        total: 1,
      },
      request_id: "req-child-threads-invalid-status",
    }));

    await expect(
      listChildThreads(48_304, "ses_parent", gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" })),
    ).rejects.toThrow("Thread 活动协议值无效");
  });

  test("404：父会话不存在时透明抛出 HttpRequestError", async () => {
    installFetchMock(() => Response.json(
      { detail: "父会话不存在: ses_missing" },
      { status: 404, statusText: "Not Found" },
    ));

    try {
      await listChildThreads(48_302, "ses_missing", gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" }));
      throw new Error("listChildThreads 应当抛出错误");
    } catch (error: unknown) {
      expect(error).toBeInstanceOf(HttpRequestError);
      expect((error as HttpRequestError).status).toBe(404);
      expect((error as Error).message).toContain("父会话不存在");
    }
  });

  test("409：目录树异常时透明抛出 HttpRequestError", async () => {
    installFetchMock(() => Response.json(
      { detail: "会话目录索引异常" },
      { status: 409, statusText: "Conflict" },
    ));

    try {
      await listChildThreads(48_303, "ses_parent", gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" }));
      throw new Error("listChildThreads 应当抛出错误");
    } catch (error: unknown) {
      expect(error).toBeInstanceOf(HttpRequestError);
      expect((error as HttpRequestError).status).toBe(409);
    }
  });
});

describe("会话上下文 Fork API", () => {
  test("首次来源冻结保留展示 owner 和零 revision 的实际 query", async () => {
    let requestInit: RequestInit | undefined;
    let requestUrl = "";
    installFetchMock((init, url) => {
      requestInit = init;
      requestUrl = url;
      return Response.json({ data: {
        source_view_id: "view/display", source_view_revision: 0, anchor_item_id: "item/display",
      }, request_id: "req-fork-display-source" });
    });

    const point = await getSessionForkSourcePoint(48_309, "ses/display", {
      threadId: "thread/display", itemId: "item/display",
      sourceViewId: "view/display", sourceViewRevision: 0,
    }, gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000002" }));

    const url = new URL(requestUrl);
    expect(url.pathname).toBe("/api/v1/sessions/ses%2Fdisplay/fork-source-point");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      thread_id: "thread/display", item_id: "item/display",
      source_view_id: "view/display", source_view_revision: "0",
    });
    expect(new Headers(requestInit?.headers).get("X-Backyard-Workspace-Id"))
      .toBe("00000000-0000-4000-8000-000000000002");
    expect([point.source_view_id, point.source_view_revision, point.anchor_item_id])
      .toEqual(["view/display", 0, "item/display"]);
  });

  test("将冻结来源 item 与目标容器完整发送给后端", async () => {
    let requestInit: RequestInit | undefined;
    let requestUrl = "";
    installFetchMock((init, url) => {
      requestInit = init;
      requestUrl = url;
      return Response.json({ data: {}, request_id: "req-session-fork" });
    });

    const payload = {
      idempotency_key: "fork-request-1",
      source_uri: "backyard://workspace/ws_source/resources/session/ses_parent/thread/tid_source",
      source_view_id: "view-selected", source_view_revision: 4, anchor_item_id: "item-selected",
      mode: "view_prefix_fork" as const, anchor_mode: "inclusive" as const,
      target_container_uri: "backyard://workspace/ws_source/resources/session/ses_parent",
      creation_kind: "new_child_thread" as const, relationship: "detached" as const, resources: [],
    };
    await forkSessionContext(48_308, "ses parent", payload, gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" }));

    expect(requestUrl).toContain("/api/v1/sessions/ses%20parent/fork-context");
    expect(requestInit?.method).toBe("POST");
    expect(JSON.parse(String(requestInit?.body))).toEqual(payload);
    expect(new Headers(requestInit?.headers).get("X-Backyard-Workspace-Id"))
      .toBe("00000000-0000-4000-8000-000000000001");
  });
});

describe("会话列表 API 的 CursorPage 契约", () => {
  test("合法空页：items 为空数组正常返回，不伪造会话", async () => {
    installFetchMock(() => Response.json({
      data: { items: [], next_cursor: null, has_more: false },
      request_id: "req-sessions-empty",
    }));

    await expect(listSessions(48_305, gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" }))).resolves.toEqual({
      items: [],
      next_cursor: null,
      has_more: false,
    });
  });

  test("items 非数组：响亮失败而不是静默收敛为空页", async () => {
    installFetchMock(() => Response.json({
      data: { items: "NOT-AN-ARRAY", next_cursor: null, has_more: "yes" },
      request_id: "req-sessions-broken-items",
    }));

    await expect(listSessions(48_306, gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" }))).rejects
      .toThrow("会话列表响应 items 必须是数组，实际为 string");
  });

  test("data 为 null：信封层响亮失败，与 items 损坏行为一致", async () => {
    installFetchMock(() => Response.json({
      data: null,
      message: "boom",
      request_id: "req-sessions-null-data",
    }));

    await expect(listSessions(48_307, gatewayWorkspaceKey({ gateway_id: "gateway-test", workspace_id: "00000000-0000-4000-8000-000000000001" }))).rejects
      .toThrow("后端响应缺少 data 字段: boom");
  });
});


describe("会话删除确认", () => {
  for (const [status, detail, unavailable] of [
    [404, "Session not found", true],
    [409, { code: "session_deletion_pending", message: "会话正在删除" }, true],
    [409, { code: "snapshot_changed" }, false],
    [409, "session_deletion_pending", false],
    [500, { code: "session_deletion_pending" }, false],
  ] as const) {
    test(`${status} ${JSON.stringify(detail)} → ${unavailable}`, () => {
      expect(isSessionUnavailableError(new HttpRequestError(status, "", detail, "/sessions/test", null))).toBe(unavailable);
    });
  }
});
