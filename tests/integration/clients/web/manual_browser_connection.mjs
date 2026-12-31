import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { filePreviewEditor } from "../../../support/workbench/file-preview.mjs";
import { dirname, join } from "node:path";
import { readFile, writeFile } from "node:fs/promises";
import process from "node:process";
import { chromium } from "playwright";
import { expect } from "playwright/test";

import { TestRunContext } from "../../../harness/js/run-context.mjs";

function requiredEnvironment(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}

function assertCondition(condition, message) {
  if (!condition) throw new Error(message);
}

let baseUrl = requiredEnvironment("BACKYARD_E2E_BASE_URL");
const fixture = JSON.parse(requiredEnvironment("BACKYARD_E2E_FIXTURE"));
const resultPath = requiredEnvironment("BACKYARD_E2E_RESULT_PATH");
const screenshotPath = requiredEnvironment("BACKYARD_E2E_SCREENSHOT_PATH");
const contrastPort = process.env.BACKYARD_BROWSER_CONTRAST_PORT;
const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined;

const runContext = TestRunContext.fromTestFile("tests/integration/clients/web/test_manual_browser_connection.py");
let context;
let page;
let executionError;
const consoleErrors = [];
const pageErrors = [];
const requestFailures = [];
const traffic = [];
const recordingStates = [];
const screenshotMessages = [];
const wheelMessages = [];
let ownerView;
let trafficPhase = "initialization";
function observeBusinessRequests(client, name) {
  client.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (!/^\/api\/(?:gateway|v1)\//.test(path)
      || /^\/api\/gateway\/attach\//.test(path) || (/\.[a-z]+$/i.test(path) && request.resourceType() !== "fetch")) return;
    const sample = { phase: trafficPhase, client: name, method: request.method(), path, time: Date.now() };
    traffic.push(sample);
  });
}
let delayedInitialSnapshot = false;
let delayedClientModule = false;
let delayedClientStylesheet = false;
let releaseClientStylesheet;
const clientStylesheetGate = new Promise((resolve) => { releaseClientStylesheet = resolve; });
let clientModuleCacheControl = null;
let abortClientModuleOnce = false;
const result = {
  schema_version: 1,
  browser_id: null,
  popup_count: 0,
  preview_owner: null,
  creation_owner: null,
  attach_url: null,
  transition: null,
  final: null,
  random_uuid_unavailable: null,
  recovery: null,
  tab_and_navigation_failure: null,
};

// 共享宿主机上其他项目的 Docker 网络变更会触发 Chromium 网络变更通知，
// 批量中断在飞的 loopback 请求（ERR_NETWORK_CHANGED，attach 模块图加载失败）。
// attach 资源改由测试进程代取并回注，绕开浏览器网络栈；资源仍来自真实 Gateway。
async function fetchThroughRoute(route) {
  const response = await route.fetch();
  await route.fulfill({ response });
}

