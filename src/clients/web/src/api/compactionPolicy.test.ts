import { afterEach, beforeEach, expect, test } from "bun:test";
import {
  adoptCompactionCatalog,
  fetchCompactionCatalog,
  getCompactionCatalogStatus,
  previewCompactionCatalog,
  restoreBuiltinCompactionCatalog,
  type CompactionCatalogPreview,
} from "./compactionPolicy";
import { installGatewayTestWindow } from "../tests/fixtures/session/gatewayBrowserGlobals";
import { restoreGatewayTestEnvironment } from "../tests/fixtures/session/gatewayEnvironment";

const target = {
  gateway_id: "gateway-one",
  workspace_id: "workspace-one",
  gateway_connection_id: "connection-one",
};
const digest = "a".repeat(64);
const requests: Array<{ path: string; init?: RequestInit }> = [];
const originalFetch = globalThis.fetch;

function response(data: unknown): Response {
  return new Response(JSON.stringify({ data, request_id: "req-catalog" }), {
    status: 200,
    headers: { "Content-Type": "application/json", "X-Request-ID": "req-catalog" },
  });
}

beforeEach(() => {
  installGatewayTestWindow(8111);
  requests.length = 0;
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const path = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    if (path.endsWith("/api/gateway/auth/local-credential")) {
      return response({ token: "catalog-test-token" });
    }
    requests.push({ path, init });
    if (path.endsWith("/fetch")) return response({
      preview_id: digest,
      source_id: "official",
      revision: "catalog-v1",
      content_hash: digest,
      fetched_at: "2026-11-30T00:00:00Z",
    });
    if (path.endsWith("/preview")) return response({
      preview_id: digest,
      source_id: "official",
      revision: "catalog-v1",
      content_hash: digest,
      match_hash: digest,
      explicit_apply_fraction: 0.91,
      matches: [],
      fetched_at: "2026-11-30T00:00:00Z",
    });
    if (path.endsWith("/adopt") || path.endsWith("/restore")) return response({
      status: {
        state: {
          generation: 1,
          source: path.endsWith("/restore") ? "builtin" : "catalog",
          source_id: path.endsWith("/restore") ? "builtin" : "official",
          revision: "catalog-v1",
          content_hash: digest,
        },
        trusted_source_ids: ["official"],
        remote_available: true,
        explicit_apply_fraction: 0.91,
        verifiable_endpoint_count: 1,
      },
      changed: true,
    });
    return response({
      state: {
        generation: 0,
        source: "builtin",
        source_id: "builtin",
        revision: "builtin-v1",
        content_hash: digest,
      },
      trusted_source_ids: ["official"],
      remote_available: true,
      explicit_apply_fraction: 0.91,
      verifiable_endpoint_count: 1,
    });
  }) as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = originalFetch;
  restoreGatewayTestEnvironment();
});

test("目录 API 使用精确路径和冻结工作区路由", async () => {
  const controller = new AbortController();
  await getCompactionCatalogStatus(8111, target, controller.signal);
  await fetchCompactionCatalog(8111, target, "official", controller.signal);
  const preview = await previewCompactionCatalog(8111, target, digest, controller.signal);
  await adoptCompactionCatalog(8111, target, preview, controller.signal);
  await restoreBuiltinCompactionCatalog(8111, target, controller.signal);

  expect(requests.map(request => new URL(request.path, "http://test").pathname)).toEqual([
    "/api/v1/config/compaction/catalog",
    "/api/v1/config/compaction/catalog/fetch",
    "/api/v1/config/compaction/catalog/preview",
    "/api/v1/config/compaction/catalog/adopt",
    "/api/v1/config/compaction/catalog/restore",
  ]);
  for (const request of requests) {
    const headers = new Headers(request.init?.headers);
    expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe("gateway-one");
    expect(headers.get("X-Backyard-Workspace-Id")).toBe("workspace-one");
    expect(request.init?.cache).toBe("no-store");
  }
});

test("请求正文只含来源或预览 CAS，不发送 URL、端点和显式比例", async () => {
  await fetchCompactionCatalog(8111, target, "official");
  await previewCompactionCatalog(8111, target, digest);
  const preview: CompactionCatalogPreview = {
    preview_id: digest,
    source_id: "official",
    revision: "catalog-v1",
    content_hash: digest,
    match_hash: digest,
    explicit_apply_fraction: 0.91,
    matches: [{
      provider_id: "provider-secret",
      model_id: "model-secret",
      protocol: "responses",
      entry_id: "entry",
      prepare_fraction: 0.72,
      catalog_apply_fraction: 0.88,
      effective_apply_fraction: 0.91,
      output_reservation_tokens: 32_768,
    }],
    fetched_at: "2026-11-30T00:00:00Z",
  };
  await adoptCompactionCatalog(8111, target, preview);

  const bodies = requests.map(request => JSON.parse(String(request.init?.body)));
  expect(bodies).toEqual([
    { source_id: "official" },
    { preview_id: digest },
    {
      preview_id: digest,
      expected_revision: "catalog-v1",
      expected_content_hash: digest,
      expected_match_hash: digest,
    },
  ]);
  const serialized = JSON.stringify(bodies);
  expect(serialized).not.toContain("provider-secret");
  expect(serialized).not.toContain("model-secret");
  expect(serialized).not.toContain("apply_fraction");
  expect(serialized).not.toContain("url");
});
