import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { afterEach, describe, expect, test } from "bun:test";
import { createHash } from "node:crypto";
import {
  copyWorkspaceFileEntry,
  createWorkspaceFileDownloadRequest,
  createWorkspaceFileEntry,
  getWorkspaceFiles,
  pasteWorkspaceFileEntries,
  revealWorkspaceFileEntry,
  uploadWorkspaceFileEntries,
} from "../../api";
import {
  businessRequest,

  installWorkspaceFileFetchMock,
  type RecordedRequest,
} from "./workspaceFileRequestMock";

import type { WorkspaceFileMutationIntent } from "../../types/backend";

const FILE_OWNER = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000002" };
const FILE_SELECTION = gatewayWorkspaceKey(FILE_OWNER);

const FILESYSTEM_ROOT = "backyard://gateway/gateway_00000000000040008000000000000001/resources/files/root";
const FILESYSTEM_HOME = `${FILESYSTEM_ROOT}/home/hyf`;
const FILESYSTEM_HOME_FILE = `${FILESYSTEM_HOME}/torch_home`;

const intent: WorkspaceFileMutationIntent = { client_operation_id: "op_00000000000040008000000000000002",
  client_sequence: 1, expected_directory_revision: 1, depends_on: [], created_by_operation_id: null,
  relative_child_path: "", directory_revision_from_operation_id: null, client_ref: "file-api-unit",
  directory_key: { workspace_id: FILE_OWNER.workspaceId, scope: "filesystem", root: FILESYSTEM_ROOT, path: FILESYSTEM_HOME } };

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
});

/**
 * 文件树管理的统一后端：屏障隧道由 installWorkspaceFileFetchMock 应答，其余按端点
 * 路径分派；未声明路径一律抛出，绝不静默返回空响应。
 */
function installFileManagementBackend(
  port: number,
  requests: RecordedRequest[],
): void {
  installWorkspaceFileFetchMock({
    port,
    requests,
    token: "file-manager-token",
    handler: ({ pathname, init }) => {
      const transfers = "/api/v1/workspace/files/transfers";
      const operation = `${transfers}/${intent.client_operation_id}`;
      if (pathname === transfers) return Response.json({ request_id: "req_file_accepted", data: { state: "receiving" } }, { status: 202 });
      if (pathname === `${operation}/claim`) return Response.json({ request_id: "req_file_claim", data: { sender: "registered-sender" } });
      if (pathname === `${operation}/parts/0/handshake`) {
        return Response.json({ request_id: "req_file_handshake", data: { missing: [createHash("sha512").update("hello\n").digest().subarray(0, 33).toString("base64url")] } });
      }
      if (pathname === `${operation}/parts/0/chunk`) {
        return Response.json({ request_id: "req_file_chunk", data: { confirmed: new Headers(init?.headers).get("X-Backyard-Upload-Hash") } });
      }
      if (pathname === `${operation}/complete` || ["/entries", "/paste", "/copy"].some((suffix) => pathname.endsWith(suffix))) {
        return Response.json({ request_id: "req_file_accepted", data: { operation_id: intent.client_operation_id,
          state: "queued", effect: "none", directories: [], snapshots: [] } }, { status: 202 });
      }
      if (pathname.endsWith("/reveal")) {
        return Response.json({
          request_id: "req_file_reveal",
          data: { path: FILESYSTEM_HOME_FILE },
        });
      }
      if (pathname.startsWith("/api/v1/workspace/files")) {
        return Response.json({
          request_id: "req_file_management",
          data: {
            directory_key: { workspace_id: FILE_OWNER.workspaceId, scope: "filesystem", root: FILESYSTEM_ROOT, path: FILESYSTEM_HOME },
            directory_revision: 7,
            root_path: FILESYSTEM_ROOT,
            path: FILESYSTEM_HOME,
            items: [{
              name: "torch_home",
              path: FILESYSTEM_HOME_FILE,
              kind: "directory",
              has_children: true,
              size: null,
              modified_at: null,
            }],
            truncated: false,
            limit: 500,
            next_cursor: "next-page",
          },
        });
      }
      return undefined;
    },
  });
}

