import type { WorkspaceFileNode } from "../../../types/backend";

export function fileTreeNodeFixture(
  treePath: string,
  kind: "file" | "directory" = "file",
  size: number | null = kind === "file" ? 1 : null,
): WorkspaceFileNode {
  const name = treePath.slice(treePath.lastIndexOf("/") + 1) || treePath;
  return {
    name,
    path: treePath,
    kind,
    has_children: kind === "directory",
    size,
    modified_at: null,
  };
}

// 对应真实浅观察首帧，订阅范围在登记后才需核对。
export function fileTreeWatchResponse(init?: RequestInit): Response {
  const { paths } = JSON.parse(String(init?.body));
  return new Response(new ReadableStream({
    start(stream) {
      stream.enqueue(new TextEncoder().encode(JSON.stringify({
        type: "event", event: "ready", id: null,
        data: { changes: [], overflow: false, directories: [], invalidated_roots: paths, operation_ids: [] },
      }) + "\n"));
    },
  }), { headers: { "Content-Type": "application/x-ndjson" } });
}
