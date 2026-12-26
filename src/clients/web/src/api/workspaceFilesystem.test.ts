import { afterEach, describe, expect, test } from "bun:test";
import {
  getWorkspaceFiles,
  readWorkspaceRawFile,
  getWorkspaceRawFileBlob,
  getWorkspaceRawFileMimeType,
  pasteWorkspaceFileEntries,
  uploadWorkspaceFileEntries,
} from "./workspaceFilesystem";

import { invalidateGatewayToken } from "./http";
import type { WorkspaceFileMutationIntent } from "../types/backend";
import { gatewayWorkspaceKey } from "./workspaceIdentity";
import { installSessionApiFetchMock, unwrapSessionApiFetch } from "./session/sessionApiFetchMock";

const OWNER = { gatewayId: "gateway-files", workspaceId: "00000000-0000-4000-8000-000000000061" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const ROOT = `backyard://workspace/${OWNER.workspaceId}/resources/files/root`;

const intent: WorkspaceFileMutationIntent = { client_operation_id: "op_00000000000040008000000000000001",
  client_sequence: 1, expected_directory_revision: 1, depends_on: [], created_by_operation_id: null,
  relative_child_path: "", directory_revision_from_operation_id: null, client_ref: "file-unit",
  directory_key: { workspace_id: OWNER.workspaceId, scope: "workspace", root: ROOT, path: ROOT + "/dest" } };

const originalFetch = globalThis.fetch;

/** 屏障由共享桩应答，只记录真正到达指定业务端点的请求。 */
function installFetchMock(respond: () => Response, pathname = "/api/v1/workspace/files"): string[] {
  const requests: string[] = [];
  installSessionApiFetchMock(({ path, method, init }) => {
    expect(path).toBe(pathname);
    const headers = new Headers(init?.headers);
    expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
    expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
    requests.push(`${method} ${path}`);
    return respond();
  }, { credentialToken: "files-token" });
  return requests;
}

afterEach(() => {
  unwrapSessionApiFetch();
});

describe("工作区文件列表 API 的 items 契约", () => {
  test("合法空数组正常返回并完成路径编码", async () => {
    const requests = installFetchMock(() => Response.json({
      data: { root_path: ROOT, path: ROOT + "/repo", items: [],
        directory_key: { workspace_id: OWNER.workspaceId, scope: "workspace", root: ROOT, path: ROOT + "/repo" }, directory_revision: 1 },
      request_id: "req-files-empty",
    }));

    await expect(getWorkspaceFiles(48_310, "/repo", WORKSPACE_KEY)).resolves
      .toMatchObject({ path: ROOT + "/repo", items: [] });
    expect(requests).toEqual(["GET /api/v1/workspace/files"]);
  });

  test("items 非数组：响亮失败而不是静默收敛为空列表", async () => {
    const requests = installFetchMock(() => Response.json({
      data: { root_path: "/", path: "/repo", items: "NOT-AN-ARRAY" },
      request_id: "req-files-broken-items",
    }));

    await expect(getWorkspaceFiles(48_311, "/repo", WORKSPACE_KEY)).rejects
      .toThrow("工作区文件列表响应 items 必须是数组");
    expect(requests).toEqual(["GET /api/v1/workspace/files"]);
  });

  test("items 为 null：响亮失败而不是被 ?? [] 静默吸收", async () => {
    const requests = installFetchMock(() => Response.json({
      data: { root_path: "/", path: "/repo", items: null },
      request_id: "req-files-null-items",
    }));

    await expect(getWorkspaceFiles(48_312, "/repo", WORKSPACE_KEY)).rejects
      .toThrow("工作区文件列表响应 items 必须是数组");
    expect(requests).toEqual(["GET /api/v1/workspace/files"]);
  });
});

describe("原文件 HEAD 的 MIME 契约", () => {
  test("保留完整 owner 与规范路径，只消费 MIME 响应头", async () => {
    const path = `backyard://${OWNER.gatewayId}/workspace/${OWNER.workspaceId}/resources/attachments/att_media/original/content`;
    const response = new Response("正文不得被消费", { headers: { "Content-Type": "Image/PNG; charset=binary" } });
    const controller = new AbortController();
    installSessionApiFetchMock(({ url, method, init }) => {
      const target = new URL(url);
      expect(target.pathname).toBe("/api/v1/workspace/files/raw");
      expect(target.searchParams.get("path")).toBe(path);
      expect(method).toBe("HEAD");
      expect(new Headers(init?.headers).get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
      expect(new Headers(init?.headers).get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
      expect(init?.signal?.aborted).toBe(false);
      return response;
    });
    await expect(getWorkspaceRawFileMimeType(48_330, path, WORKSPACE_KEY, controller.signal)).resolves.toBe("image/png");
    expect(response.bodyUsed).toBe(false);
  });

  test("调用方取消透传到原请求", async () => {
    const controller = new AbortController();
    let started!: () => void;
    const requested = new Promise<void>(resolve => { started = resolve; });
    installSessionApiFetchMock(({ init }) => new Promise<Response>((_resolve, reject) => {
      const signal = init?.signal;
      if (!signal) throw new Error("原请求未传取消信号");
      signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      started();
    }));
    const pending = getWorkspaceRawFileMimeType(48_332, ROOT + "/content", WORKSPACE_KEY, controller.signal);
    await requested;
    controller.abort(new Error("已取消原件 MIME 读取"));
    await expect(pending).rejects.toThrow("已取消原件 MIME 读取");
  });

  test("缺失 MIME 响亮失败，不自行推断正文类型", async () => {
    const requests = installFetchMock(() => new Response(null), "/api/v1/workspace/files/raw");
    await expect(getWorkspaceRawFileMimeType(48_331, ROOT + "/content", WORKSPACE_KEY)).rejects.toThrow("原文件响应缺少 MIME 类型");
    expect(requests).toEqual(["HEAD /api/v1/workspace/files/raw"]);
  });
});

describe("批量文件操作的条目上限前置校验", () => {
  test("上传超过 100 个文件时在发请求前失败并说明分批", async () => {
    let requests = 0;
    globalThis.fetch = Object.assign(async () => {
      requests += 1;
      return Response.json({ data: { token: "t" } });
    }, { preconnect: originalFetch.preconnect });
    const files = Array.from({ length: 101 }, (_, index) =>
      ({ file: new File(["x"], `f${index}.txt`), name: `f${index}.txt`, relativePath: `f${index}.txt` }));

    await expect(uploadWorkspaceFileEntries(48_320, "dest", files, intent)).rejects
      .toThrow("上传一次最多 100 项，当前 101 项，请分批操作");
    expect(requests).toBe(0);
  });

  test("上传恰好 100 个文件仍放行", async () => {
    const storage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: () => "upload-browser-unit",
    } });
    const requests = installFetchMock(() => Response.json({
      data: { operation_id: intent.client_operation_id, state: "queued", effect: "none" },
      request_id: "req-files-upload-100",
    }), "/api/v1/workspace/files/transfers");
    const files = Array.from({ length: 100 }, (_, index) =>
      ({ file: new File(["x"], `f${index}.txt`), name: `f${index}.txt`, relativePath: `f${index}.txt` }));

    try {
      await expect(uploadWorkspaceFileEntries(48_321, ROOT + "/dest", files, intent, WORKSPACE_KEY)).resolves
        .toMatchObject({ operation_id: intent.client_operation_id, state: "queued" });
      expect(requests).toEqual(["POST /api/v1/workspace/files/transfers"]);
    } finally {
      if (storage) Object.defineProperty(globalThis, "sessionStorage", storage);
      else Reflect.deleteProperty(globalThis, "sessionStorage");
    }
  });

  test("粘贴超过 100 个来源时在发请求前失败并说明分批", async () => {
    let requests = 0;
    globalThis.fetch = Object.assign(async () => {
      requests += 1;
      return Response.json({ data: { token: "t" } });
    }, { preconnect: originalFetch.preconnect });
    const sourcePaths = Array.from({ length: 101 }, (_, index) => `/clipboard/f${index}`);

    await expect(
      pasteWorkspaceFileEntries(48_322, "dest", { source_paths: sourcePaths, intent }),
    ).rejects.toThrow("粘贴一次最多 100 项，当前 101 项，请分批操作");
    expect(requests).toBe(0);
  });
});