describe("文件树管理 API", () => {
  test("外部根目录创建文件夹返回原操作202回执", async () => {
    const requests: RecordedRequest[] = [];
    installFileManagementBackend(38_014, requests);

    const result = await createWorkspaceFileEntry(
      38_014,
      FILESYSTEM_HOME,
      { name: "torch_home", kind: "directory", intent },
      FILE_SELECTION,
    );

    const request = businessRequest(requests, "/api/v1/workspace/files/entries");
    expect(request.url).toEndWith(
      `/api/v1/workspace/files/entries?path=${encodeURIComponent(FILESYSTEM_HOME)}&scope=filesystem`,
    );
    expect(request.init?.body).toBe(JSON.stringify({
      name: "torch_home",
      kind: "directory",
      intent,
    }));
    expect(request.init?.method).toBe("POST");
    expect(result.operation_id).toBe(intent.client_operation_id);
    expect(result.state).toBe("queued");
  });

  test("粘贴发送多个绝对来源路径", async () => {
    const requests: RecordedRequest[] = [];
    installFileManagementBackend(38_015, requests);

    await pasteWorkspaceFileEntries(
      38_015,
      FILESYSTEM_HOME,
      { source_paths: ["/data/model.bin", "/clipboard/cache"], intent },
      FILE_SELECTION,
    );

    const request = businessRequest(requests, "/api/v1/workspace/files/paste");
    expect(request.url).toEndWith(
      `/api/v1/workspace/files/paste?path=${encodeURIComponent(FILESYSTEM_HOME)}&scope=filesystem`,
    );
    expect(request.init?.body).toBe(JSON.stringify({
      source_paths: ["/data/model.bin", "/clipboard/cache"],
      intent,
    }));
    expect(request.init?.method).toBe("POST");
  });

  test("工作区内复制发送带 scope 的来源位置", async () => {
    const requests: RecordedRequest[] = [];
    installFileManagementBackend(38_018, requests);

    await copyWorkspaceFileEntry(
      38_018,
      "target",
      { source_path: "source.txt", source_scope: "workspace", intent },
      FILE_SELECTION,
    );

    const request = businessRequest(requests, "/api/v1/workspace/files/copy");
    expect(request.url).toEndWith(
      "/api/v1/workspace/files/copy?path=target&scope=workspace",
    );
    expect(request.init?.body).toBe(JSON.stringify({
      source_path: "source.txt",
      source_scope: "workspace",
      intent,
    }));
    expect(new Headers(request.init?.headers).get("X-Local-Token"))
      .toBe("file-manager-token");
  });

  test("本地 File 保留相对路径并按目标缺片上传", async () => {
    const requests: RecordedRequest[] = [];
    installFileManagementBackend(38_019, requests);
    const file = new File(["hello\n"], "hello.txt", { type: "text/plain" });
    const storage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: () => "file-management-browser",
    } });

    try {
      await uploadWorkspaceFileEntries(
        38_019,
        "uploads",
        [{ file, name: file.name, relativePath: file.name }],
        intent,
        FILE_SELECTION,
      );
    } finally {
      if (storage) Object.defineProperty(globalThis, "sessionStorage", storage);
      else Reflect.deleteProperty(globalThis, "sessionStorage");
    }

    const route = "/api/v1/workspace/files/transfers";
    const request = businessRequest(requests, route);
    expect(request.url).toEndWith(
      "/api/v1/workspace/files/transfers?path=uploads&scope=workspace",
    );
    const manifest = JSON.parse(String(request.init?.body));
    expect(manifest.intent).toEqual(intent);
    expect(manifest.client_id).toBe("file-management-browser");
    const chunk = businessRequest(requests, `${route}/${intent.client_operation_id}/parts/0/chunk`);
    const hash = new Headers(chunk.init?.headers).get("X-Backyard-Upload-Hash");
    expect(manifest.files).toEqual([{ path: file.name, size: file.size, hashes: [hash] }]);
    expect(await (chunk.init?.body as Blob).text()).toEqual("hello\n");
    expect(new Headers(chunk.init?.headers).get("X-Backyard-Upload-Sender")).toBe("registered-sender");
    // 上传直接复用本机凭据，不初始化用户或游客。
    expect(
      requests.some(
        (entry) => new URL(entry.url).pathname === "/api/gateway/users/current",
      ),
    ).toBe(false);
  });

  test("下载请求保留工作区路由和建议文件名", async () => {
    const requests: RecordedRequest[] = [];
    installFileManagementBackend(38_020, requests);

    const request = createWorkspaceFileDownloadRequest(
      38_020,
      "models/model.bin",
      "model.bin",
      FILE_SELECTION,
    );

    expect(request.port).toBe(38_020);
    expect(request.path).toBe(
      "/api/v1/workspace/files/download?path=models%2Fmodel.bin&scope=workspace",
    );
    expect(request.headers["X-Backyard-Workspace-Id"]).toBe(FILE_OWNER.workspaceId);
    // 凭据由实际下载时的统一请求屏障读取，不提前固化进描述对象。
    expect(request.headers["X-Local-Token"]).toBeUndefined();
    expect(requests).toHaveLength(0);
    expect(request.suggestedName).toBe("model.bin");
  });

  test("系统定位使用节点自身路径而不是父目录缓存键", async () => {
    const requests: RecordedRequest[] = [];
    installFileManagementBackend(38_016, requests);

    const result = await revealWorkspaceFileEntry(
      38_016,
      FILESYSTEM_HOME_FILE,
      FILE_SELECTION,
    );

    const request = businessRequest(requests, "/api/v1/workspace/files/reveal");
    expect(request.url).toEndWith(
      `/api/v1/workspace/files/reveal?path=${encodeURIComponent(FILESYSTEM_HOME_FILE)}&scope=filesystem`,
    );
    expect(request.init?.method).toBe("POST");
    expect(result.path).toBe(FILESYSTEM_HOME_FILE);
  });

  test("目录下一页请求携带后端游标", async () => {
    const requests: RecordedRequest[] = [];
    installFileManagementBackend(38_017, requests);

    const result = await getWorkspaceFiles(
      38_017,
      FILESYSTEM_HOME,
      FILE_SELECTION,
      undefined,
      { cursor: "opaque-cursor" },
    );

    const request = businessRequest(requests, "/api/v1/workspace/files");
    expect(request.url).toEndWith(
      `/api/v1/workspace/files?path=${encodeURIComponent(FILESYSTEM_HOME)}&scope=filesystem&cursor=opaque-cursor`,
    );
    expect(result.next_cursor).toBe("next-page");
  });
});