try {
  let browser, native;
  if (fixture.native) {
    const { launchElectron } = await import("../electron/launch.mjs");
    result.boundary = "打包 Electron 与真实 Gateway／Workspace Browser";
    native = await launchElectron({ run: runContext, result, usePage: value => { page = value; } });
    baseUrl = native.baseUrl;
    context = page.context();
    await page.setViewportSize({ width: 1600, height: 1000 });
  } else {
    browser = await chromium.launch({ executablePath, headless: true,
      args: contrastPort ? [`--remote-debugging-port=${contrastPort}`] : [] });
    runContext.addCleanup("手动连接 Chromium", () => browser.close());
    context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
    runContext.addCleanup("手动连接 context", () => context.close());
    page = await context.newPage();
  }
  observeBusinessRequests(context, "A");
  page.on("websocket", socket => {
    if (!new URL(socket.url()).pathname.endsWith("/services/socket/browser")) return;
    socket.on("framesent", ({ payload }) => {
      if (typeof payload !== "string") return;
      const message = JSON.parse(payload);
      if (message.type === "pointer" && message.action === "wheel") wheelMessages.push(message);
      if (message.type === "captureScreenshot" || message.code === "F8" || message.key === "F8") screenshotMessages.push(message.type);
    });
    socket.on("framereceived", ({ payload }) => {
      if (typeof payload !== "string") return;
      const { state } = JSON.parse(payload);
      if (state?.runtime_generation && state.page_id) ownerView = {
        clients: state.client_count, generation: state.runtime_generation, page: state.page_id,
      };
      const rec = state?.recording;
      if (!rec) return;
      const previous = recordingStates.at(-1);
      if (previous?.phase !== rec.phase || previous?.capture?.id !== rec.capture?.id) recordingStates.push(rec);
    });
  });
  // 控制台错误、页面异常与失败请求留档，失败时随结果输出，便于定位 attach 链路问题。
  context.on("console", (message) => {
    if (message.type() === "error") {
      consoleErrors.push(`${Date.now()} ${message.text()}`);
    }
  });
  context.on("pageerror", (error) => {
    pageErrors.push(`${Date.now()} ${error.message}`);
  });
  context.on("requestfailed", (request) => {
    requestFailures.push(
      `${Date.now()} ${request.method()} ${request.url()} ${request.failure()?.errorText ?? ""}`,
    );
  });
  context.on("response", (response) => {
    if (response.url().includes("/api/gateway/attach/browser/main.js")) {
      clientModuleCacheControl = response.headers()["cache-control"] || null;
    }
  });

  await context.route("**/api/v1/resources/*", async (route) => {
    const request = route.request();
    if (!fixture.filePreview && !delayedInitialSnapshot && request.method() === "GET") {
      delayedInitialSnapshot = true;
      await new Promise((resolve) => setTimeout(resolve, 600));
    }
    await fetchThroughRoute(route);
  });
  await context.route("**/api/gateway/attach/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (/^\/api\/gateway\/attach\/(browser|terminal)\/?$/.test(url.pathname)) {
      // 文档必须直连加载：CDP fulfill 会让文档失去本地地址归属，
      // 触发 Chrome Local Network Access 检查阻断后续 WebSocket（ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS）。
      await route.continue();
      return;
    }
    if (fixture.filePreview) return fetchThroughRoute(route);
    if (!delayedClientStylesheet && url.pathname === "/api/gateway/attach/browser/styles.css") {
      delayedClientStylesheet = true;
      await clientStylesheetGate;
    }
    if (url.pathname === "/api/gateway/attach/browser/main.js") {
      if (abortClientModuleOnce) {
        abortClientModuleOnce = false;
        await route.abort("failed");
        return;
      }
      if (!delayedClientModule) {
        delayedClientModule = true;
        await new Promise((resolve) => setTimeout(resolve, 600));
      }
    }
    await fetchThroughRoute(route);
  });

  const target = new URL("/", baseUrl);
  await page.goto(target.href, { waitUntil: "domcontentloaded", timeout: 30_000 });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
  if (fixture.sshTarget) {
    const row = page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`);
    const toggleWorkspace = row.locator("button.session-resource-expand-toggle");
    if (await toggleWorkspace.getAttribute("aria-expanded") !== "true") await toggleWorkspace.click();
  }
  await page.locator(`button[data-session-id="${fixture.sessionId}"]`).dblclick();
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${fixture.workspaceId}"][data-session-id="${fixture.sessionId}"][data-thread-id="${fixture.threadId}"]`);
  await expect(thread).toBeVisible({ timeout: 30000 });
  const toggle = thread.getByRole("button", { name: "切换会话资源", exact: true });
  if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
  if (fixture.filePreview) {
    await thread.getByRole("tab", { name: "文件", exact: true }).click();
    const outer = thread.locator(".native-thread-layout > .layout-sash");
    const drag = async (sash, delta) => {
      const box = await sash.boundingBox();
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.mouse.move(box.x + box.width / 2 + delta, box.y + box.height / 2, { steps: 5 });
      await page.mouse.up();
    };
    await drag(outer, -330);
    const tree = thread.getByRole("tree", { name: "工作区文件树" });
    await tree.getByText("browser-preview-test", { exact: true }).click();
    const file = tree.locator("button.files-tree-item").filter({ hasText: "browser-preview-fixture.html" });
    const uri = await file.getAttribute("data-file-uri");
    await file.click();
    const preview = thread.locator(".workspace-preview-panel");
    const frame = preview.frameLocator("iframe");
    await expect(frame.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label"))
      .toHaveText("HTML scoped resources", { timeout: 45000 });
    const sash = thread.locator(".has-shared-preview > .layout-sash");
    const width = () => thread.locator(".has-shared-preview > .thread-resource-panel").evaluate(node => node.clientWidth);
    const initial = await width();
    assertCondition(initial <= 260 && initial < (await preview.boundingBox()).width, "目录挤占网页");
    await drag(sash, -65);
    const chosen = await width();
    assertCondition(chosen > initial + 50, "拖动未增加目录宽度");
    await sash.press("ArrowRight");
    await expect.poll(width).toBe(chosen - 20);
    await page.screenshot({ path: join(dirname(resultPath), "file-browser.png") });
    const selectTheme = async name => {
      const selecting = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
      const picker = page.locator(".quick-input-widget input");
      await picker.fill(name);
      await page.locator(".quick-input-list .monaco-list-row").filter({ hasText: name }).first().click();
      await selecting;
    };
    const contrast = async (name, selector) => {
      const { stdout, stderr } = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
        "--cdp", `http://127.0.0.1:${contrastPort}`, "--selector", selector], { timeout: 25000 });
      await writeFile(join(dirname(resultPath), `${name}.log`), stdout + stderr);
      await page.screenshot({ path: join(dirname(resultPath), `${name}.png`) });
    };
    if (contrastPort) {
      for (const name of ["Light Modern", "Dark Modern"]) {
        await selectTheme(name);
        await contrast(`file-preview-${name}`, ".backyard-react-surface >> .has-shared-preview");
      }
    }
    const stopped = page.waitForResponse(r => /resources\/[^/]+\/stop$/.test(r.url()));
    await preview.getByRole("button", { name: "源码", exact: true }).click();
    await filePreviewEditor(page, thread, uri);
    assertCondition((await stopped).ok(), "切换到源码后未释放预览浏览器");
    await sash.dblclick();
    await expect.poll(width).toBe(initial);
    await outer.dblclick();
    await preview.locator(".codicon-close").click();
    result.filePreview = { initial, chosen };

    // 独立标签从文件右键打开源码，分别通过标签右键、编辑器工具栏在原组和侧边预览。
    const menuItem = name => page.getByRole("menuitem", { name, exact: true });
    const same = "打开 HTML 预览", side = "在侧边打开 HTML 预览";
    const closeActive = () => page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
    const sourceFile = tree.locator("button.files-tree-item").filter({ hasText: "other-document.html" });
    await sourceFile.click({ button: "right" });
    await expect(menuItem(same)).toBeVisible();
    await expect(menuItem(side)).toBeVisible();
    await menuItem("在编辑器中打开").click({ delay: 120 });
    const sourceTab = page.locator(".tabs-container .tab.active:visible").filter({ hasText: "other-document.html" });
    const sourceEditor = page.locator(".editor-instance:visible .monaco-editor .view-lines").last();
    await expect(sourceEditor).toContainText("未明确打开的预览文件");
    await sourceTab.click({ button: "right" });
    await expect(menuItem(side)).toBeVisible();
    await menuItem(same).click({ delay: 120 });
    const pageTitle = page.frameLocator(".editor-instance:visible .workspace-runtime-preview iframe")
      .locator("#browser-tab-list .browser-tab.is-active .browser-tab-label");
    await expect(pageTitle).toHaveText("未明确打开的预览文件", { timeout: 45000 });
    await expect(page.locator(".editor-group-container:visible")).toHaveCount(1);
    const closePreview = async () => {
      const stopped = page.waitForResponse(r => /resources\/[^/]+\/stop$/.test(r.url()));
      await closeActive();
      assertCondition((await stopped).ok(), "独立预览关闭后未释放浏览器");
    };
    await closePreview();
    await expect(sourceEditor).toContainText("未明确打开的预览文件");
    for (const name of contrastPort ? ["Light Modern", "Dark Modern"] : [null]) {
      if (name) await selectTheme(name);
      await sourceEditor.click({ button: "right", position: { x: 25, y: 8 } });
      await expect(menuItem(same)).toBeVisible();
      await expect(menuItem(side)).toBeVisible();
      const previous = await menuItem(side).evaluate(item => {
        const actions = [...item.closest(".monaco-menu").querySelectorAll('[role="menuitem"]')];
        return actions[actions.indexOf(item) - 1]?.textContent;
      });
      assertCondition(previous?.includes(same), "两条 HTML 预览命令应相邻");
      if (name) {
        const scope = await menuItem(side).evaluate(item =>
          item.getRootNode() instanceof ShadowRoot ? ".shadow-root-host >> .context-view .monaco-menu" : ".context-view .monaco-menu");
        await contrast(`html-editor-menu-${name}`, scope);
      }
      await page.keyboard.press("Escape");
    }
    const toolbar = page.locator(".editor-group-container.active .editor-actions");
    await expect(toolbar.locator(".codicon-preview:visible")).toBeVisible();
    await toolbar.locator(".codicon-open-preview:visible").click();
    await expect(pageTitle).toHaveText("未明确打开的预览文件", { timeout: 45000 });
    await expect(page.locator(".editor-group-container:visible")).toHaveCount(2);
    await sourceEditor.click({ position: { x: 25, y: 8 } });
    await page.keyboard.press("Control+a");
    await page.keyboard.press("Backspace");
    await page.keyboard.insertText("<title>已保存的预览</title>\n<style>body{font:18px sans-serif;padding:3em;background:#f2f7ff;color:#173563}</style>\n<h1>HTML 预览</h1>\n<p>保存源码后，右侧网页自动刷新。</p>");
    await expect(pageTitle).toHaveText("未明确打开的预览文件");
    const previewFrame = page.locator(".editor-instance:visible .workspace-runtime-preview iframe");
    const originalUrl = await previewFrame.getAttribute("src");
    await page.keyboard.press("Control+s");
    await expect(pageTitle).toHaveText("已保存的预览", { timeout: 30000 });
    await expect(previewFrame).toHaveAttribute("src", originalUrl);
    await page.screenshot({ path: join(dirname(resultPath), "html-editor-side.png") });
    await page.locator(".tabs-container .tab:visible").filter({ hasText: "预览 other-document.html" }).click();
    await closePreview();
    await sourceTab.click();
    await closeActive();
    await expect(thread).toBeVisible();
  } else {
  await thread.getByRole("tab", { name: "运行与连接", exact: true }).click();
  await thread.getByRole("button", { name: /新建连接/ }).click();

  const createResponsePromise = page.waitForResponse(
    (response) => response.request().method() === "POST"
      && response.url().includes("/api/v1/resources/browsers"),
    { timeout: 40_000 },
  );
  page.on("popup", () => { result.popup_count += 1; });
  const initialAttachStart = performance.now();
  await page.getByRole("menuitem", { name: /新建浏览器/ }).click();
  const createResponse = await createResponsePromise;
  assertCondition(createResponse.ok(), `新建浏览器请求失败: ${createResponse.status()}`);
  const createPayload = await createResponse.json();
  const browserId = createPayload?.data?.resource_id;
  assertCondition(typeof browserId === "string" && browserId, "新建浏览器响应缺少 resource_id");
  result.browser_id = browserId;
  const creation = createResponse.request().postDataJSON();
  const creationHeaders = await createResponse.request().allHeaders();
  result.creation_owner = { gatewayId: creationHeaders["x-backyard-target-gateway-id"],
    workspaceId: creationHeaders["x-backyard-workspace-id"],
    sessionId: creation.session_id, threadId: creation.thread_id };
  assertCondition(result.creation_owner.gatewayId === fixture.gatewayId
    && result.creation_owner.workspaceId === fixture.workspaceId
    && result.creation_owner.sessionId === fixture.sessionId && result.creation_owner.threadId === fixture.threadId,
  `新建浏览器请求归属错误: ${JSON.stringify(result.creation_owner)}`);
  result.preview_owner = { workspaceId: await thread.getAttribute("data-workspace-id"),
    sessionId: await thread.getAttribute("data-session-id"), threadId: await thread.getAttribute("data-thread-id") };

  // iframe title 由资源显示名拼接（含浏览器标题，导航后会变化），
  // 改用包含 browserId 的 src 属性稳定定位。
  const iframeSelector = `iframe[src*="browserId=${encodeURIComponent(browserId)}"]`;
  const preview = thread.getByRole("region", { name: "运行时预览", exact: true });
  const iframe = preview.locator(iframeSelector);
  await iframe.waitFor({ state: "visible", timeout: 15_000 });
  result.attach_url = await iframe.getAttribute("src");
  assertCondition(
    result.attach_url?.includes(`/api/gateway/attach/browser/`)
      && result.attach_url.includes(`workspaceId=${encodeURIComponent(fixture.workspaceId)}`)
      && result.attach_url.includes(`target_gateway_id=${encodeURIComponent(fixture.gatewayId)}`)
      && result.attach_url.includes(`browserId=${encodeURIComponent(browserId)}`),
    `浏览器预览未使用 Gateway attach 地址: ${result.attach_url}`,
  );

  const attachedPage = preview.frameLocator(iframeSelector);
  const resourceSwitch = attachedPage.getByLabel("切换会话资源", { exact: true });
  const chooseSessionResource = async (name) => {
    await resourceSwitch.click();
    await attachedPage.getByRole("button", { name, exact: true }).click();
  };
  const attachControl = attachedPage.locator("#attach-toggle");
  const statusLine = attachedPage.locator("#status-line");
  const overlay = attachedPage.locator("#screen-overlay");
  const address = attachedPage.getByRole("textbox", { name: "浏览器地址" });
  const targetUrl = "data:text/html;charset=utf-8," + encodeURIComponent(`
    <title>Manual Ready</title>
    <style>
      body{margin:0;background:#eff5f3;color:#183e34;font:18px system-ui}
      header{background:#174e43;color:white;padding:22px 44px;font-weight:650}
      article{max-width:740px;margin:60px auto;padding:0 28px}
      h1{font-size:42px;margin:6px 0 16px} p{line-height:1.6}
      label{display:block;margin:30px 0 6px;font-weight:600}
      input,button{font:inherit;padding:12px 16px;border-radius:8px;border:1px solid #8aa194}
      button{background:#174e43;color:white;margin-left:6px}
      .hint{visibility:hidden;background:#e9c55d;padding:10px;margin-top:16px}
      button:hover + .hint,button:focus + .hint{visibility:visible}
      body:has(button:hover)::after{content:"";position:fixed;inset:10px auto auto 10px;width:30px;height:30px;background:#f0c000}
      footer{margin-top:64px;padding-top:18px;border-top:1px solid #adc5bb}
    </style>
    <header onclick="history.replaceState(null, '', '#without-repaint')">浏览器工作台 · 验收页面</header>
    <article>
      <small>WORKSPACE BROWSER</small><h1>远端网页可直接操作</h1>
      <p>这是由目标工作区 Browser 实际渲染的网页。下面的输入框与按钮用于验证会话内输入和悬停反馈。</p>
      <label for="sample">输入验证</label>
      <input id="sample" placeholder="在远端页面键入内容" oninput="document.querySelector('header').style.background=this.value==='Workbench'?'#1440b0':''"><button>悬停查看</button><div class="hint">这是鼠标悬停后才出现的内容。</div>
      <footer>画面与输入经当前会话的 Gateway 连接传输。</footer>
    </article>
  `);
  await address.fill(targetUrl);
  await address.press("Enter");
  result.transition = {
    status: (await statusLine.textContent())?.trim() || "",
    overlay: (await overlay.textContent())?.trim() || "",
    queuedAddress: await address.inputValue(),
    documentUrl: await attachedPage.locator("body").evaluate(() => window.location.href),
  };
  const transitionText = Object.values(result.transition).join(" ");
  assertCondition(!transitionText.includes("等待连接"), `初始化阶段出现虚假等待状态: ${transitionText}`);
  assertCondition(!transitionText.includes("未连接"), `初始化阶段出现虚假未连接状态: ${transitionText}`);
  assertCondition(
    /初始化|连接中|正在.*连接/.test(transitionText),
    `初始化阶段没有明确连接反馈: ${transitionText}`,
  );
  assertCondition(result.transition.queuedAddress === targetUrl, "初始化阶段提交的 URL 没有保留");
  assertCondition(result.transition.documentUrl === result.attach_url, "初始化阶段回车改变了 attach 页的 owner 地址");
  assertCondition(delayedClientStylesheet, "初始化阶段没有阻塞真实样式加载");
  releaseClientStylesheet();

  await expect(attachControl).toHaveAttribute("data-mode", "attached", { timeout: 20_000 });

  const focusedElement = await attachedPage.locator("body").evaluate(
    () => document.activeElement?.id || "",
  );
  assertCondition(focusedElement === "address-input", `空白浏览器连接后焦点不在地址栏: ${focusedElement}`);
  await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("Manual Ready", { timeout: 20_000 });
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  await attachedPage.getByText("设备与画面", { exact: true }).click();
  const follow = attachedPage.getByLabel("视口跟随窗口");
  const quality = attachedPage.getByLabel("传输画质");
  const width = attachedPage.getByLabel("视口宽度");
  const height = attachedPage.getByLabel("视口高度");
  const pictureArea = attachedPage.locator("#screen-scroll");
  const expectFollowing = () => expect.poll(async () => {
    const [availableWidth, availableHeight] = await pictureArea.evaluate(node => [node.clientWidth, node.clientHeight]);
    return Number(await width.inputValue()) === availableWidth && Number(await height.inputValue()) === availableHeight;
  }).toBe(true);
  await expect(follow).toBeChecked();
  await expectFollowing();
  await page.setViewportSize({ width: 1510, height: 950 });
  await expectFollowing();
  await page.setViewportSize({ width: 1600, height: 1000 });
  await expectFollowing();
  const followedSize = [await width.inputValue(), await height.inputValue()];
  const countFramePixels = () => attachedPage.locator("#screen-canvas").evaluate(element => element.width * element.height);
  const framePixelsBefore = await countFramePixels();
  await quality.selectOption("economy");
  await expect(quality).toHaveValue("economy");
  await expect.poll(countFramePixels).toBeLessThanOrEqual(550_000);
  expect(await countFramePixels()).toBeLessThan(framePixelsBefore);
  await expect(width).toHaveValue(followedSize[0]);
  await expect(height).toHaveValue(followedSize[1]);
  await expect(attachedPage.locator("#browser-view-delivery")).toContainText("画面下行");
  result.followWindow = {
    viewport: followedSize.map(Number),
    balancedPixels: framePixelsBefore,
    economyPixels: await countFramePixels(),
    delivery: await attachedPage.locator("#browser-view-delivery").textContent(),
  };
  await quality.selectOption("balanced");
  await expect(quality).toBeEnabled();
  await expect(quality).toHaveValue("balanced");
  // 后续坐标、静态布局和录制仍在显式固定视口验收。
  await width.fill("1120");
  await height.fill("900");
  await attachedPage.getByRole("button", { name: "应用视口尺寸" }).click();
  await expect(follow).not.toBeChecked();
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  result.final = {
    attached: (await attachControl.getAttribute("data-mode")) === "attached",
    focusedElement,
    submittedDuringInitialization: true,
    firstNavigationTitle: "Manual Ready",
    delayedInitialSnapshot,
    delayedClientModule,
    delayedClientStylesheet,
    clientModuleCacheControl,
  };
  await expect(overlay).toBeHidden({ timeout: 20_000 });
  const picture = attachedPage.locator("#screen-canvas");
  const hasGreenFrame = () => picture.evaluate(element => {
    const [red, green, blue] = element.getContext("2d").getImageData(20, 20, 1, 1).data;
    return red < 55 && green > 55 && green < 100 && blue < 85;
  });
  await expect.poll(hasGreenFrame).toBe(true);
  result.initialAttachMs = performance.now() - initialAttachStart;
  trafficPhase = "active";
  // 只改 URL，不改像素：新文档版本不应依赖 Chromium 再产生一次重绘。
  await picture.click({ position: { x: 20, y: 20 } });
  await expect(address).toHaveValue(/#without-repaint$/);
  await expect(overlay).toBeHidden();
  await expect.poll(hasGreenFrame).toBe(true);
  result.navigationFrameKept = true;
  await expect(resourceSwitch).toBeVisible();
  const stage = await attachedPage.locator("#screen-stage").boundingBox();
  const frame = await iframe.boundingBox();
  const region = await thread.locator(".native-thread-browser").boundingBox();
  await expect.poll(() => attachedPage.locator("#screen-canvas").evaluate(element => [element.width, element.height]),
    { timeout: 20_000 }).toEqual([1120, 900]);
  const canvasBox = await attachedPage.locator("#screen-canvas").boundingBox();
  const visibleHeight = (box) => Math.max(0, Math.min(box.y + box.height, region.y + region.height) - Math.max(box.y, region.y));
  result.layout = { browserHeight: region.height, viewportHeight: visibleHeight(stage), canvasHeight: visibleHeight(canvasBox) };
  assertCondition(result.layout.viewportHeight / region.height >= 0.8 && result.layout.canvasHeight / region.height >= 0.8,
    `默认布局画面不足 80%: ${JSON.stringify(result.layout)}；iframe=${JSON.stringify(frame)}`);
  assertCondition(await thread.locator(".resource-panel").count() === 0, "资源列表仍与浏览器并排");
  const composer = thread.getByTestId("composer-input");
  await composer.focus();
  await page.keyboard.press("F8");
  await expect(composer).toBeFocused();
  assertCondition(!screenshotMessages.length, "Composer 中的 F8 泄露到了浏览器");
  await attachedPage.locator("#screen-canvas").click({ position: { x: Math.round(canvasBox.width * 0.30), y: Math.round(canvasBox.height * 0.358) } });
  const inputProxy = attachedPage.locator("#browser-input-proxy");
  await expect(inputProxy).toBeFocused();
  await page.keyboard.type("Workbench");
  await expect.poll(() => attachedPage.locator("#screen-canvas").evaluate(element => {
    const [red, green, blue] = element.getContext("2d").getImageData(20, 20, 1, 1).data;
    return blue > 140 && blue > red * 2 && blue > green * 2;
  }), { timeout: 20_000 }).toBe(true);
  result.initialInteractiveMs = performance.now() - initialAttachStart;
  result.layout.viewportRatio = result.layout.viewportHeight / result.layout.browserHeight;
  result.layout.canvasRatio = result.layout.canvasHeight / result.layout.browserHeight;
  await picture.hover({ position: { x: Math.round(canvasBox.width * 0.455), y: Math.round(canvasBox.height * 0.411) } });
  await expect.poll(() => picture.evaluate(element => {
    const [red, green, blue] = element.getContext("2d").getImageData(20, 20, 1, 1).data;
    return red > 190 && green > 130 && blue < 100;
  }), { timeout: 15_000 }).toBe(true);
  await page.screenshot({ path: join(dirname(screenshotPath), "browser-in-session.png") });
  await page.keyboard.down("F8");
  await page.keyboard.down("F8");
  await page.keyboard.up("F8");
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  await expect(attachedPage.locator("#saved-browser-capture")).toBeVisible();
  assertCondition(JSON.stringify(screenshotMessages) === '["captureScreenshot"]', `截图按键产生了额外的远端消息: ${screenshotMessages}`);
  result.screenshotShortcutMessages = screenshotMessages;
  if (fixture.native) {
    await native.leave();
    result.nativeCaptureSaved = true;
  } else {
  const captureDownload = page.waitForEvent("download");
  await attachedPage.locator("#saved-browser-capture").click();
  const downloadedCapture = await captureDownload;
  const downloadedCapturePath = join(dirname(screenshotPath), "browser-hover-capture.jpg");
  await downloadedCapture.saveAs(downloadedCapturePath);
  const capture = await readFile(downloadedCapturePath);
  result.capture = await picture.evaluate(async (_element, jpeg) => {
    const bitmap = await createImageBitmap(new Blob([Uint8Array.from(atob(jpeg), char => char.charCodeAt(0))], { type: "image/jpeg" }));
    const ctx = new OffscreenCanvas(bitmap.width, bitmap.height).getContext("2d");
    ctx.drawImage(bitmap, 0, 0);
    const [red, green, blue] = ctx.getImageData(20, 20, 1, 1).data;
    bitmap.close();
    return { hoverPreserved: red > 190 && green > 130 && blue < 100, bytes: atob(jpeg).length };
  }, capture.toString("base64"));
  result.capture.id = downloadedCapture.suggestedFilename();
  assertCondition(result.capture.hoverPreserved, "保存的远端画面丢失悬停状态");
  const toolbar = attachedPage.locator(".url-toolbar");
  const toolbarHeight = (await toolbar.boundingBox()).height;
  const recordingStarted = performance.now();
  await attachedPage.locator('[data-recording-action="start"]').click();
  const recorder = attachedPage.locator("#browser-recording");
  await expect(recorder).toHaveAttribute("data-phase", "recording", { timeout: 20_000 });
  assertCondition((await toolbar.boundingBox()).height === toolbarHeight, "录制状态增加了常驻控制行");
  await recorder.locator("summary").click();
  await recorder.getByRole("button", { name: "暂停录制" }).click();
  await expect(recorder).toHaveAttribute("data-phase", "paused");
  const pausedAt = performance.now();
  // 用真实暂停区间区分媒体时间轴与墙上时间，不以状态标签作为唯一证据。
  await new Promise(resolve => setTimeout(resolve, 2_000));
  await recorder.getByRole("button", { name: "继续录制" }).click();
  await expect(recorder).toHaveAttribute("data-phase", "recording");
  const pausedMs = performance.now() - pausedAt;
  await recorder.getByRole("button", { name: "停止并保存" }).click();
  await expect(recorder).toHaveAttribute("data-phase", "saved");
  const recordingElapsedMs = performance.now() - recordingStarted;
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  const videoPath = join(dirname(screenshotPath), "browser-recording.webm");
  const saveRecording = async path => {
    const save = attachedPage.locator("#saved-browser-recording");
    await expect(save).toBeVisible({ timeout: 5000 });
    const [download] = await Promise.all([page.waitForEvent("download"), save.click()]);
    await download.saveAs(path);
    return readFile(path);
  };
  const decodeWebm = async bytes => page.evaluate(async encoded => {
    const blob = new Blob([Uint8Array.from(atob(encoded), char => char.charCodeAt(0))], { type: "video/webm" });
    const video = document.createElement("video");
    const url = URL.createObjectURL(blob);
    try {
      const decoded = new Promise((resolve, reject) => {
        video.onloadeddata = resolve;
        video.onerror = () => reject(new Error(video.error?.message || "WebM 解码失败"));
      });
      video.src = url;
      await decoded;
      return { bytes: blob.size, duration: video.duration, width: video.videoWidth, height: video.videoHeight };
    } finally {
      URL.revokeObjectURL(url);
    }
  }, bytes.toString("base64"));
  result.recording = await decodeWebm(await saveRecording(videoPath));
  assertCondition(result.recording.duration > 0 && result.recording.width === 1120 && result.recording.height === 900
    && result.recording.bytes <= 1_000_000_000, `录制尺寸或时长错误: ${JSON.stringify(result.recording)}`);
  Object.assign(result.recording, { elapsedMs: recordingElapsedMs, pausedMs });
  assertCondition(pausedMs >= 2_000 && result.recording.duration * 1000 < pausedMs
    && recordingElapsedMs - result.recording.duration * 1000 >= pausedMs - 500,
  `暂停时间进入了 WebM：${JSON.stringify(result.recording)}`);
  const activate = id => page.locator(`button[data-session-id="${id}"]`).dblclick();
  const conversationTab = threadId => page.locator(`.tabs-container .tab[data-resource-name="${threadId}"]`);
  const otherComposer = fixture.otherThread && page.locator(
    `section.backyard-thread[data-thread-id="${fixture.otherThread.threadId}"]`).getByTestId("composer-input");
  const ensureAttached = async () => {
    if (!await iframe.isVisible()) {
      await thread.getByRole("tab", { name: "运行与连接", exact: true }).click();
      await thread.locator('[data-resource-kind="browser"] .resource-tree-main').click();
    }
    await expect(attachedPage.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
  };
  if (otherComposer) {
    await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: target.origin });
    await activate(fixture.otherThread.sessionId);
    await otherComposer.fill("第二个 Thread 的草稿");
    await conversationTab(fixture.threadId).click();
    await composer.fill("来源 Thread 的草稿");
    await ensureAttached();
    await expect(overlay).toBeHidden();
    await page.evaluate(() => navigator.clipboard.writeText("原剪贴板"));
  }
  const previewFile = fixture.sshTarget ? "browser-ssh-preview-fixture.html" : "browser-preview-fixture.html";
  const openHtml = async () => {
    if (await attachedPage.locator("#browser-tools").getAttribute("open") === null) {
      await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
    }
    await attachedPage.getByRole("button", { name: "打开 HTML 文件…" }).click();
    const htmlPicker = page.locator(".quick-input-widget input[type=text]");
    await expect(htmlPicker).toBeVisible();
    await htmlPicker.fill(previewFile);
    await expect(page.locator(".quick-input-widget .quick-input-list").getByText(previewFile, { exact: true })).toBeVisible({ timeout: 15_000 });
    await htmlPicker.press("Enter");
    await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("HTML scoped resources", { timeout: 20_000 });
    await expect(address).toHaveValue(previewFile);
  };
  const expectHtmlFrame = () => expect.poll(() => picture.evaluate(element => {
    const [red, green, blue] = element.getContext("2d").getImageData(40, 100, 1, 1).data;
    return red > 150 && green < 70 && blue < 70;
  }), { timeout: 15_000 }).toBe(true);
  const htmlStart = performance.now();
  await openHtml();
  await expectHtmlFrame();
  const htmlFrameMs = performance.now() - htmlStart;
  await attachedPage.getByRole("button", { name: "选择页面元素" }).click();
  await picture.click({ position: { x: 60, y: 30 } });
  await expect(attachedPage.locator("#element-selection-label")).toContainText("Pending");
  const interactiveHtmlMs = performance.now() - htmlStart;
  if (otherComposer) {
    await expect(inputProxy).toBeFocused();
    await expect(composer).toHaveValue("来源 Thread 的草稿");
    assertCondition(await page.evaluate(() => navigator.clipboard.readText()) === "原剪贴板", "拾取不应写剪贴板");
    await attachedPage.locator("#element-selection-label").click();
    await attachedPage.getByRole("button", { name: "复制元素内容" }).click();
    const copied = await page.evaluate(() => navigator.clipboard.readText());
    assertCondition(copied === '<h1 id="ready">Pending</h1>', `显式复制不是所选元素：${copied}`);
    const otherTab = conversationTab(fixture.otherThread.threadId);
    await otherTab.click();
    await expect(otherTab).toHaveClass(/\bactive\b/);
    await expect(otherComposer).toHaveValue("第二个 Thread 的草稿");
    await otherComposer.click();
    await expect(otherComposer).toBeFocused();
    assertCondition(await page.evaluate(() => navigator.clipboard.readText()) === copied, "切换 Thread 后剪贴板发生了变化");
    await otherComposer.evaluate(node => {
      window.browserClipboardProof = [];
      node.setSelectionRange(node.value.length, node.value.length);
      node.addEventListener("keydown", event => {
        if (event.key.toLowerCase() === "v") queueMicrotask(() => window.browserClipboardProof.push({
          event: "keydown", blocked: event.defaultPrevented, focused: node.getRootNode().activeElement === node,
        }));
      });
      node.addEventListener("paste", event => queueMicrotask(() => window.browserClipboardProof.push({
        event: "paste", blocked: event.defaultPrevented, trusted: event.isTrusted,
      })), { once: true });
    });
    await page.keyboard.press("ControlOrMeta+v");
    await expect.poll(async () => {
      result.clipboardProof = await page.evaluate(() => window.browserClipboardProof);
      return result.clipboardProof.find(event => event.event === "paste");
    }).toMatchObject({ trusted: true, blocked: false });
    await expect(otherComposer).toHaveValue(`第二个 Thread 的草稿${copied}`);
    await conversationTab(fixture.threadId).click();
    await expect(composer).toHaveValue("来源 Thread 的草稿");
    await ensureAttached();
    await expect(overlay).toBeHidden();
    result.elementIsolation = { distinctThreads: true, focusStayedInBrowser: true, explicitClipboardPaste: true };
  }
  const wheelCount = wheelMessages.length;
  await picture.hover({ position: { x: 140, y: 250 } });
  assertCondition(await picture.evaluate(element => element.matches(":hover")), "滚轮测试目标未落在远端画布上");
  await page.mouse.wheel(0, 450);
  await expect.poll(() => wheelMessages.at(wheelCount)?.deltaY).toBe(450);
  await expect.poll(() => picture.evaluate(element => {
    const [red, green, blue] = element.getContext("2d").getImageData(40, 100, 1, 1).data;
    return green > 100 && red < 60 && blue < 70;
  })).toBe(true);
  result.html = { file: await address.inputValue(), scopedCssAndScript: true, elementSelected: true,
    scrolled: true, frameMs: htmlFrameMs, openMs: interactiveHtmlMs };
  await attachedPage.locator("#reload-button").click();
  await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("HTML scoped resources");
  assertCondition(delayedInitialSnapshot, "测试未命中浏览器初始化快照请求，过渡态断言无效");
  assertCondition(delayedClientModule, "测试未延迟浏览器客户端模块，早期提交断言无效");
  assertCondition(clientModuleCacheControl === "no-store", `浏览器客户端缓存策略异常: ${clientModuleCacheControl}`);

  if (fixture.sshTarget) {
    // 同一真实 Workbench／Gateway / SSH 链路；动画内容促使合法的小上限自动结片。
    const animation = "data:text/html;charset=utf-8," + encodeURIComponent(`
      <title>Browser recording limit</title><canvas width="720" height="480"></canvas>
      <p style="font:24px sans-serif">Target workspace recording</p>
      <script>
        const context = document.querySelector('canvas').getContext('2d');
        setInterval(() => {
          for (let n=0;n<2500;n++) {
            context.fillStyle='hsl('+Math.floor(Math.random()*360)+' 70% 50%)';
            context.fillRect(Math.random()*720,Math.random()*480,25,25);
          }
        },70);
      </script>`);
    await address.fill(animation);
    await address.press("Enter");
    await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("Browser recording limit");
    await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
    await attachedPage.locator('[data-recording-action="start"]').click();
    await expect(attachedPage.locator("#browser-tools")).not.toHaveAttribute("open", "");
    await expect(recorder).toHaveAttribute("data-phase", "saved", { timeout: 35_000 });
    await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
    const limitedPath = join(dirname(screenshotPath), "browser-recording-limit.webm");
    result.limitedRecording = await decodeWebm(await saveRecording(limitedPath));
    result.limitedRecordingBytes = result.limitedRecording.bytes;
    assertCondition(result.limitedRecording.duration > 0 && result.limitedRecording.width === 1120, "上限自动结片的 WebM 未能解码");
    await expect.poll(() => recordingStates.at(-1)?.capture?.reason).toBe("limit");
    assertCondition(result.limitedRecordingBytes > 0 && result.limitedRecordingBytes <= fixture.recordingLimit, "录制没有在目标字节上限内发布");

    await openHtml();
    const resourceEndpoint = new URL(`/api/v1/resources/${browserId}`, target);
    const ownerHeaders = {
      "x-backyard-workspace-id": fixture.workspaceId,
      "x-backyard-target-gateway-id": fixture.gatewayId,
      ...(creationHeaders["x-local-token"] && { "x-local-token": creationHeaders["x-local-token"] }),
    };
    await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
    await attachedPage.locator('[data-recording-action="start"]').click();
    await expect(recorder).toHaveAttribute("data-phase", "recording");
    const current = await context.request.get(resourceEndpoint.href, { headers: ownerHeaders, failOnStatusCode: true });
    const revision = (await current.json()).data.owner_revision;
    await context.request.post(`${resourceEndpoint.href}/promote`, {
      headers: ownerHeaders, data: { expected_revision: revision }, failOnStatusCode: true,
    });
    // 提升会撤销旧传输，只有用户显式重连后才能看到新版本的页面状态。
    await expect(attachControl).toHaveAttribute("data-mode", "detached");
    await expect(overlay).toContainText("browser owner changed");
    await attachedPage.locator("#browser-tools > summary").click();
    await attachControl.click();
    await expect(attachControl).toHaveAttribute("data-mode", "attached", { timeout: 20_000 });
    await expect(address).toHaveAttribute("placeholder", "请重新打开工作区 HTML 文件", { timeout: 20_000 });
    await expect(address).toHaveValue("");
    await expect(overlay).toBeVisible();
    await expect(overlay).toContainText("请重新打开 HTML");
    await expect.poll(() => picture.evaluate(element => {
      const [red, green, blue] = element.getContext("2d").getImageData(40, 100, 1, 1).data;
      return red > 150 && green < 70 && blue < 70;
    })).toBe(false);
    result.html.ownerRevisionRevoked = true;
    await expect.poll(() => recordingStates.at(-1)?.capture?.reason).toBe("authorization_changed");
    result.revokedRecording = recordingStates.at(-1).capture;

    await openHtml();
    await chooseSessionResource("运行与连接");
    await expect(iframe).toHaveCount(0);
    const currentBrowser = async () => (await (await context.request.get(resourceEndpoint.href,
      { headers: ownerHeaders, failOnStatusCode: true })).json()).data;
    await expect.poll(async () => (await currentBrowser()).metadata.resource_state).toBe("background");
    const moveBrowserOwner = async action => {
      const browser = await currentBrowser();
      const operation = await context.request.post(`${resourceEndpoint.href}/browser-operation`, {
        headers: ownerHeaders, data: { action, expected_revision: browser.owner_revision }, failOnStatusCode: true,
      });
      return (await operation.json()).data.browser.metadata.resource_state;
    };
    assertCondition(await moveBrowserOwner("freeze") === "frozen", "HTML 预览没有进入冻结态");
    assertCondition(await moveBrowserOwner("discard") === "discarded", "HTML 预览没有完成冷回收");
    const coldStarted = performance.now();
    const sleeping = thread.locator(".resource-tree-group-sleeping > button");
    if (await sleeping.getAttribute("aria-expanded") === "false") await sleeping.click();
    await ensureAttached();
    await expect(overlay).toContainText("请重新打开 HTML");
    const wakeMs = performance.now() - coldStarted;
    await openHtml();
    await expectHtmlFrame();
    const reopenedFrameMs = performance.now() - coldStarted;
    await attachedPage.getByRole("button", { name: "选择页面元素" }).click();
    await picture.click({ position: { x: 60, y: 30 } });
    await expect(attachedPage.locator("#element-selection-label")).toContainText("Pending");
    result.html.cold = { wakeMs, reopenedFrameMs, reopenedAndInteractiveMs: performance.now() - coldStarted };
    const previewBounds = await picture.boundingBox();
    await picture.click({ position: { x: Math.round(previewBounds.width * 48 / 1120),
      y: Math.round(previewBounds.height * 160 / 900) } });
    await expect(overlay).toContainText("ERR_");
    await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label"))
      .not.toHaveText("未明确打开的预览文件");
    result.html.otherDocumentNavigationDenied = true;
    await openHtml();
    await picture.click({ position: { x: Math.round(previewBounds.width * 48 / 1120),
      y: Math.round(previewBounds.height * 220 / 900) } });
    await expect(overlay).toBeVisible();
    await expect(overlay).toContainText("工作区 HTML 不允许通过重定向打开");
    await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label"))
      .not.toHaveText("未明确打开的预览文件");
    result.html.redirectDenied = true;
    await openHtml();
    const downloadText = "backyard-browser-session-download";
    await address.fill("data:text/html," + encodeURIComponent(
      `<title>Session download</title><a download="session-download.txt" href="data:text/plain,${downloadText}"
        style="position:fixed;inset:0">Download session file</a>`));
    await address.press("Enter");
    await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("Session download");
    await expect(overlay).toBeHidden();
    await picture.click({ position: { x: 100, y: 100 } });
    await expect(attachedPage.locator("#download-shelf")).not.toHaveAttribute("hidden", "");

    const available = await (await context.request.get(new URL("/api/gateway/workspaces", target).href, {
      headers: ownerHeaders, failOnStatusCode: true,
    })).json();
    const remoteFor = data => data.items.find(item => item.gateway_id === fixture.gatewayId
      && item.workspace_id === fixture.workspaceId).remote_gateways;
    const originalLinks = remoteFor(available.data);
    assertCondition(originalLinks.length === 1, "会话下载验收需要一条已有连接");
    const [original] = originalLinks;
    const linkResponse = await context.request.post(new URL("/api/gateway/remote-gateways", target).href, {
      headers: ownerHeaders, failOnStatusCode: true, data: { name: "第二条会话下载连接",
        connection_id: original.gateway_connection_id, remote_gateway_port: original.remote_gateway_port },
    });
    const alternate = remoteFor((await linkResponse.json()).data).find(link => link.gateway_connection_id !== original.gateway_connection_id);
    assertCondition(alternate?.gateway_connection_id, "未取得第二条 Gateway 连接");
    const alternateUrl = new URL(result.attach_url, target);
    alternateUrl.searchParams.set("gateway_connection_id", alternate.gateway_connection_id);
    const alternatePage = await context.newPage();
    const socketOpened = alternatePage.waitForEvent("websocket", {
      predicate: socket => new URL(socket.url()).pathname.endsWith("/services/socket/browser"),
    });
    const grantResponse = alternatePage.waitForResponse(response => new URL(response.url()).pathname.endsWith("/transport-grant"));
    await alternatePage.goto(alternateUrl.href, { waitUntil: "domcontentloaded" });
    const browserSocket = new URL((await socketOpened).url());
    assertCondition(browserSocket.searchParams.get("gateway_connection_id") === alternate.gateway_connection_id, "画面没有使用第二条连接");
    await expect(alternatePage.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
    const grant = (await (await grantResponse).json()).data;
    await alternatePage.getByLabel("浏览器操作", { exact: true }).click();
    await alternatePage.locator("#download-shelf > summary").click();
    await expect(alternatePage.locator("#download-list")).toContainText("session-download.txt");
    const downloadReply = alternatePage.waitForResponse(response => /\/services\/http\/.*\/downloads\//.test(new URL(response.url()).pathname));
    const savedSessionFile = alternatePage.waitForEvent("download");
    const startedDownload = performance.now();
    await alternatePage.getByRole("button", { name: "保存到设备", exact: true }).click();
    const read = await downloadReply;
    assertCondition(read.ok(), `第二条连接下载失败: ${read.status()}`);
    assertCondition(await read.request().headerValue("x-backyard-gateway-connection-id") === alternate.gateway_connection_id,
      "HTTP 下载没有使用第二条连接");
    const selectedDownload = new URL(read.url());
    assertCondition(selectedDownload.pathname.includes(`/instances/${grant.download_service.instance_id}/services/http/`)
      && grant.download_service.instance_id === grant.service.instance_id, "HTTP 下载与画面不属于同一实例");
    const saved = await savedSessionFile;
    const savedPath = join(dirname(screenshotPath), "browser-session-download.txt");
    await saved.saveAs(savedPath);
    assertCondition(saved.suggestedFilename() === "session-download.txt" && await readFile(savedPath, "utf8") === downloadText,
      "下载保存的正文或名称错误");
    const socketTokenOnly = new URL(selectedDownload);
    socketTokenOnly.searchParams.set("token", browserSocket.searchParams.get("token"));
    const socketOnly = await context.request.get(socketTokenOnly.href);
    const attachOnly = await context.request.get(selectedDownload.href, { headers: { "X-Local-Token": grant.grant_token } });
    assertCondition(socketOnly.status() === 401 && [401, 403].includes(attachOnly.status()),
      "socket 参数或一次性附加授权取得了 HTTP 下载");
    result.sessionDownload = { path: selectedDownload.pathname + selectedDownload.search,
      connectionId: alternate.gateway_connection_id, originalConnectionId: original.gateway_connection_id,
      requestId: read.headers()["x-request-id"], elapsedMs: performance.now() - startedDownload,
      bytes: Buffer.byteLength(downloadText), granted: true };
    await alternatePage.close();

    const legacyPage = await context.newPage();
    let legacySockets = 0;
    legacyPage.on("websocket", socket => {
      if (new URL(socket.url()).pathname.endsWith("/services/socket/browser")) legacySockets += 1;
    });
    await legacyPage.route("**/transport-grant", async route => {
      const response = await route.fetch();
      const current = await response.json();
      delete current.data.download_service;
      await route.fulfill({ response, json: current });
    });
    await legacyPage.goto(alternateUrl.href, { waitUntil: "domcontentloaded" });
    await expect(legacyPage.locator("#status-line")).toContainText("Browser 附加回执不兼容");
    assertCondition(legacySockets === 0, "缺少原实例下载引用时不应打开 Browser socket");
    result.sessionDownload.legacyReceiptRejected = true;
    await legacyPage.close();
  } else {
  const canvas = attachedPage.locator("#screen-canvas");
  const tabUrl = (title, background) => "data:text/html;charset=utf-8," + encodeURIComponent(
    `<title>${title}</title><style>html,body{margin:0;width:100%;height:100%;background:${background}}</style>
    <body onclick="document.querySelector('i').style.background='#fa0'"><i aria-label="输入探针" style="position:absolute;left:64px;top:64px;width:48px;height:48px"></i>`);
  const firstTabUrl = tabUrl("TAB_ONE_GREEN", "rgb(0,200,0)");
  await address.fill(firstTabUrl);
  await address.press("Enter");
  await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("TAB_ONE_GREEN", { timeout: 20_000 });
  await expect.poll(() => canvas.evaluate(element => {
    const pixel = element.getContext("2d").getImageData(20, 20, 1, 1).data;
    return pixel[1] > 150 && pixel[0] < 80;
  }), { timeout: 20_000 }).toBe(true);

  await attachedPage.locator("#browser-pages > summary").click();
  await attachedPage.locator("#new-tab-button").click();
  await expect(attachedPage.locator(".browser-tab")).toHaveCount(2);
  await expect.poll(() => canvas.evaluate(element => {
    const pixel = element.getContext("2d").getImageData(20, 20, 1, 1).data;
    return !(pixel[1] > 150 && pixel[0] < 80);
  }), { timeout: 20_000 }).toBe(true);
  const blankPixel = await canvas.evaluate((element) => (
    [...element.getContext("2d").getImageData(20, 20, 1, 1).data]
  ));
  assertCondition(await address.inputValue() === "about:blank", "新标签页地址不是 about:blank");

  const failedUrl = "http://127.0.0.1:1/";
  await address.fill(failedUrl);
  await address.press("Enter");
  await expect.poll(async () => {
    const status = await statusLine.textContent();
    return status.includes("ERR_") && status.includes("127.0.0.1:1");
  }, { timeout: 20_000 }).toBe(true);
  const navigationFailedStatus = (await statusLine.textContent())?.trim() || "";
  const navigationFailedOverlay = (await overlay.textContent())?.trim() || "";
  assertCondition(await address.inputValue() === failedUrl, "导航失败后地址栏没有保留用户请求 URL");
  assertCondition(navigationFailedOverlay.includes("ERR_"), `画面没有展示导航失败原因: ${navigationFailedOverlay}`);
  assertCondition(!navigationFailedStatus.includes("null/"), `导航失败状态仍显示 null/: ${navigationFailedStatus}`);
  assertCondition(!navigationFailedStatus.includes("\u001b"), `导航失败状态包含 ANSI 控制码: ${navigationFailedStatus}`);
  assertCondition(!navigationFailedOverlay.includes("\u001b"), `导航失败画面包含 ANSI 控制码: ${navigationFailedOverlay}`);

  const recoveredUrl = tabUrl("RECOVERED_BLUE", "rgb(0,80,220)");
  await address.fill(recoveredUrl);
  await address.press("Enter");
  await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("RECOVERED_BLUE", { timeout: 20_000 });
  await expect.poll(() => canvas.evaluate(element => {
    const pixel = element.getContext("2d").getImageData(20, 20, 1, 1).data;
    return pixel[2] > 150 && pixel[0] < 80;
  }), { timeout: 20_000 }).toBe(true);
  result.tab_and_navigation_failure = {
    blankPixel,
    failedStatus: navigationFailedStatus,
    failedOverlay: navigationFailedOverlay,
    recoveredTitle: "RECOVERED_BLUE",
    recoveredStatus: (await statusLine.textContent())?.trim() || "",
  };
  assertCondition(
    !result.tab_and_navigation_failure.recoveredStatus.includes("ERR_"),
    `恢复成功后仍残留导航错误: ${result.tab_and_navigation_failure.recoveredStatus}`,
  );

  const scheme = () => attachedPage.locator("html").evaluate(node => node.style.colorScheme);
  // 原生标签来回切换会重新挂载 iframe；等到真实宿主色系送达，不以浏览器的默认配色作为通过。
  await expect.poll(async () => {
    const host = await iframe.evaluate(node => getComputedStyle(node).colorScheme);
    const child = await scheme();
    result.themeBridge = { host, child };
    return child === host ? child : "";
  }).toMatch(/^(light|dark)$/);
  const initialScheme = result.themeBridge.child;
  const toggleTheme = () => page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.toggleLightDarkThemes"));
  await toggleTheme();
  await expect.poll(scheme).toBe(initialScheme === "light" ? "dark" : "light");
  await expect(attachedPage.getByRole("button", { name: "选择页面元素" })).toBeVisible();
  await toggleTheme();
  await expect.poll(scheme).toBe(initialScheme);
  const sash = thread.getByRole("separator").filter({ visible: true });
  const divider = await sash.boundingBox();
  const firstWidth = (await toolbar.boundingBox()).width;
  await page.mouse.move(divider.x + divider.width / 2, divider.y + divider.height / 2);
  await page.mouse.down();
  await page.mouse.move(divider.x - 460, divider.y + divider.height / 2, { steps: 12 });
  await page.mouse.up();
  const wider = await toolbar.boundingBox();
  assertCondition(wider.width > firstWidth, "向聊天侧拖动没有扩大浏览器");
  await attachedPage.getByRole("button", { name: "放大浏览器" }).click();
  await expect(attachedPage.getByRole("button", { name: "恢复浏览器大小" })).toBeVisible();
  await attachedPage.getByRole("button", { name: "恢复浏览器大小" }).click();
  await expect.poll(async () => (await toolbar.boundingBox()).width).toBe(wider.width);
  const widerSash = await sash.boundingBox();
  await page.mouse.move(widerSash.x + widerSash.width / 2, widerSash.y + widerSash.height / 2);
  await page.mouse.down();
  await page.mouse.move(widerSash.x + 720, widerSash.y + widerSash.height / 2, { steps: 12 });
  await page.mouse.up();
  await page.setViewportSize({ width: 1200, height: 590 });
  await expect(attachedPage.locator("#back-button")).toBeHidden();
  await expect(address).toBeVisible();
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  await expect(attachedPage.locator("#back-button")).toBeVisible();
  const narrow = await toolbar.boundingBox();
  assertCondition(narrow.height === toolbarHeight, "窄组或低高度时浏览器工具栏变成多行");
  result.layout.narrow = { toolbarWidth: narrow.width, height: narrow.height, windowHeight: 590, recordingToolbarHeight: toolbarHeight };
  result.layout.themes = ["light", "dark"];
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  await page.setViewportSize({ width: 760, height: 590 });
  await expect(thread.locator(".native-thread-conversation")).toBeHidden();
  await expect(sash).toBeHidden();
  await expect(resourceSwitch).toBeVisible();
  await attachedPage.getByRole("button", { name: "选择页面元素" }).click();
  const singlePicture = await canvas.boundingBox();
  await canvas.click({ position: { x: Math.round(singlePicture.width * 86 / 1120),
    y: Math.round(singlePicture.height * 86 / 900) } });
  await expect(attachedPage.locator("#element-selection-label")).toContainText("输入探针");
  result.layout.singleRegion = { toolbar: (await toolbar.boundingBox()).width, windowWidth: 760 };
  await resourceSwitch.press("Enter");
  const filesChoice = attachedPage.getByRole("button", { name: "文件", exact: true });
  await expect(filesChoice).toBeVisible();
  await filesChoice.press("Escape");
  await expect(filesChoice).toBeHidden();
  await expect(resourceSwitch).toBeFocused();
  await resourceSwitch.press("Enter");
  await filesChoice.press("Enter");
  await expect(iframe).toHaveCount(0);
  const filesTab = thread.getByRole("tab", { name: "文件", exact: true });
  await expect(filesTab).toHaveAttribute("aria-selected", "true");
  await expect(filesTab).toBeFocused();
  await thread.getByRole("tab", { name: "运行与连接", exact: true }).click();
  await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("RECOVERED_BLUE");
  await chooseSessionResource("运行与连接");
  await expect(iframe).toHaveCount(0);
  await expect(thread.locator('[data-resource-kind="browser"] .resource-tree-main')).toBeVisible();
  await page.setViewportSize({ width: 1600, height: 1000 });
  await ensureAttached();
  await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("RECOVERED_BLUE");
  await expect.poll(() => canvas.evaluate(node => [node.width, node.height])).toEqual([1120, 900]);
  await sash.dblclick();
  await expect.poll(() => ownerView?.clients).toBe(1);
  const originalOwnerView = ownerView;
  const idleWindow = async phase => {
    trafficPhase = phase;
    const startedAt = Date.now();
    await expect.poll(() => Date.now() - startedAt, { timeout: 70_000, intervals: [60_000] })
      .toBeGreaterThanOrEqual(60_000);
    const requests = traffic.filter(sample => sample.phase === phase);
    assertCondition(!requests.length, `空闲期产生了业务 HTTP：${JSON.stringify(requests)}`);
    return { startedAt, durationMs: Date.now() - startedAt, requests };
  };
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  const agentLock = attachedPage.locator("#agent-lock-toggle");
  await agentLock.click();
  await expect(agentLock).toHaveAttribute("aria-pressed", "true");
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  result.singleIdle = await idleWindow("single-idle");

  const second = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
  runContext.addCleanup("第二独立 Workbench context", () => second.close());
  observeBusinessRequests(second, "B");
  await second.addInitScript(() => {
    const NativeSocket = window.WebSocket;
    window.WebSocket = class extends NativeSocket {
      constructor(...args) {
        super(...args);
        if (new URL(this.url).pathname.endsWith("/services/socket/browser")) window.browserUnderTestSocket = this;
      }
    };
  });
  const other = await second.newPage();
  trafficPhase = "second-initialization";
  await other.goto(target.href, { waitUntil: "domcontentloaded" });
  await expect(other.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
  await other.locator(`button[data-session-id="${fixture.sessionId}"]`).dblclick();
  const secondary = other.locator(`section.backyard-thread[data-thread-id="${fixture.threadId}"]`);
  await expect(secondary).toBeVisible();
  const secondaryToggle = secondary.getByRole("button", { name: "切换会话资源", exact: true });
  if (await secondaryToggle.getAttribute("aria-expanded") !== "true") await secondaryToggle.click();
  await secondary.getByRole("tab", { name: "运行与连接", exact: true }).click();
  const warmStarted = performance.now();
  await secondary.locator('[data-resource-kind="browser"] .resource-tree-main').click();
  const secondView = secondary.frameLocator(iframeSelector);
  const secondPicture = secondView.locator("#screen-canvas");
  const pixel = (x, y) => secondPicture.evaluate((element, [x, y]) =>
    [...element.getContext("2d").getImageData(x, y, 1, 1).data], [x, y]);
  const assertRemoteInput = async () => {
    await secondPicture.click({ position: { x: 40, y: 40 } });
    await expect.poll(async () => {
      const [red, green, blue] = await pixel(80, 80);
      return red > 220 && green > 125 && blue < 95;
    }).toBe(true);
  };
  await expect(secondView.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached", { timeout: 20_000 });
  await expect(secondView.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("RECOVERED_BLUE");
  await expect.poll(async () => {
    const [red, green, blue] = await pixel(80, 80);
    return red < 70 && green < 120 && blue > 175;
  }).toBe(true);
  result.warmAttachFrameMs = performance.now() - warmStarted;
  await assertRemoteInput();
  result.warmAttachInteractiveMs = performance.now() - warmStarted;
  await secondView.getByLabel("浏览器操作", { exact: true }).click();
  await secondView.getByText("设备与画面", { exact: true }).click();
  await expect(secondView.getByLabel("视口跟随窗口")).toBeDisabled();
  await expect(secondView.getByLabel("传输画质")).toBeDisabled();
  await expect(secondView.getByLabel("视口宽度")).toBeDisabled();
  await other.setViewportSize({ width: 1280, height: 860 });
  await expect(secondView.getByLabel("视口宽度")).toHaveValue("1120");
  await expect(secondView.getByLabel("视口高度")).toHaveValue("900");
  await other.setViewportSize({ width: 1600, height: 1000 });
  await secondView.getByLabel("浏览器操作", { exact: true }).click();
  await expect.poll(() => ownerView).toEqual({ ...originalOwnerView, clients: 2 });
  await expect(secondView.locator("#agent-lock-toggle")).toHaveAttribute("aria-label", "另一位用户已锁定 AI");
  result.agentLockPreservedThroughIdle = true;
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  await agentLock.click();
  await expect(secondView.locator("#agent-lock-toggle")).toHaveAttribute("aria-pressed", "false");
  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  result.idle = await idleWindow("idle");
  trafficPhase = "active";
  const sharedAddress = secondView.getByRole("textbox", { name: "浏览器地址" });
  await sharedAddress.fill(firstTabUrl);
  await sharedAddress.press("Enter");
  await expect(attachedPage.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("TAB_ONE_GREEN");
  await expect(overlay).toBeHidden({ timeout: 20_000 });
  await expect.poll(() => canvas.evaluate(element => {
    const [red, green, blue] = element.getContext("2d").getImageData(20, 20, 1, 1).data;
    return green > 150 && red < 80 && blue < 80;
  })).toBe(true);

  await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  await attachedPage.getByRole("button", { name: "在编辑器中打开" }).click();
  await expect(thread).toBeHidden();
  const editorView = page.frameLocator(`${iframeSelector}:visible`);
  await expect(editorView.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached", { timeout: 20_000 });
  await expect(editorView.getByLabel("切换会话资源", { exact: true })).toBeHidden();
  await expect(editorView.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("TAB_ONE_GREEN");
  await expect(secondView.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
  await editorView.getByLabel("浏览器操作", { exact: true }).click();
  await editorView.getByRole("button", { name: "截图与录制…" }).click();
  const availableCaptures = page.locator(".quick-input-widget .quick-input-list");
  await expect(availableCaptures.getByText(/\.jpg$/)).toHaveCount(1);
  await expect(availableCaptures.getByText(/\.webm$/)).toHaveCount(1);
  await page.keyboard.press("Escape");

  await secondView.getByLabel("浏览器操作", { exact: true }).click();
  await secondView.locator('[data-recording-action="start"]').click();
  const editorRecording = editorView.locator("#browser-recording");
  await expect(editorRecording).toHaveAttribute("data-phase", "recording", { timeout: 20_000 });
  trafficPhase = "recovery";
  const resumeAt = performance.now();
  await secondView.locator("body").evaluate(() => {
    window.disconnectedBrowserSocket = window.browserUnderTestSocket;
    window.disconnectedBrowserSocket.close();
  });
  await expect.poll(() => secondView.locator("body").evaluate(() =>
    window.browserUnderTestSocket !== window.disconnectedBrowserSocket), { timeout: 20_000 }).toBe(true);
  await expect(secondView.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached", { timeout: 20_000 });
  await expect(secondView.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("TAB_ONE_GREEN");
  await expect(secondView.locator("#browser-recording")).toHaveAttribute("data-phase", "recording");
  await expect.poll(async () => {
    const [red, green, blue] = await pixel(80, 80);
    return red < 80 && green > 150 && blue < 80;
  }).toBe(true);
  const recoveryFrameMs = performance.now() - resumeAt;
  await assertRemoteInput();
  const recoveryMs = performance.now() - resumeAt;
  await second.close();
  await expect(editorView.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
  await expect(editorRecording).toHaveAttribute("data-phase", "recording");
  await expect.poll(() => ownerView).toEqual(originalOwnerView);
  await editorView.getByRole("textbox", { name: "浏览器地址" }).fill(recoveredUrl);
  await editorView.getByRole("textbox", { name: "浏览器地址" }).press("Enter");
  await expect(editorView.locator("#browser-tab-list .browser-tab.is-active .browser-tab-label")).toHaveText("RECOVERED_BLUE");
  await expect(editorRecording).toHaveAttribute("data-phase", "recording");
  await editorView.locator("#browser-pages > summary").click();
  await editorView.locator("#new-tab-button").click();
  await expect.poll(() => recordingStates.at(-1)?.capture?.reason).toBe("page_changed");
  result.recordingAfterDisconnect = recordingStates.at(-1).capture;
  await editorView.locator("#browser-pages > summary").click();
  await editorView.getByRole("button", { name: "RECOVERED_BLUE", exact: true }).click();
  result.shared = { independentClients: 2, samePage: true, editorFromSession: true, singleClientClosed: true,
    recoveryFrameMs, recoveryMs, owner: { generation: ownerView.generation, clientCounts: [1, 2, 1] } };
  const editorTab = page.locator(`.tabs-container .tab[data-resource-name="${browserId}"]`);
  await activate(fixture.sessionId);
  await expect(thread.locator('[data-resource-kind="browser"] .resource-tree-main')).toBeVisible();
  await expect(iframe).toHaveCount(0);
  await ensureAttached();
  if (await attachedPage.locator("#browser-tools").getAttribute("open") === null) {
    await attachedPage.getByLabel("浏览器操作", { exact: true }).click();
  }
  await attachedPage.getByRole("button", { name: "在编辑器中打开" }).click();
  await expect(editorTab).toHaveCount(1);
  await expect(editorView.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
  result.shared.sameGroupReused = true;
  const beforeSplit = ownerView;
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.splitEditorRight"));
  const splitFrames = page.locator(`${iframeSelector}:visible`);
  await expect(splitFrames).toHaveCount(2);
  for (const splitFrame of await splitFrames.all()) {
    await expect(splitFrame.contentFrame().locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
  }
  await expect.poll(() => ownerView).toEqual({ ...beforeSplit, clients: 2 });
  result.splitIdle = await idleWindow("split-idle");
  trafficPhase = "active";
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeEditorsAndGroup"));
  await expect(splitFrames).toHaveCount(1);
  await expect.poll(() => ownerView).toEqual({ ...beforeSplit, clients: 1 });
  result.requests = traffic;

  const randomUuidUnavailablePage = await context.newPage();
  await randomUuidUnavailablePage.addInitScript(() => {
    window.sessionStorage.clear();
    Object.defineProperty(window.Crypto.prototype, "randomUUID", {
      configurable: true,
      value: undefined,
    });
  });
  await randomUuidUnavailablePage.goto(result.attach_url, {
    waitUntil: "domcontentloaded",
    timeout: 30_000,
  });
  await randomUuidUnavailablePage.waitForFunction(
    () => document.querySelector("#attach-toggle")?.dataset.mode === "attached",
    undefined,
    { timeout: 20_000 },
  );
  result.random_uuid_unavailable = {
    randomUuidType: await randomUuidUnavailablePage.evaluate(() => typeof crypto.randomUUID),
    ready: await randomUuidUnavailablePage.evaluate(
      () => window.BACKYARD_BROWSER_CLIENT_READY === true,
    ),
    attached: await randomUuidUnavailablePage.locator("#attach-toggle").getAttribute("data-mode") === "attached",
  };
  assertCondition(
    result.random_uuid_unavailable.randomUuidType === "undefined",
    "测试没有成功模拟 crypto.randomUUID 不可用的 HTTP 来源",
  );
  assertCondition(result.random_uuid_unavailable.ready, "randomUUID 不可用时浏览器客户端未完成初始化");
  assertCondition(
    result.random_uuid_unavailable.attached,
    `randomUUID 不可用时浏览器没有连接: ${result.random_uuid_unavailable.attached}`,
  );
  await randomUuidUnavailablePage.close();

  const recoveryPage = await context.newPage();
  await recoveryPage.addInitScript(() => {
    const originalSetTimeout = window.setTimeout.bind(window);
    window.setTimeout = (callback, delay = 0, ...args) => originalSetTimeout(
      callback,
      delay === 8000 ? 100 : delay,
      ...args,
    );
  });
  abortClientModuleOnce = true;
  await recoveryPage.goto(result.attach_url, { waitUntil: "domcontentloaded", timeout: 30_000 });
  const recoveryAttach = recoveryPage.locator("#attach-toggle");
  const recoveryStatus = recoveryPage.locator("#status-line");
  const recoveryOverlay = recoveryPage.locator("#screen-overlay");
  await recoveryPage.waitForFunction(
    () => document.querySelector("#screen-overlay")?.textContent?.includes("初始化失败"),
    undefined,
    { timeout: 5_000 },
  );
  const failedStatus = (await recoveryStatus.textContent())?.trim() || "";
  assertCondition(failedStatus.includes("点击画面区域重新加载"), `初始化失败提示不完整: ${failedStatus}`);
  await recoveryOverlay.click();
  await recoveryPage.waitForFunction(
    () => document.querySelector("#attach-toggle")?.dataset.mode === "attached",
    undefined,
    { timeout: 20_000 },
  );
  result.recovery = {
    failedStatus,
    reattached: await recoveryAttach.getAttribute("data-mode") === "attached",
  };
  assertCondition(result.recovery.reattached, "初始化失败后点击重载没有恢复连接");
  await recoveryPage.close();
  }
  }
  }
  result.recordingStates = recordingStates;
  await writeFile(resultPath, `${JSON.stringify(result, null, 2)}\n`, "utf8");
} catch (error) {
  releaseClientStylesheet();
  executionError = error;
  if (page) await page.screenshot({ path: screenshotPath, fullPage: true }).catch(() => undefined);
  result.console_errors = consoleErrors;
  result.page_errors = pageErrors;
  result.request_failures = requestFailures;
  result.requests = traffic;
  const pageStates = [];
  for (const candidate of context?.pages() ?? []) {
    const entry = { url: candidate.url() };
    try {
      entry.iframes = await candidate.locator("iframe").evaluateAll(frames => frames.map((frame) => ({
        title: frame.title,
        src: frame.getAttribute("src"),
        attachMode: frame.contentDocument?.querySelector("#attach-toggle")?.dataset.mode ?? null,
        status: frame.contentDocument?.querySelector("#status-line")?.textContent ?? null,
        overlay: frame.contentDocument?.querySelector("#screen-overlay")?.textContent ?? null,
        clientReady: frame.contentWindow?.BACKYARD_BROWSER_CLIENT_READY ?? null,
      })));
    } catch (stateError) {
      entry.error = String(stateError);
    }
    pageStates.push(entry);
  }
  result.page_states = pageStates;
  result.wheel_messages = wheelMessages;
  result.recordingStates = recordingStates;
  result.error = error instanceof Error ? error.stack || error.message : String(error);
  await writeFile(resultPath, `${JSON.stringify(result, null, 2)}\n`, "utf8");
  throw error;
} finally {
  releaseClientStylesheet();
  try {
    await runContext.close();
  } catch (cleanupError) {
    if (executionError) {
      throw new AggregateError([executionError, cleanupError], "手动浏览器连接执行与清理均失败");
    }
    throw cleanupError;
  }
}