describe("原文件逐块读取", () => {
  test("响应头前 401 沿统一屏障刷新一次，仍能完整读取正文", async () => {
    const port = 48_325;
    invalidateGatewayToken(port);
    let credentials = 0, requests = 0;
    globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (new URL(String(input)).pathname.endsWith("/local-credential")) {
        return Response.json({ data: { token: ++credentials === 1 ? "stale" : "fresh" } });
      }
      requests++;
      expect(init?.signal?.aborted).toBe(false);
      return new Headers(init?.headers).get("X-Local-Token") === "stale"
        ? Response.json({ detail: "本机凭据过期" }, { status: 401, headers: { "X-Request-ID": "auth-rejected", "X-Backyard-Local-Auth-Rejected": "auth-rejected" } })
        : new Response("完整正文");
    }, { preconnect: originalFetch.preconnect });
    const chunks: Uint8Array<ArrayBuffer>[] = [];
    await readWorkspaceRawFile(port, ROOT + "/refresh.txt", WORKSPACE_KEY, chunk => { chunks.push(new Uint8Array(chunk)); });
    expect(await new Blob(chunks).text()).toBe("完整正文");
    expect(credentials).toBe(2);
    expect(requests).toBe(2);
  });

  test("正文结束前就交付首块，Blob 沿同一链路保留 MIME", async () => {
    let body!: ReadableStreamDefaultController<Uint8Array>;
    installFetchMock(() => new Response(new ReadableStream({ start(controller) { body = controller; } }),
      { headers: { "Content-Type": "text/plain" } }), "/api/v1/workspace/files/raw");
    let first!: () => void;
    const seen = new Promise<void>(resolve => { first = resolve; });
    const chunks: number[][] = [];
    const reading = readWorkspaceRawFile(48_320, ROOT + "/stream.txt", WORKSPACE_KEY, chunk => {
      chunks.push([...chunk]); first();
    });
    // 等真实 API 发出请求，随后只交付首块，不关闭正文。
    while (!body) await new Promise(resolve => setTimeout(resolve, 0));
    body.enqueue(new Uint8Array([1, 2]));
    await seen;
    expect(chunks).toEqual([[1, 2]]);
    body.enqueue(new Uint8Array([3])); body.close();
    expect(await reading).toBe("text/plain");
    expect(chunks).toEqual([[1, 2], [3]]);
    installFetchMock(() => new Response(new TextEncoder().encode("中文🙂"), { headers: { "Content-Type": "text/plain" } }), "/api/v1/workspace/files/raw");
    const blob = await getWorkspaceRawFileBlob(48_321, ROOT + "/blob.txt", WORKSPACE_KEY);
    expect(await blob.text()).toBe("中文🙂"); expect(blob.type).toBe(new Blob([], { type: "text/plain" }).type);
  });

  test.each(["signal", "credential"])("%s 取消等待中的正文，并释放流", async kind => {
    let body!: ReadableStreamDefaultController<Uint8Array>;
    let cancelled = false;
    installFetchMock(() => new Response(new ReadableStream({
      start(controller) { body = controller; }, cancel() { cancelled = true; },
    })), "/api/v1/workspace/files/raw");
    const controller = new AbortController();
    const chunks: Uint8Array[] = [];
    const reading = readWorkspaceRawFile(48_322, ROOT + "/cancel.txt", WORKSPACE_KEY, chunk => { chunks.push(chunk); }, controller.signal);
    const result = reading.then(() => null, error => error);
    while (!body) await new Promise(resolve => setTimeout(resolve, 0));
    if (kind === "signal") controller.abort(); else invalidateGatewayToken(48_322);
    expect(await result).toMatchObject({ name: "AbortError" });
    expect(cancelled).toBe(true); expect(chunks).toEqual([]);
  });

  test("Range 必须得到 206，不能消费整文件冒充范围", async () => {
    const ranges: (string | null)[] = [];
    installSessionApiFetchMock(({ init }) => {
      ranges.push(new Headers(init?.headers).get("Range"));
      return new Response(new Uint8Array([9]), { status: 206 });
    });
    const chunks: number[][] = [];
    await readWorkspaceRawFile(48_323, ROOT + "/range.txt", WORKSPACE_KEY, chunk => { chunks.push([...chunk]); }, undefined, { start: 2, end: 2 });
    expect(ranges).toEqual(["bytes=2-2"]); expect(chunks).toEqual([[9]]);
    installFetchMock(() => new Response("whole"), "/api/v1/workspace/files/raw");
    await expect(readWorkspaceRawFile(48_324, ROOT + "/range.txt", WORKSPACE_KEY, () => {
      throw new Error("不得交付整文件");
    }, undefined, { start: 2 })).rejects.toThrow("字节范围");
  });
});
