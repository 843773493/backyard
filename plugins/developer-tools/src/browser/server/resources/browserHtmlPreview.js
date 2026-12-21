import { randomUUID } from "node:crypto";

export const PREVIEW_ORIGINS = /^https:\/\/[^/]+\.backyard-preview\.invalid\//;
const PREFIX = "/workspace-document/";
const POLICY = [
  "default-src 'none'", "script-src 'self' 'unsafe-inline'", "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:", "font-src 'self'", "media-src 'self'", "connect-src 'self'",
  "base-uri 'none'", "worker-src 'none'", "form-action 'none'", "sandbox allow-same-origin allow-scripts",
].join("; ");

/** 文档只认识临时源；文件读凭据留在此页 route 的 Node 闭包中。 */
export async function installHtmlPreview(page, { entry, read_url, read_grant }) {
  const origin = `https://${randomUUID()}.backyard-preview.invalid`;
  const url = `${origin}${PREFIX}${encodeURIComponent(entry)}`;
  const entryPath = new URL(url).pathname;
  const access = new AbortController();
  const callback = new URL(read_url);
  if (callback.protocol !== "http:" || !["127.0.0.1", "[::1]"].includes(callback.hostname)
    || callback.username || callback.password || callback.search || callback.hash
    || !/^\/api\/internal\/workspaces\/[A-Za-z0-9_-]+\/browser-preview$/.test(callback.pathname)) {
    throw new Error("工作区 HTML 授权不属于同机 Backend");
  }
  const handle = async route => {
    const request = route.request();
    const requested = new URL(request.url());
    const mainNavigation = request.isNavigationRequest() && request.frame() === page.mainFrame();
    if (requested.origin !== origin) {
      if (mainNavigation && !PREVIEW_ORIGINS.test(request.url())) {
        access.abort();
        return route.fallback();
      }
      return route.abort();
    }
    if (access.signal.aborted || request.method() !== "GET" || !requested.pathname.startsWith(PREFIX)
      || request.frame() !== page.mainFrame() || (mainNavigation && requested.pathname !== entryPath)) {
      return route.abort();
    }
    let parts;
    try {
      parts = requested.pathname.slice(PREFIX.length).split("/").map(decodeURIComponent);
    } catch {
      return route.abort();
    }
    if (parts.some(part => !part || part === "." || part === ".." || /[/\\]/.test(part))) return route.abort();
    const file = new URL(callback);
    file.searchParams.set("path", parts.join("/"));
    let response;
    try {
      response = await fetch(file, {
        headers: { "X-Backyard-Browser-Preview": read_grant },
        signal: AbortSignal.any([access.signal, AbortSignal.timeout(5_000)]),
        redirect: "error",
      });
      if (!response.ok) {
        await response.body?.cancel();
        return route.fulfill({ status: response.status, contentType: "text/plain; charset=utf-8", body: "工作区预览文件无法读取" });
      }
      const body = Buffer.from(await response.arrayBuffer());
      access.signal.throwIfAborted();
      const mime = response.headers.get("content-type") || "application/octet-stream";
      return route.fulfill({ body, headers: {
        "Content-Type": mime, "Cache-Control": "no-store", "Content-Security-Policy": POLICY,
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
      } });
    } catch {
      return route.abort();
    }
  };
  await page.route("**/*", handle);
  return {
    entry, url, origin,
    async close() {
      access.abort();
      if (!page.isClosed()) await page.unroute("**/*", handle);
    },
  };
}
