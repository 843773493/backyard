import { expect, test } from 'bun:test';
import { lookupOperation } from '../../src/shared/httpOperations.js';
import { routes } from '../../src/shared/httpRouteIndex.js';
import ts from '../../src/clients/web/node_modules/typescript/lib/typescript.js';
import { readdir, readFile } from 'node:fs/promises';
import path from 'node:path';

const web = 'src/clients/web/src';
const workbench = 'src/clients/workbench/src';
const attach = 'src/clients/shared/web-ui/attach';
const sockets = new Set([
  'src/shared/realtime.js', workbench + '/debug/adapter.ts', attach + '/terminal/terminalConnection.js',
  attach + '/browser/browserNativeWindow.js', attach + '/browser/main.js',
]);
const fixtures = new Set(['hooks/sessionTurnHistory/testFixtures.ts', 'components/workspace/workspaceFileRequestMock.ts',
  'api/session/sessionApiFetchMock.ts'].map(name => web + '/' + name));
const streams = new Set(['configSources.ts', 'stream/federatedSearch.ts', 'toolTesting.ts'].map(name => web + '/api/' + name));
const realtime = new Set([web + '/api/stream/realtime.ts', attach + '/terminal/main.js']);
// 主题静态制品、内存附件与 NLS 均不访问业务 API；只登记实际的读取表达式。
const assets = new Map([
  [web + '/theme/appearanceAssets.ts', 'url'],
  [workbench + '/theme/sceneWallpaper.ts', '`${url}/${name}`'],
  [web + '/api/session/sessionMessages.ts', 'attachment.data_url'],
  [web + '/hooks/composer/useAttachmentUpload.ts', 'source'],
]);
const raw = new Set(['openRealtimeSubscription', 'consumeRealtimeEvents', 'invalidateRealtimeConnection', 'runWithRealtimeReconnect']);
const requests = new Set(['requestJson', 'requestGatewayResponse', 'requestGatewayContent']);

async function sources(root) {
  const entries = await readdir(root, { withFileTypes: true });
  const files = await Promise.all(entries.map(entry => {
    const file = root + '/' + entry.name;
    if (entry.isDirectory()) return entry.name === 'tests' ? [] : sources(file);
    return /\.(js|mjs|ts|tsx)$/.test(file) && !/\.test\.|\.d\.ts$/.test(file) ? [file] : [];
  }));
  return files.flat();
}

test("每个装配的操作在客户端命中同一派发合同", () => {
  function walk(method, node, path) {
    for (const [part, child] of Object.entries(node)) {
      if (part === "" || part === "*") {
        const url = path + (part ? "/sample/file" : "");
        expect(lookupOperation(method, url + "?operation=read")).toEqual(child);
      } else walk(method, child, path + "/" + (part === "{}" ? "sample" : part));
    }
  }
  for (const [method, root] of Object.entries(routes)) walk(method, root, "");
});

