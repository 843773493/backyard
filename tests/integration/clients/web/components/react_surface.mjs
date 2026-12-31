import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../../harness/js/run-context.mjs";
import { configureChromiumTemporaryDirectory } from "../workspace_files/chromium-temporary-directory.mjs";

const file = fileURLToPath(import.meta.url);
const scope = await TestRunContext.fromTestFile(file).prepare();
const runtime = scope.runtimeDir;
const observations = { classification: "Integration: 真实 ReactSurface 组件宿主，文件根与授权为显式 HTTP 替身，无 Gateway 或业务后端", errors: [], requests: [], apiRequests: [] };
let page;
let failure;
const { createServer } = await import(pathToFileURL(join(scope.projectRoot, "src/clients/web/node_modules/vite/dist/node/index.js")).href);

try {
  scope.addCleanup("ReactSurface Chromium 临时目录", await configureChromiumTemporaryDirectory(runtime));
  const vite = await createServer({
    configFile: false, root: dirname(file), cacheDir: join(runtime, "vite-cache"), logLevel: "error",
    plugins: [{ name: "react-surface-text-styles", enforce: "pre", async resolveId(id, importer) {
      if (id.endsWith(".css?text")) return this.resolve(id.replace(/\?text$/, "?inline"), importer, { skipSelf: true });
    } }],
    resolve: { dedupe: ["react", "react-dom"], alias: {
      react: join(scope.projectRoot, "src/clients/web/node_modules/react"),
      "react-dom": join(scope.projectRoot, "src/clients/web/node_modules/react-dom"),
    } },
    oxc: { decorator: { legacy: true }, jsx: { runtime: "automatic" } },
    // 首次挂载前固定共享 React 依赖，避免迟到预构建使同页持有两份模块实例。
    optimizeDeps: { entries: [join(dirname(file), "react_surface_harness.html")],
      include: ["react", "react-dom", "react-dom/client", "react/jsx-runtime", "react/jsx-dev-runtime"] },
    server: { host: "127.0.0.1", port: 0, fs: { allow: [scope.projectRoot] } },
  });
  scope.addCleanup("ReactSurface Vite", () => vite.close());
  await vite.listen();
  const address = vite.httpServer?.address();
  assert.ok(address && typeof address !== "string");
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined, headless: true });
  scope.addCleanup("ReactSurface Chromium", () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1200, height: 800 }, permissions: ["clipboard-read", "clipboard-write"] });
  scope.addCleanup("ReactSurface BrowserContext", () => context.close());
  page = await context.newPage();
  page.on("pageerror", error => observations.errors.push({ kind: "page", message: error.message }));
  page.on("console", message => {
    if (message.type() === "error") observations.errors.push({ kind: "console", message: message.text(), url: message.location().url });
  });
  page.on("requestfailed", request => observations.requests.push({ url: request.url(), error: request.failure()?.errorText }));
  await page.route("**/api/**", async route => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (!pathname.startsWith("/api/")) { await route.continue(); return; }
    const declared = request.method() === "GET";
    const data = declared && pathname === "/api/gateway/auth/local-credential" ? { token: "fixture-surface-token" }
      : declared && pathname === "/api/v1/workspace/files/roots" ? {
        workspace_uri: "backyard://workspace/backend_surface/resources/files/root",
        filesystem_uri: "backyard://gateway/gateway_surface/resources/files/root", filesystem_label: "装具文件系统",
      } : declared && /^\/api\/v1\/sessions\/(first|second)\/file-tree-settings$/.test(pathname) ? {
        session_id: pathname.split("/")[4], session_shortcuts: [],
      } : null;
    observations.apiRequests.push({ method: request.method(), pathname, declared: data !== null });
    await route.fulfill({ status: data ? 200 : 501, contentType: "application/json",
      body: JSON.stringify(data ? { code: 0, message: "ok", request_id: "req-surface", data } : { detail: "组件场景未声明此 API" }) });
  });
  await page.goto(`http://127.0.0.1:${address.port}/react_surface_harness.html`, { waitUntil: "networkidle", timeout: 30_000 });
  await page.waitForFunction(() => typeof window.reactSurfaceHarness?.mount === "function", null, { timeout: 30_000 });
  const outsideColors = () => page.locator("#outside").evaluate(element => Array.from(element.querySelectorAll("[data-bkyd-surface],.thread-resource-view-body"), node => getComputedStyle(node).backgroundColor));
  const before = await outsideColors();
  assert.deepEqual(before, ["rgb(21, 31, 41)", "rgb(21, 31, 41)", "rgb(21, 31, 41)"]);
  await page.evaluate(() => window.reactSurfaceHarness.mount());
  const first = page.locator("#first");
  const second = page.locator("#second");
  await expect(first.getByRole("button", { name: "first 计数 0", exact: true })).toBeVisible();
  await expect(second.getByRole("button", { name: "second 计数 0", exact: true })).toBeVisible();
  assert.deepEqual(await outsideColors(), before, "产品样式泄漏到了外层工作台");
  observations.styles = await first.locator(".backyard-react-surface").evaluate(host => {
    const root = host.shadowRoot;
    const color = selector => {
      const node = root?.querySelector(selector);
      if (!node) throw new Error(`样式检查缺少正向节点 ${selector}`);
      return getComputedStyle(node).backgroundColor;
    };
    return { layout: color('[data-bkyd-surface="layout"]'), panel: color('[data-bkyd-surface="panel"]'),
      expectedPanel: color('[data-testid="expected-panel"]'), auxiliary: color(".thread-resource-view-body") };
  });
  assert.equal(observations.styles.layout, "rgba(0, 0, 0, 0)");
  assert.equal(observations.styles.auxiliary, "rgba(0, 0, 0, 0)");
  assert.notEqual(observations.styles.panel, "rgba(0, 0, 0, 0)", "正向面板样式未加载");
  assert.equal(observations.styles.panel, observations.styles.expectedPanel);
  observations.resourceTabs = [];
  for (const tab of ["files", "tasks", "connections", "threads", "teams", "debug"]) {
    await first.getByRole("combobox", { name: "first 资源标签", exact: true }).selectOption(tab);
    const bodies = first.locator(".thread-resource-panel > .thread-resource-view-body");
    const mounted = tab === "teams" ? 6 : 5;
    await expect(bodies).toHaveCount(mounted);
    await expect(first.locator(".thread-resource-panel > .thread-resource-view-body:not([hidden])")).toHaveCount(1);
    const colors = await bodies.evaluateAll(elements => elements.map(element => ({
      surface: element.getAttribute("data-bkyd-surface"), background: getComputedStyle(element).backgroundColor,
    })));
    assert.deepEqual(colors, Array.from({ length: mounted }, () => ({ surface: "layout", background: "rgba(0, 0, 0, 0)" })));
    observations.resourceTabs.push({ tab, colors });
  }
  const tabs = first.getByRole("tablist");
  const files = tabs.getByRole("tab", { name: "文件", exact: true });
  const debug = tabs.getByRole("tab", { name: "调试", exact: true });
  const viewport = page.viewportSize();
  await expect(files.locator(".button-label")).toBeHidden();
  await first.evaluate(node => { node.style.width = "540px"; });
  await expect(files.locator(".button-label")).toBeVisible();
  await debug.dragTo(files);
  await expect(tabs.getByRole("tab").first()).toHaveAccessibleName("调试");
  await files.click();
  await expect(files).toHaveAttribute("aria-selected", "true");
  assert.deepEqual(page.viewportSize(), viewport);
  await first.evaluate(node => { node.style.width = ""; });
  await expect(files.locator(".button-label")).toBeHidden();

  const group = first.locator(".button-group-flush");
  const middle = group.getByRole("button", { name: "乙", exact: true });
  await middle.hover();
  const hint = first.getByRole("tooltip");
  await expect(hint).toHaveText("打开乙操作");
  await hint.hover();
  await expect(hint).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(hint).toBeHidden();
  for (const label of ["甲", "乙", "丙"]) {
    const button = group.getByRole("button", { name: label, exact: true });
    await button.click();
    await expect(first.getByLabel("first 活动操作")).toHaveText(label);
  }
  await group.getByRole("button", { name: "甲", exact: true }).press("Tab");
  await expect(middle).toBeFocused();
  await expect(hint).toHaveText("打开乙操作");
  await expect(middle).toHaveCSS("outline-style", "solid");
  await page.keyboard.press("Escape");
  await expect(hint).toBeHidden();
  const seams = await group.getByRole("button").evaluateAll(nodes => nodes.map(node => {
    const border = getComputedStyle(node, "::after");
    return [border.borderLeftWidth, border.borderRightWidth, border.borderImageSource];
  }));
  assert.deepEqual(seams.map(pair => pair.slice(0, 2)), [["2px", "0px"], ["0px", "0px"], ["0px", "2px"]]);
  assert(seams.every(border => border[2].includes("gradient")));

  const openModal = first.getByRole("button", { name: "first 打开对话框" });
  await openModal.click();
  const dialog = first.getByRole("dialog", { name: "first 测试对话框" });
  await openModal.evaluate(button => button.focus());
  await expect(openModal).not.toBeFocused();
  const menuTrigger = dialog.getByRole("button", { name: "打开选择列表" });
  await menuTrigger.click();
  const option = dialog.getByRole("option", { name: "一个选项" });
  await expect(option).toBeFocused();
  const bounds = await dialog.getByTestId("dialog-scroll-boundary").boundingBox();
  const optionBounds = await option.boundingBox();
  assert(optionBounds.y + optionBounds.height / 2 > bounds.y + bounds.height);
  assert(await option.evaluate(node => {
    const { x, y, width, height } = node.getBoundingClientRect();
    return node.contains(node.getRootNode().elementFromPoint(x + width / 2, y + height / 2));
  }), "对话框中的选择列表须越过触发器滚动边界并可操作");
  await page.keyboard.press("Escape");
  await expect(option).toBeHidden();
  await expect(menuTrigger).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(openModal).toBeFocused();
  observations.sharedControls = { splitWidth: true, tooltipPointerAndKeyboard: true, seams, modalFocusRestored: true, modalScrollBoundary: true };
  await first.getByRole("button", { name: "first 浮层", exact: true }).click();
  await expect(first.locator(".react-session-overlays").getByRole("note")).toHaveText("first 的浮层");
  await expect(second.getByRole("note")).toHaveCount(0);
  await page.evaluate(() => window.reactSurfaceHarness.focus());
  await expect(first.getByRole("textbox", { name: "first 输入", exact: true })).toBeFocused();
  await second.getByRole("button", { name: "second 计数 0", exact: true }).click();
  assert.equal(observations.errors.length, 0, JSON.stringify(observations.errors));

  observations.clipboard = [];
  for (const mode of ["success", "denied", "switch-focus"]) {
    await page.evaluate(mode => {
      const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
      const exec = document.execCommand;
      Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
      document.execCommand = () => {
        if (mode === "switch-focus") document.querySelector("#first .backyard-react-surface").shadowRoot.querySelector("input").focus();
        return mode !== "denied";
      };
      window.restoreClipboard = () => {
        if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard); else delete navigator.clipboard;
        document.execCommand = exec;
      };
    }, mode);
    const draft = second.getByRole("textbox", { name: "second 输入", exact: true });
    await draft.fill("保留的原草稿");
    // 直接触发按钮保留编辑器焦点，核对 fallback 清理不会抢走另一个宿主。
    await draft.evaluate(element => { element.focus(); element.setSelectionRange(2, 5); });
    await first.getByRole("button", { name: "first 复制", exact: true }).evaluate(element => element.click());
    await expect(first.getByLabel("first 复制结果", { exact: true })).toHaveText(mode === "denied" ? "denied" : "copied");
    await expect(draft).toHaveValue("保留的原草稿");
    await expect(mode === "switch-focus" ? first.getByRole("textbox", { name: "first 输入", exact: true }) : draft).toBeFocused();
    const state = await page.evaluate(() => ({ temporary: document.querySelectorAll('body > textarea').length,
      value: document.querySelector('#second .backyard-react-surface').shadowRoot.querySelector('input').value }));
    assert.equal(state.temporary, 0);
    observations.clipboard.push({ mode, ...state });
    await page.evaluate(() => window.restoreClipboard());
  }

  let classifiedErrorCount = 0;
  const turnStart = observations.errors.length;
  await page.evaluate(() => window.reactSurfaceHarness.failTurn());
  await expect(first.locator('.chat-turn-error')).toContainText('fixture-provider-initialization-failed');
  await expect(first.locator('.app-fatal-error')).toHaveCount(0);
  const turnDiagnostic = (await page.evaluate(() => window.reactSurfaceHarness.diagnostics)).at(-1);
  assert.ok(turnDiagnostic.includes('conversation_id=conversation-original'));
  assert.ok(turnDiagnostic.includes('完整原因保留在诊断中'));
  await expect(second.getByRole('button', { name: 'second 计数 1', exact: true })).toBeVisible();
  for (const error of observations.errors.slice(turnStart)) assert.ok(error.message.includes('fixture-provider-initialization-failed')
    || (error.kind === 'console' && error.message.startsWith('The above error occurred in the <FailingProvider> component:')), JSON.stringify(error));
  classifiedErrorCount += observations.errors.length - turnStart;
  observations.turnBoundary = { conversation_id: 'conversation-original', local: true, windowDiagnostic: turnDiagnostic };
  await page.evaluate(() => window.reactSurfaceHarness.recover());
  await expect(first.getByRole('button', { name: 'first 计数 0', exact: true })).toBeVisible();
  for (const [method, expected, component, count] of [
    ["failContext", "useAppState must be used within AppProvider", "ProviderLessConsumer", 1],
    ["failProvider", "fixture-provider-initialization-failed", "FailingProvider", 2],
  ]) {
    const start = observations.errors.length;
    if (method === "failProvider") await page.evaluate(() => window.reactSurfaceHarness.failSink());
    await page.evaluate(method => window.reactSurfaceHarness[method](), method);
    await expect(first.getByRole("alert")).toContainText(expected);
    await expect(first.getByRole("button", { name: "刷新页面", exact: true })).toBeVisible();
    observations.failureSummary ??= [];
    for (const width of [1200, 360]) {
      await page.setViewportSize({ width, height: 800 });
      const summary = await first.locator('.app-fatal-error-summary').evaluate(element => ({
        height: element.getBoundingClientRect().height, lineHeight: Number.parseFloat(getComputedStyle(element).lineHeight),
        text: element.textContent, title: element.getAttribute('title'),
      }));
      assert.ok(summary.height <= summary.lineHeight * 2 + 1, `故障摘要超过两行：${JSON.stringify(summary)}`);
      assert.equal(summary.title, null);
      observations.failureSummary.push({ method, width, ...summary });
    }
    await page.setViewportSize({ width: 1200, height: 800 });
    const details = first.locator('details');
    assert.equal(await details.getAttribute('open'), null);
    await first.getByText("安全诊断", { exact: true }).click();
    await expect(first.locator('pre')).toContainText(expected);
    await first.getByRole("button", { name: "复制安全诊断", exact: true }).click();
    await expect(first.getByRole('status', { name: '已复制', exact: true })).toBeVisible();
    assert.ok((await page.evaluate(() => navigator.clipboard.readText())).includes(expected));
    await expect(first.getByRole("note")).toHaveCount(0);
    await second.getByRole("button", { name: `second 计数 ${count}`, exact: true }).click();
    await expect(second.getByRole("button", { name: `second 计数 ${count + 1}`, exact: true })).toBeVisible();
    const errors = observations.errors.slice(start);
    if (method === "failContext") assert.ok((await page.evaluate(() => window.reactSurfaceHarness.diagnostics)).some(message => message.includes(expected)));
    else assert.ok(errors.some(error => error.kind === "console" && error.message.includes(expected)));
    for (const error of errors) {
      assert.ok(error.message.includes(expected)
        || (error.kind === "console" && error.message.startsWith(`The above error occurred in the <${component}> component:`)), JSON.stringify(error));
    }
    classifiedErrorCount += errors.length;
    await page.evaluate(() => window.reactSurfaceHarness.recover());
    await expect(first.getByRole("button", { name: "first 计数 0", exact: true })).toBeVisible();
    await expect(first.getByRole("alert")).toHaveCount(0);
    await expect(second.getByRole("button", { name: `second 计数 ${count + 1}`, exact: true })).toBeVisible();
  }
  await page.evaluate(() => {
    document.documentElement.style.setProperty("--bkyd-background-image", "linear-gradient(red, blue)");
  });
  for (const region of [first, second]) {
    assert.equal(await region.locator(".backyard-react-surface").evaluate(host => getComputedStyle(host).getPropertyValue("--bkyd-background-image")), "linear-gradient(red, blue)");
  }
  const beforeDispose = await page.evaluate(() => window.reactSurfaceHarness.events);
  await page.evaluate(() => window.reactSurfaceHarness.dispose());
  const afterDispose = await page.evaluate(() => window.reactSurfaceHarness.events);
  assert.deepEqual(afterDispose, [...beforeDispose, "first:unmounted"]);
  assert.equal(afterDispose.filter(event => event === "second:mounted").length, 1);
  assert.equal(afterDispose.filter(event => event === "second:unmounted").length, 0);
  assert.deepEqual(await outsideColors(), before);
  assert.equal(observations.errors.length, classifiedErrorCount, "存在未归因的浏览器错误");
  assert.deepEqual(observations.requests, []);
  assert.ok(observations.apiRequests.every(request => request.declared), JSON.stringify(observations.apiRequests));
  observations.lifecycle = afterDispose;
} catch (error) {
  failure = error;
  if (page) {
    try { observations.themeState = await page.evaluate(() => ({
      hosts: Array.from(document.querySelectorAll(".backyard-react-surface"), host => ({
        background: getComputedStyle(host).backgroundImage,
        pageBackground: host.style.getPropertyValue("--bkyd-page-background"),
        colorScheme: getComputedStyle(host).colorScheme,
      })),
    })); }
    catch (diagnosticError) { failure = new AggregateError([failure, diagnosticError], "场景和主题诊断均失败"); }
    try { await page.screenshot({ path: join(scope.artifactsDir, "failure.png"), fullPage: true }); }
    catch (screenshotError) { failure = new AggregateError([failure, screenshotError], "场景和截图均失败"); }
  }
} finally {
  try { await scope.close(); }
  catch (cleanupError) { failure = failure ? new AggregateError([failure, cleanupError], "场景和清理均失败") : cleanupError; }
}
await writeFile(join(scope.artifactsDir, "observations.json"), JSON.stringify(observations, null, 2) + "\n");
await scope.writeResult(failure ? "failed" : "passed", { ...observations, error: failure ? String(failure) : null });
if (failure) throw failure;
