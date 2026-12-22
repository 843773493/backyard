import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
useRealtimeSocket();
import { afterEach, describe, expect, test } from "bun:test";

import { streamWorkspaceFileEvents } from "../../api";
import type { WorkspaceFileChangeBatchDTO } from "../../protocol/jsonTypes";
import { gatewayWorkspaceKey } from "../workspaceIdentity";
import { installSessionApiFetchMock, unwrapSessionApiFetch } from "../session/sessionApiFetchMock";

const OWNER = { gatewayId: "gateway-file-events", workspaceId: "00000000-0000-4000-8000-000000000062" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const ROOT = `backyard://workspace/${OWNER.workspaceId}/resources/files/root`;

function installStreamBackend(respond: (init: RequestInit | undefined) => Response): string[] {
  const requests: string[] = [];
  installSessionApiFetchMock(({ path, method, init }) => {
    expect(path).toBe("/api/v1/workspace/files/events");
    const headers = new Headers(init?.headers);
    expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
    expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
    requests.push(`${method} ${path}`);
    return respond(init);
  });
  return requests;
}

function streamResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  return new Response(new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  }), {
    status: 200,
    headers: { "content-type": "application/x-ndjson" },
  });
}

afterEach(() => {
  unwrapSessionApiFetch();
});

describe("工作区文件实时订阅", () => {
  test("发送快捷路径并解析批量文件变化", async () => {
    const port = 48_101;
    let streamRequest: RequestInit | undefined;
    const requests = installStreamBackend((init) => {
      streamRequest = init;
      return streamResponse([
        '{"type":"heartbeat"}\n',
        JSON.stringify({ type: "event", event: "ready", id: null, data: {
          changes: [], directories: [], operation_ids: [], invalidated_roots: [ROOT], overflow: false,
        } }) + "\n",
        JSON.stringify({ type: "event", event: "changes", id: null, data: { overflow: false, directories: [],
          operation_ids: [], invalidated_roots: [], changes: [{ kind: "edit", path: `${ROOT}/a.ts` }] } }) + "\n",
      ]);
    });
    const batches: WorkspaceFileChangeBatchDTO[] = [];
    let readyRoots: readonly string[] = [];
    const controller = new AbortController();

    await streamWorkspaceFileEvents(port, [`${ROOT}/shortcut`], {
      workspaceId: WORKSPACE_KEY,
      signal: controller.signal,
      onBatch: (batch) => { batches.push(batch); controller.abort(); },
      onReady: (roots) => {
        readyRoots = roots;
      },
    });

    expect(JSON.parse(String(streamRequest?.body))).toEqual({ paths: [`${ROOT}/shortcut`] });
    expect(requests).toEqual(["POST /api/v1/workspace/files/events"]);
    expect(readyRoots).toEqual([ROOT]);
    expect(batches).toEqual([{
      overflow: false, directories: [], operation_ids: [], invalidated_roots: [],
      changes: [{ kind: "edit", path: `${ROOT}/a.ts` }],
    }]);
  });

  test("服务端监听错误会直接暴露", async () => {
    const port = 48_102;
    const requests = installStreamBackend(() => {
      return streamResponse([
        JSON.stringify({ type: "event", event: "error", id: null, data: {"message":"watch failed"} }) + "\n",
      ]);
    });

    await expect(streamWorkspaceFileEvents(port, [], { workspaceId: WORKSPACE_KEY })).rejects.toThrow("watch failed");
    expect(requests).toEqual(["POST /api/v1/workspace/files/events"]);
  });

  test("发送指定范围并交付目录版本", async () => {
    let init: RequestInit | undefined;
    const key = { workspace_id: OWNER.workspaceId, scope: "workspace", root: ROOT, path: `${ROOT}/src` };
    const batch = { changes: [], overflow: false, operation_ids: [], invalidated_roots: [],
      directories: [{ directory_key: key, directory_revision: 9, exists: true }] };
    const requests = installStreamBackend((requestInit) => {
      init = requestInit;
      return streamResponse([JSON.stringify({ type: "event", event: "changes", id: null, data: batch }) + "\n"]);
    });
    const batches: WorkspaceFileChangeBatchDTO[] = [];
    const controller = new AbortController();
    await streamWorkspaceFileEvents(48_103, [`${ROOT}/src`], {
      workspaceId: WORKSPACE_KEY, signal: controller.signal,
      onBatch: (value) => { batches.push(value); controller.abort(); },
    });
    expect(JSON.parse(String(init?.body))).toEqual({ paths: [`${ROOT}/src`] });
    expect(requests).toEqual(["POST /api/v1/workspace/files/events"]);
    expect(batches).toEqual([batch]);
  });
});
