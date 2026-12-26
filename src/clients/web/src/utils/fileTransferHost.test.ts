import { afterEach, expect, test } from "bun:test";
import { createWorkspaceFileDownloadRequest } from "../api/workspaceFilesystem";
import { HttpRequestError, invalidateGatewayToken } from "../api/http";
import { gatewayWorkspaceKey } from "../api/workspaceIdentity";
import { browserFileTransferHost } from "./fileTransferHost";

const restoreFns: Array<() => void> = [];
afterEach(() => { for (const restore of restoreFns.splice(0)) restore(); });

test("原生下载交接刷新一次凭据，保持 owner，并把保存流程交给浏览器", async () => {
  const port = 48_685;
  invalidateGatewayToken(port);
  const originalFetch = globalThis.fetch;
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  let credentials = 0;
  const tokens: Array<string | null> = [];
  let clicked = 0;
  let removed = 0;
  const binding = "/api/gateway/files/download/0123456789abcdef0123456789abcdef";
  const anchor = { href: "", download: "", style: { display: "" },
    click() { clicked += 1; }, remove() { removed += 1; } };
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    baseURI: "http://127.0.0.1/",
    createElement(name: string) { expect(name).toBe("a"); return anchor; },
    body: { appendChild(value: unknown) { expect(value).toBe(anchor); } },
  } });
  const owner = { gatewayId: "gateway-download", workspaceId: "00000000-0000-4000-8000-000000000085" };
  const uri = `backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/files/root/file.txt`;
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://127.0.0.1");
    if (url.pathname === "/api/gateway/auth/local-credential") {
      return Response.json({ data: { token: ++credentials === 1 ? "old-token" : "new-token" } });
    }
    expect(url.pathname).toBe("/api/gateway/files/download-binding");
    expect(url.searchParams.get("path")).toBe(uri);
    const headers = new Headers(init?.headers);
    expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(owner.gatewayId);
    expect(headers.get("X-Backyard-Workspace-Id")).toBe(owner.workspaceId);
    tokens.push(headers.get("X-Local-Token"));
    return tokens.length === 1
      ? Response.json({ detail: "本机凭据过期" }, { status: 401, headers: { "X-Request-ID": "auth-rejected", "X-Backyard-Local-Auth-Rejected": "auth-rejected" } })
      : Response.json({ data: { url: binding }, request_id: "req-native-download" });
  }, { preconnect: originalFetch.preconnect });
  restoreFns.push(() => {
    globalThis.fetch = originalFetch;
    if (originalDocument) Object.defineProperty(globalThis, "document", originalDocument);
    else Reflect.deleteProperty(globalThis, "document");
  });

  const request = createWorkspaceFileDownloadRequest(port, uri, "fallback.txt", gatewayWorkspaceKey(owner));
  expect(credentials).toBe(0);
  await browserFileTransferHost.downloadWorkspaceFile(request);
  expect(credentials).toBe(2);
  expect(tokens).toEqual(["old-token", "new-token"]);
  expect(anchor.href).toBe(binding);
  expect(anchor.download).toBe("");
  expect(clicked).toBe(1);
  expect(removed).toBe(1);
});

test("下载失败保留统一 HTTP 错误的结构化详情与 request_id，不重试普通拒绝", async () => {
  const port = 48_686;
  invalidateGatewayToken(port);
  const originalFetch = globalThis.fetch;
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", { configurable: true, value: { baseURI: "http://127.0.0.1/" } });
  let downloads = 0;
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL) => {
    if (new URL(String(input), "http://127.0.0.1").pathname === "/api/gateway/auth/local-credential") {
      return Response.json({ data: { token: "valid-token" } });
    }
    downloads += 1;
    return Response.json({ detail: { reason: "没有下载权限" } }, {
      status: 403, headers: { "X-Request-ID": "req-download-denied" },
    });
  }, { preconnect: originalFetch.preconnect });
  restoreFns.push(() => {
    globalThis.fetch = originalFetch;
    if (originalDocument) Object.defineProperty(globalThis, "document", originalDocument);
    else Reflect.deleteProperty(globalThis, "document");
  });
  try {
    await browserFileTransferHost.downloadWorkspaceFile(createWorkspaceFileDownloadRequest(port, "file.txt", "file.txt"));
    throw new Error("下载失败不得伪造成功");
  } catch (error) {
    expect(error).toBeInstanceOf(HttpRequestError);
    expect((error as HttpRequestError).detail).toEqual({ reason: "没有下载权限" });
    expect((error as HttpRequestError).requestId).toBe("req-download-denied");
    expect((error as Error).message).not.toContain("[object Object]");
  }
  expect(downloads).toBe(1);
});