function inspect(file, source) {
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
  const failures = [];
  const aliases = new Map();
  const values = new Map();
  const initializer = node => node && ts.isIdentifier(node) ? values.get(node.text) ?? node : node;
  const explicitTarget = /['"`]\/api\/gateway\/(?:service-plugins|channels|config\/user-data|diagnostics\/locate|local-directories|managed-workspaces)(?:\/|\$|[\x22\x27\x60])/;
  const needsTarget = node => {
    const expression = initializer(node);
    if (!expression) return false;
    const path = ts.isBinaryExpression(expression) && expression.operatorToken.kind === ts.SyntaxKind.PlusToken
      ? initializer(expression.left) : expression;
    return explicitTarget.test(path.getText(tree));
  };
  const report = (node, reason) => failures.push(file + ':' + (tree.getLineAndCharacterOfPosition(node.getStart()).line + 1) + ' ' + reason);
  const name = node => {
    if (ts.isIdentifier(node)) return aliases.get(node.text) ?? node.text;
    if (ts.isPropertyAccessExpression(node)) return node.name.text;
    if (ts.isElementAccessExpression(node) && ts.isStringLiteral(node.argumentExpression)) return node.argumentExpression.text;
    return '';
  };
  function visit(node) {
    if (ts.isImportSpecifier(node) || ts.isExportSpecifier(node) || ts.isBindingElement(node)) {
      const original = (node.propertyName ?? node.name).text;
      if (original) aliases.set(node.name.text, original);
      if ((raw.has(original) && !realtime.has(file) && !(original === 'runWithRealtimeReconnect' && streams.has(file))) ||
          (original === 'consumeSseResponse' && !streams.has(file) && file !== web + '/sse/sseClient.ts') ||
          ['fetch', 'WebSocket', 'EventSource'].includes(original)) report(node, '绕过公共传输入口');
    }
    if ((ts.isExportDeclaration(node) && !node.exportClause || ts.isNamespaceImport(node)) &&
        /shared\/(realtime|sse)(?:\.js)?['"]/.test((ts.isNamespaceImport(node) ? node.parent.parent : node).getText(tree))) {
      report(node, '禁止整组转交底层传输');
    }
    if (ts.isVariableDeclaration(node) && node.initializer && ts.isIdentifier(node.name)) {
      values.set(node.name.text, node.initializer);
      const original = name(node.initializer);
      aliases.set(node.name.text, original);
      if (['fetch', 'WebSocket', 'EventSource'].includes(original) || raw.has(original)) report(node, '底层传输别名');
    }
    if (ts.isCallExpression(node) || ts.isNewExpression(node)) {
      const operation = name(node.expression);
      if (operation === 'EventSource' || (operation === 'WebSocket' && !sockets.has(file))) report(node, '独立事件连接');
      if (operation === 'fetch' && file !== web + '/api/http.ts' && file !== attach + '/serviceAddress.js' &&
          (!assets.has(file) || assets.get(file) !== node.arguments[0]?.getText(tree))) report(node, '直接 fetch');
      if (operation === 'consumeSseResponse' && !streams.has(file)) report(node, '绕过统一订阅入口');
      const management = operation === 'request' && ts.isPropertyAccessExpression(node.expression)
        && node.expression.expression.getText(tree) === 'gateway';
      const subscription = operation === 'consumeRealtimeSubscription';
      if (management || subscription || requests.has(operation)) {
        const endpoint = node.arguments[management ? 0 : 1];
        const targeted = subscription ? explicitTarget.test(endpoint?.getText(tree) ?? '') : needsTarget(endpoint);
        const init = initializer(node.arguments[management ? 1 : 2]);
        if (init && ts.isObjectLiteralExpression(init) && init.properties.some(property =>
          property.name?.text === 'operation' && /['"`](?:read|write)['"`]/.test(property.getText(tree)))) {
          report(node, '读取和写入资格来自服务端路由合同');
        }
        if (targeted && (!init || !ts.isObjectLiteralExpression(init)
          || !init.properties.some(property => property.name?.text === 'target'))) {
          report(node, '管理请求须在发送前声明目标');
        }
      }
      if (requests.has(operation) && /^['"`]\/api\/v1\//.test(initializer(node.arguments[1])?.getText(tree) ?? '')) {
        const init = initializer(node.arguments[2]);
        if (!init || (ts.isObjectLiteralExpression(init) && !init.properties.some(property =>
          ts.isSpreadAssignment(property) || ['headers', 'target'].includes(property.name?.text)))) report(node, '工作区请求缺少目标');
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return failures;
}

test('业务请求、专用传输和常驻观察仅从已登记的入口发出', async () => {
  const roots = [web, workbench, attach, 'src/shared'];
  const failures = [];
  for (const file of (await Promise.all(roots.map(sources))).flat()) {
    if (fixtures.has(file)) continue;
    const source = await readFile(path.resolve(file), 'utf8');
    if (/fetch|WebSocket|EventSource|realtime|SseResponse|requestJson|requestGateway|service-plugins/.test(source)) failures.push(...inspect(file, source));
  }
  expect(failures).toEqual([]);
}, 30000);

test('直接调用、底层导入别名、重导出与缺目标均有精确位置', () => {
  for (const sample of [
    'fetch("/api/v1/workspace")', 'const f = window.fetch; f(url)', 'const { fetch: send } = globalThis; send(url)',
    'new WebSocket(url)', 'new window["EventSource"](url)', 'const W = WebSocket; new W(url)',
    'import { openRealtimeSubscription as start } from "../shared/realtime.js"',
    'export { consumeRealtimeEvents as relay } from "../shared/realtime.js"',
    'export * from "../shared/realtime.js"', 'import * as transport from "../shared/realtime.js"',
    'gateway.request("/api/gateway/service-plugins/install", { method: "POST", body: JSON.stringify(target) })',
    'const api = "/api/gateway/service-plugins/"; requestGatewayResponse(0, api + "call", { body })',
    'consumeRealtimeSubscription(0, () => ({path: "/api/gateway/service-plugins/status/events", body}), { events })',
    'requestJson(port, "/api/v1/workspace", { signal })',
    'import { requestJson as read } from "./http"; read(0, "/api/v1/x")',
    'requestJson(0, "/api/gateway/diagnostics/locate", { method: "POST", body: JSON.stringify(reference) })',
    'requestJson(0, "/api/gateway/channels/snapshot", { method: "POST", body: JSON.stringify({ target }) })',
    'requestJson(0, "/api/gateway/config/user-data/files?gateway_connection_id=c", { headers })',
    'requestJson(0, "/api/v1/sessions", { headers, operation: "read", method: "POST" })',
    'const endpoint = "/api/v1/history"; const init = { method: "POST", operation: "read" }; requestJson(0, endpoint, init)',
  ]) expect(inspect('feature.ts', sample)[0]).toMatch(/^feature.ts:1 /);
  expect(inspect('feature.ts', 'gateway.request("/api/gateway/service-plugins/install", { target, body })')).toEqual([]);
  expect(inspect('feature.ts', 'requestJson(0, "/api/v1/example", { headers: workspaceHeader(target) })')).toEqual([]);
  expect(inspect('feature.ts', 'const init = { method: "POST", headers: workspaceHeader(target) }; requestJson(0, "/api/v1/history", init)')).toEqual([]);
  expect(inspect(attach + '/browser/main.js', 'new WebSocket(url)')).toEqual([]);
  expect(inspect(attach + '/browser/other.js', 'new WebSocket(url)')).toHaveLength(1);
});
