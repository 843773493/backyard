import { afterEach, describe, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";

import {
  WorkspaceFileReferenceProvider,
  useWorkspaceFileReferenceContext,
  type WorkspaceFileReferenceResolution,
} from "./WorkspaceFileReferenceContext";
import { restoreGlobalDescriptor } from "../../tests/testGlobals";
import MarkdownContent from "../chat/MarkdownContent";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";

const port = 49_601;
const OWNER = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const workspaceRoot = `boxteam://workspace/${OWNER.workspaceId}/resources/files/root`;

const originalFetch = globalThis.fetch;
const originalWindowDescriptor = Object.getOwnPropertyDescriptor(
  globalThis,
  "window",
);

afterEach(() => {
  globalThis.fetch = originalFetch;
  restoreGlobalDescriptor("window", originalWindowDescriptor);
});

function installWindow(): void {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      location: { port: String(port), origin: `http://127.0.0.1:${port}` },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    },
  });
}

/**
 * 安装只认领本机凭据的 fetch mock；内容接口由 handler 决定。
 * 未预期请求一律响亮抛出，避免静默返回伪响应掩盖真实调用。
 */
function installBackend(
  content: (url: URL) => Response,
): { contentPaths: string[]; listingPaths: string[]; metadataPaths: string[]; referencePaths: string[] } {
  const contentPaths: string[] = [];
  const listingPaths: string[] = [];
  const metadataPaths: string[] = [];
  const referencePaths: string[] = [];
  globalThis.fetch = Object.assign(
    async (...args: Parameters<typeof fetch>) => {
      const [input, init] = args;
      const url = new URL(String(input), `http://127.0.0.1:${port}`);
      if (url.pathname.startsWith("/api/v1/")) {
        const headers = new Headers(init?.headers);
        expect(headers.get("X-BoxTeam-Target-Gateway-Id")).toBe(OWNER.gatewayId);
        expect(headers.get("X-BoxTeam-Workspace-Id")).toBe(OWNER.workspaceId);
      }
      if (url.pathname === "/api/gateway/auth/local-credential") {
        return Response.json({
          code: 0,
          message: "ok",
          request_id: "req_local_credential",
          data: { token: "test-token" },
        });
      }
      if (url.pathname === "/api/v1/workspace/files") {
        const path = url.searchParams.get("path") ?? "";
        listingPaths.push(path);
        const listed = path || workspaceRoot;
        return Response.json({
          code: 0,
          message: "ok",
          request_id: "req_files",
          data: {
            path: listed,
            directory_key: { workspace_id: OWNER.workspaceId, scope: "workspace", root: workspaceRoot, path: listed },
            directory_revision: 1,
            items: path ? [] : [
              { name: ".boxteam", path: `${workspaceRoot}/.boxteam`, kind: "directory", has_children: true },
              {
                name: "broken.ts",
                path: `${workspaceRoot}/broken.ts`,
                kind: "file",
                has_children: false,
                size: 10,
                modified_at: null,
              },
            ],
            next_cursor: null,
          },
        });
      }
      if (url.pathname === "/api/v1/workspace/files/content") {
        contentPaths.push(url.searchParams.get("path") ?? "");
        return content(url);
      }
      if (url.pathname === "/api/v1/workspace/files/raw" && init?.method === "HEAD") {
        const path = url.searchParams.get("path") ?? "";
        metadataPaths.push(path);
        return new Response(null, path === "broken.ts" ? { status: 404 } : { headers: { "Content-Type": "text/plain" } });
      }
      if (url.pathname === "/api/v1/workspace/files/references") {
        const { paths } = JSON.parse(String(init?.body));
        referencePaths.push(...paths);
        return Response.json({ code: 0, message: "ok", request_id: "req_references", data: { uris: paths } });
      }
      throw new Error(`Unexpected request: ${url.pathname}`);
    },
    { preconnect: originalFetch.preconnect },
  );
  return { contentPaths, listingPaths, metadataPaths, referencePaths };
}

interface Harness {
  renderer: ReactTestRenderer;
  resolve: (target: string) => Promise<WorkspaceFileReferenceResolution>;
  copyReferenceUri: (target: string) => Promise<void>;
}

async function renderProvider(onCopyUri: (uri: string) => Promise<void> = async () => {}): Promise<Harness> {
  const holder: {
    context: ReturnType<typeof useWorkspaceFileReferenceContext>;
  } = { context: null };
  function Capture(): null {
    holder.context = useWorkspaceFileReferenceContext();
    return null;
  }
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(
      <WorkspaceFileReferenceProvider
        apiPort={port}
        workspaceId={WORKSPACE_KEY}
        onOpen={() => {}}
        onCopyUri={onCopyUri}
      >
        <Capture />
      </WorkspaceFileReferenceProvider>,
    );
  });
  const context = holder.context;
  if (!context) throw new Error("Provider 未暴露文件引用上下文");
  return { renderer, resolve: context.resolve, copyReferenceUri: context.copyReferenceUri };
}

describe("工作区文件引用 404 判定", () => {
  test("真 HttpRequestError 404 判定为 missing", async () => {
    installWindow();
    installBackend(() =>
      Response.json(
        {
          code: 404,
          message: "文件不存在",
          request_id: "req_content_404",
          detail: "文件不存在",
        },
        { status: 404 },
      ));
    const { renderer, resolve } = await renderProvider();

    const resolution = await resolve("broken.ts");
    expect(resolution).toEqual({ status: "missing" });
    renderer.unmount();
  });

  test("消息文本含“请求失败 404”但类型不是 HttpRequestError 时不得判定为 missing", async () => {
    installWindow();
    installBackend(() => {
      // 模拟内容接口层抛出普通 Error，而非带状态码的 HttpRequestError。
      throw new Error("解析内容失败：请求失败 404 已被上游改写成普通错误");
    });
    const { renderer, resolve } = await renderProvider();

    const resolution = await resolve("broken.ts");
    expect(resolution.status).toBe("error");
    renderer.unmount();
  });
});


