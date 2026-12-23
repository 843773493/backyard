import { createServer } from 'node:http';
import { createReadStream, existsSync, readFileSync } from 'node:fs';
import { stat } from 'node:fs/promises';
import { resolve, extname, sep, join, relative } from 'node:path';
import { createProxyServer } from 'http-proxy-3';

/** @type {Record<string, string>} */
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json', '.wasm': 'application/wasm', '.svg': 'image/svg+xml', '.png': 'image/png', '.ico': 'image/x-icon', '.ttf': 'font/ttf' };
function acceptsGzip(header = '') {
  const encodings = new Map(header.toLowerCase().split(',').map(value => {
    const [coding, ...parameters] = value.split(';');
    return [coding.trim(), !parameters.some(parameter => /^\s*q\s*=\s*0(?:\.0*)?\s*$/.test(parameter))];
  }));
  return encodings.get('gzip') ?? encodings.get('*') ?? false;
}

/**
 * Gateway 未返回响应时只标记本机传输边界，沿用已有请求 ID。
 * @param {NodeJS.ErrnoException} cause
 * @param {import('node:http').IncomingMessage} request
 * @param {string} component
 */
export function gatewayProxyFailureHeaders(cause, request, component) {
  const context = { source: { component }, stage: 'gateway_connect',
    target: { component: 'gateway' }, error_type: cause.code ?? cause.name };
  return { 'X-Backyard-Error-Context': JSON.stringify(context),
    ...(request.headers['x-request-id'] ? { 'X-Request-ID': request.headers['x-request-id'] } : {}),
  };
}
/** @param {{ root: string; gateway?: string | Promise<string> | (() => Promise<string>); onGatewayUnavailable?: (error: Error) => void }} options */
export function createWorkbenchServer({ root: directory, gateway, onGatewayUnavailable }) {
  const gatewayResult = () => {
    const current = typeof gateway === 'function' ? Promise.resolve().then(gateway) : gateway;
    return typeof current === 'string' ? current : current?.catch(cause =>
    cause instanceof Error ? cause : new Error(String(cause)));
  };
  const root = resolve(directory);
  const manifest = join(root, 'immutable-assets.json');
  const assets = existsSync(manifest) ? JSON.parse(readFileSync(manifest, 'utf8')) : [];
  if (!Array.isArray(assets) || !assets.every(path => typeof path === 'string')) throw new Error(`静态资源缓存清单必须是路径列表：${manifest}`);
  const immutableAssets = new Set(assets);
  const proxy = createProxyServer({ ws: true });
  proxy.on('proxyReqWs', (outgoing, _request, client) => {
    // 101 返回之前也要在客户端关闭时取消上游握手。
    client.once('close', () => outgoing.destroy());
  });
  proxy.on('error', (cause, request, response) => {
    // 路径足以定位失败；WebSocket 查询参数包含凭据，不得写入日志。
    const path = new URL(request.url ?? '/', 'http://localhost').pathname;
    const message = `Gateway 代理失败：${path}，${cause.message}`;
    console.error(message);
    // 只有无法建立到 Gateway 的连接才改变桌面就绪状态。单个请求取消不代表后台退出。
    if ('code' in cause && cause.code === 'ECONNREFUSED') onGatewayUnavailable?.(cause);
    if ('writeHead' in response) {
      if (response.headersSent) { response.destroy(cause); return; }
      response.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8',
        ...gatewayProxyFailureHeaders(cause, request, 'workbench_host'),
      });
      response.end(message);
    } else {
      response.end('HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n');
    }
  });

  const server = createServer(async (request, response) => {
    const url = new URL(request.url ?? '/', 'http://localhost');
    if (url.pathname.startsWith('/api/')) {
      const result = gatewayResult();
      if (!result) { response.writeHead(503); response.end('未指定 --gateway'); return; }
      const target = await result;
      if (response.destroyed) return;
      if (typeof target !== 'string') {
        response.writeHead(503, { 'Content-Type': 'application/json; charset=utf-8',
          ...gatewayProxyFailureHeaders(target, request, 'workbench_host') });
        response.end(JSON.stringify({ detail: target.message }));
        return;
      }
      // HTTP、SSE 和 WebSocket 均透明传输，避免用 fetch 丢失 upgrade 或缓冲流式事件。
      proxy.web(request, response, { target });
      return;
    }
    const documentPath = url.pathname === '/' || /^\/session\/[^/]+\/?$/.test(url.pathname)
      ? '/index.html' : url.pathname;
    const path = resolve(root, `.${decodeURIComponent(documentPath)}`);
    if (!path.startsWith(root + sep)) { response.writeHead(403); response.end('禁止访问'); return; }
    const resourcePath = relative(root, path).split(sep).join('/');
    const hasGzip = immutableAssets.has(`${resourcePath}.gz`);
    const useGzip = hasGzip && acceptsGzip(request.headers['accept-encoding']);
    const representation = useGzip ? `${path}.gz` : path;
    const file = await stat(representation).catch(cause => {
      if (cause.code === 'ENOENT' || cause.code === 'ENOTDIR') return null;
      throw cause;
    });
    if (!file?.isFile()) { response.writeHead(404, { 'Cache-Control': 'no-store' }); response.end(`资源不存在：${url.pathname}`); return; }
    const callback = resourcePath === 'mcp-oauth-callback.html';
    // 与原 VS Code serveFile 一样只使用 stat 观察值；不为再验证重读 bundle 或计算正文 hash。
    const etag = `W/"${[file.ino, file.size, file.mtimeMs].join('-')}"`;
    const headers = {
      'Content-Type': mime[extname(path)] ?? 'application/octet-stream',
      ...(hasGzip ? { Vary: 'Accept-Encoding' } : {}),
      ...(useGzip ? { 'Content-Encoding': 'gzip' } : {}),
      'Cache-Control': callback ? 'no-store' : immutableAssets.has(resourcePath)
        ? 'public, max-age=31536000, immutable' : 'no-cache',
      ...(callback ? { 'Referrer-Policy': 'no-referrer' } : { ETag: etag }),
    };
    if (!callback && (request.method === 'GET' || request.method === 'HEAD') && request.headers['if-none-match']?.split(',')
      .some(value => value.trim() === '*' || value.trim().replace(/^W\//, '') === etag.slice(2))) {
      response.writeHead(304, headers); response.end(); return;
    }
    if (request.method === 'HEAD') { response.writeHead(200, { ...headers, 'Content-Length': file.size }); response.end(); return; }
    const stream = createReadStream(representation);
    response.once('close', () => stream.destroy());
    stream.on('error', cause => response.destroy(cause));
    stream.once('open', () => { response.writeHead(200, { ...headers, 'Content-Length': file.size }); stream.pipe(response); });
  });
  server.on('upgrade', async (request, socket, head) => {
    if (!gateway || !new URL(request.url ?? '/', 'http://localhost').pathname.startsWith('/api/')) {
      socket.end('HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n');
      return;
    }
    const target = await gatewayResult();
    if (socket.destroyed) return;
    if (typeof target !== 'string') {
      socket.end('HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n');
      return;
    }
    proxy.ws(request, socket, head, { target });
  });
  // SSE 由后端心跳维持，不以开发服务器的空闲期限截断。
  server.timeout = 0;
  return server;

}
