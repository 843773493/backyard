import { afterEach, describe, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";

import {
  WorkspaceFileReferenceProvider,
  useWorkspaceFileReferenceContext,
  type WorkspaceFileReferenceResolution,
} from "./WorkspaceFileReferenceContext";
import { workspaceReferenceActions } from "../chat/WorkspaceFileReferenceLink";
import type { WorkspaceFileSelection } from "../../utils/workspaceFileReferences";
import { restoreGlobalDescriptor } from "../../tests/testGlobals";
import MarkdownContent from "../chat/MarkdownContent";
import { isLikelyWorkspaceFileReference } from "../../utils/workspaceFileReferences";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";

const port = 49_601;
const OWNER = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const workspaceRoot = `backyard://workspace/${OWNER.workspaceId}/resources/files/root`;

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
): { contentPaths: string[]; listingPaths: string[] } {
  const contentPaths: string[] = [];
  const listingPaths: string[] = [];
  globalThis.fetch = Object.assign(
    async (...args: Parameters<typeof fetch>) => {
      const [input, init] = args;
      const url = new URL(String(input), `http://127.0.0.1:${port}`);
      if (url.pathname.startsWith("/api/v1/")) {
        const headers = new Headers(init?.headers);
        expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
        expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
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
              { name: ".bkyd", path: `${workspaceRoot}/.bkyd`, kind: "directory", has_children: true },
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
      if (url.pathname === "/api/v1/resources/browser-captures/download") return content(url);
      if (url.pathname === "/api/v1/workspace/files/reference-target") {
        contentPaths.push(url.searchParams.get("path") ?? "");
        return content(url);
      }
      throw new Error(`Unexpected request: ${url.pathname}`);
    },
    { preconnect: originalFetch.preconnect },
  );
  return { contentPaths, listingPaths };
}

interface Harness {
  renderer: ReactTestRenderer;
  resolve: (target: string) => Promise<WorkspaceFileReferenceResolution>;
  context: NonNullable<ReturnType<typeof useWorkspaceFileReferenceContext>>;
}

async function renderProvider(onCopyUri: (uri: string, selection?: WorkspaceFileSelection) => Promise<void> = async () => {},
  markdown?: string): Promise<Harness> {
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
        onOpenInEditor={() => {}}
        onOpenInFiles={() => {}}
        onRevealInFiles={() => {}}
        onCopyUri={onCopyUri}
      >
        <Capture />
        {markdown && <MarkdownContent value={markdown} />}
      </WorkspaceFileReferenceProvider>,
    );
  });
  const context = holder.context;
  if (!context) throw new Error("Provider 未暴露文件引用上下文");
  return { renderer, resolve: context.resolve, context };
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
    path, kind: "file", previewable: true, native_reveal: false, preview: {
    root_path: workspaceRoot, path, name: "broken.ts", content: "目标原件",
    language: "typescript", size: 12, modified_at: null, revision: "a".repeat(64),
  } } });
}

describe("文件引用固定目标与 URI 回执", () => {
  test("带 Gateway 的工具截图仅在预览时读取产物，不查询文件或展示编辑动作", async () => {
    installWindow();
    const path = `backyard://${OWNER.gatewayId}/workspace/${OWNER.workspaceId}/resources/browser-captures/browser_${"a".repeat(32)}-screenshot_${"b".repeat(32)}.png`;
    let reads = 0;
    const { contentPaths } = installBackend(url => {
      expect(url.searchParams.get("uri")).toBe(path);
      reads++;
      return new Response("image bytes", { headers: { "Content-Type": "image/png" } });
    });
    const { renderer, context } = await renderProvider(undefined, `[桌面截图](${path})`);
    expect(isLikelyWorkspaceFileReference(path)).toBe(true);
    expect((await workspaceReferenceActions(context, path)).map(action => action.id))
      .toEqual(["previewMedia", "copyResourceUri", "downloadFile"]);
    expect(reads).toBe(0);
    const link = renderer.root.findByProps({ className: "chat-file-reference" });
    await act(async () => { link.props.onClick(); });
    expect(renderer.root.findByType("img").props.src).toStartWith("blob:");
    expect(reads).toBe(1);
    expect(contentPaths).toEqual([]);
    renderer.unmount();
  });
  test("Windows 目录保留后端返回的卷根标签与目标 URI", async () => {
    installWindow();
    const target = String.raw`C:\Program Files`;
    const path = "backyard://gateway/gateway_00000000000040008000000000000001/resources/files/native-volume/Program%20Files";
    const rootLabel = "C:\\";
    const observed = installBackend(() => Response.json({ code: 0, request_id: "req_directory",
      data: { path, kind: "directory", root_label: rootLabel, previewable: false, native_reveal: true } }));
    const { renderer, resolve, context } = await renderProvider();
    expect(await resolve(target)).toMatchObject({ status: "resolved", kind: "directory", rootLabel, reference: { path } });
    const actions = await workspaceReferenceActions(context, target);
    expect(actions.map(action => action.id)).toEqual(
      ["revealInFiles", "revealNative", "copyResourceUri", "copyAbsolutePath", "downloadFile"]);
    expect(observed.contentPaths).toEqual([target, target]);
    expect(observed.listingPaths).toEqual([]);
    renderer.unmount();
  });

  test.each([
    "/native/外部 目录%/broken.ts",
    String.raw`C:\目标 目录\broken.ts`,
    String.raw`\\server\share\broken.ts`,
    `backyard://${OWNER.gatewayId}/workspace/${OWNER.workspaceId}/resources/files/root/含%20%252F.ts`,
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
    expect(observed.listingPaths).toEqual(["", `${workspaceRoot}/.bkyd`]);
    renderer.unmount();
  });

  test("复制相对简写与打开指向同一唯一文件，不读取正文", async () => {
    installWindow();
    const uri = `${workspaceRoot}/broken.ts`;
    const observed = installBackend(url => {
      expect(url.searchParams.get("preview_text")).toBe("false");
      if (url.searchParams.get("path") === "broken.ts") {
        return Response.json({ code: 404, message: "简写不存在", request_id: "req_missing" }, { status: 404 });
      }
      return Response.json({ code: 0, request_id: "req_file", data: {
        kind: "file", path: uri, previewable: true, native_reveal: false,
      } });
    });
    const copied: Array<[string, WorkspaceFileSelection | undefined]> = [];
    const { renderer, context } = await renderProvider(async (path, selection) => { copied.push([path, selection]); });
    const actions = await workspaceReferenceActions(context, "broken.ts:4:2");
    await actions.find(action => action.id === "copyResourceUri")!.run();
    await actions.find(action => action.id === "copyReferenceSelection")!.run();
    expect(observed.listingPaths).toEqual(["", `${workspaceRoot}/.bkyd`]);
    expect(observed.contentPaths).toEqual(["broken.ts", uri]);
    expect(copied).toEqual([[uri, undefined], [uri, { startLine: 4, endLine: 4, startColumn: 2 }]]);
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
    renderer = create(<WorkspaceFileReferenceProvider apiPort={port} workspaceId={WORKSPACE_KEY}
      onOpenInEditor={() => {}} onOpenInFiles={() => {}} onRevealInFiles={() => {}} onCopyUri={async () => {}}>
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