function fileContent(path = `${workspaceRoot}/broken.ts`): Response {
  return Response.json({ code: 0, message: "ok", request_id: "req_file", data: {
    root_path: workspaceRoot, path, name: "broken.ts", content: "目标原件", encoding: "utf-8",
    language: "typescript", size: 12, modified_at: null, revision: "a".repeat(64),
  } });
}

describe("文件引用固定目标与 URI 回执", () => {
  test.each([
    "/native/外部 目录%/broken.ts",
    String.raw`C:\目标 目录\broken.ts`,
    String.raw`\\server\share\broken.ts`,
    `boxteam://${OWNER.gatewayId}/workspace/${OWNER.workspaceId}/resources/files/root/含%20%252F.ts`,
  ])("显式输入原样直达后端且不枚举同名文件：%s", async (target) => {
    installWindow();
    const observed = installBackend(() => fileContent());
    const { renderer, resolve } = await renderProvider();
    const result = await resolve(`${target}#L2-L3`);
    expect(result).toMatchObject({ status: "resolved", reference: {
      path: `${workspaceRoot}/broken.ts`, selection: { startLine: 2, endLine: 3 },
    } });
    expect(observed.contentPaths).toEqual([target]);
    expect(observed.listingPaths).toEqual([]);
    renderer.unmount();
  });

  test.each([404, 403, 502])("显式目标失败 %i 不改投工作区同名文件", async (status) => {
    installWindow();
    const observed = installBackend(() => Response.json({ code: status, message: "目标失败",
      request_id: "req_failure", data: null }, { status }));
    const { renderer, resolve } = await renderProvider();
    expect((await resolve("/external/broken.ts")).status).toBe(status === 404 ? "missing" : "error");
    expect(observed.contentPaths).toEqual(["/external/broken.ts"]);
    expect(observed.listingPaths).toEqual([]);
    renderer.unmount();
  });

  test("相对文件名查找消费 URI 文件树并以内容回执为权威", async () => {
    installWindow();
    const observed = installBackend((url) => url.searchParams.get("path") === "broken.ts"
      ? Response.json({ code: 404, message: "简写不存在", request_id: "req_missing", data: null }, { status: 404 })
      : fileContent());
    const { renderer, resolve } = await renderProvider();
    const result = await resolve("broken.ts:4:2");
    expect(result).toMatchObject({ status: "resolved", reference: { path: `${workspaceRoot}/broken.ts`,
      selection: { startLine: 4, endLine: 4, startColumn: 2 } } });
    expect(observed.contentPaths).toEqual(["broken.ts", `${workspaceRoot}/broken.ts`]);
    expect(observed.listingPaths).toEqual(["", `${workspaceRoot}/.boxteam`]);
    renderer.unmount();
  });

  test("复制相对简写与打开指向同一唯一文件，不读取正文", async () => {
    installWindow();
    const observed = installBackend(() => { throw new Error("复制不应读取正文"); });
    const copied: string[] = [];
    const { renderer, copyReferenceUri } = await renderProvider(async uri => { copied.push(uri); });
    await copyReferenceUri("broken.ts:4:2");
    const uri = `${workspaceRoot}/broken.ts`;
    expect(observed.metadataPaths).toEqual(["broken.ts", uri]);
    expect(observed.listingPaths).toEqual(["", `${workspaceRoot}/.boxteam`]);
    expect(observed.referencePaths).toEqual([uri]);
    expect(observed.contentPaths).toEqual([]);
    expect(copied).toEqual([uri]);
    renderer.unmount();
  });
});


test("损坏 file URL 在接口返回明确错误且不请求其他文件", async () => {
  installWindow();
  const observed = installBackend(() => fileContent());
  const { renderer, resolve } = await renderProvider();
  expect((await resolve("file:///tmp/%zz.ts")).status).toBe("error");
  expect(observed.contentPaths).toEqual([]);
  expect(observed.listingPaths).toEqual([]);
  renderer.unmount();
});

test("真实 Markdown 管线保留原生路径的空格、中文和字面百分号", async () => {
  installWindow();
  const observed = installBackend(() => fileContent());
  const targets = ["/native/引用 外部%2F/broken.ts", "引用 相对%2F/broken.ts",
    `${workspaceRoot}/引用%20%252F.ts`];
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(<WorkspaceFileReferenceProvider apiPort={port} workspaceId={WORKSPACE_KEY} onOpen={() => {}} onCopyUri={async () => {}}>
      <MarkdownContent value={targets.map((target, index) => `[目标${index}](<${target}#L2>)`).join("\n\n")
        + "\n\n[普通链接](running) [外部链接](https://example.com/file.ts)"} />
    </WorkspaceFileReferenceProvider>);
  });
  expect(observed.contentPaths).toEqual([]);
  expect(observed.listingPaths).toEqual([]);
  const links = renderer.root.findAll(node => node.type === "button" && node.props.className === "chat-file-reference");
  expect(links).toHaveLength(targets.length);
  for (const link of links) {
    await act(async () => { link.props.onClick(); });
  }
  expect(observed.contentPaths).toEqual(targets);
  renderer.unmount();
});
