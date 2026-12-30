// Integration：生产页面与真实 Gateway/Backend；仅模型 Provider 使用协议桩。
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { dirname, join } from "node:path";
import { mkdir, writeFile } from "node:fs/promises";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { expect } from "playwright/test";

import { configureChromiumTemporaryDirectory } from "./chromium-temporary-directory.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const output = process.env.BACKYARD_BROWSER_RESULT_PATH;
assert.ok(output && process.env.BACKYARD_BROWSER_BASE_URL && process.env.BACKYARD_BROWSER_RUNTIME_PATH);
await mkdir(dirname(output), { recursive: true });
const releaseChromiumTemporaryDirectory = await configureChromiumTemporaryDirectory(process.env.BACKYARD_BROWSER_RUNTIME_PATH);
const errors = [], exchanges = [], pending = [];
const workspaceWrites = [];
let browser, context, page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    ignoreDefaultArgs: ["--hide-scrollbars"],
    args: [`--remote-debugging-port=${fixture.cdp_port}`] });
  context = await browser.newContext({ viewport: { width: 1920, height: 1100 } });
  await context.addCookies(fixture.cookies);
  page = await context.newPage();
  page.setDefaultTimeout(20_000);
  page.on("pageerror", (error) => errors.push(String(error)));
  page.on("request", request => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/gateway/managed-workspaces") {
      workspaceWrites.push(request.postDataJSON());
    }
  });
  page.on("response", (response) => {
    if (new URL(response.url()).pathname === "/api/gateway/local-directories") {
      pending.push((async () => {
        const body = await response.json();
        assert.equal(body.request_id, response.headers()["x-request-id"]);
        assert.ok(body.request_id);
        const { display_path, missing, ...resourceFields } = body.data ?? {};
        assert.ok(!JSON.stringify(resourceFields).includes(fixture.directory), "资源字段泄露真实路径");
        if (response.status() !== 200) {
          exchanges.push({ request: response.request().url(), status: response.status(), body });
          return;
        }
        const { data } = body;
        assert.ok(data.path.startsWith("backyard://gateway/"));
        assert.ok(data.home_path.startsWith("backyard://gateway/"));
        assert.ok(data.parent_path === null || data.parent_path.startsWith("backyard://gateway/"));
        assert.ok(data.entries.every((entry) => entry.path.startsWith("backyard://gateway/")));
        exchanges.push({ request: response.request().url(), body });
      })());
    }
  });
  await page.goto(new URL("/", process.env.BACKYARD_BROWSER_BASE_URL).href, { waitUntil: "domcontentloaded" });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
  const tree = page.getByTestId("workspace-navigation-root-drop-target");
  const dialog = page.getByRole("dialog", { name: "选择工作区文件夹" });
  const address = dialog.getByRole("textbox", { name: "目标主机目录路径" });
  const add = dialog.getByRole("button", { name: "添加工作区", exact: true });
  const close = dialog.getByRole("button", { name: "关闭", exact: true });
  const openFolderBrowser = async () => {
    await page.getByRole("button", { name: "当前电脑", exact: true }).click();
    await expect(add).toBeEnabled();
    await expect(address).toHaveValue("~");
  };
  const loaded = async (name) => {
    await expect(dialog.getByRole("heading", { name, exact: true })).toBeVisible();
    await expect(add).toBeEnabled();
  };
  const enter = async (path, name) => {
    await address.fill(path);
    await address.press("Enter");
    await loaded(name);
  };

  const sessionHeader = page.locator(".pane-header").filter({ has: page.getByText("会话", { exact: true }) });
  await sessionHeader.hover();
  const toolbar = page.getByRole("toolbar", { name: "会话操作", exact: true });
  await expect(toolbar.getByRole("button", { name: "新建会话", exact: true })).toHaveCount(0);
  await expect(toolbar.getByRole("button", { name: "新建工作区分组", exact: true })).toHaveCount(0);
  await toolbar.getByRole("button", { name: "添加工作区", exact: true }).click();
  await openFolderBrowser();
  const rootRead = page.waitForResponse(response => new URL(response.url()).searchParams.has("filesystem_root"));
  await dialog.getByRole("button", { name: "系统根目录", exact: true }).click();
  const systemRoot = (await (await rootRead).json()).data;
  assert.equal(systemRoot.parent_path, null);
  await loaded(systemRoot.name);
  await expect(dialog.getByRole("button", { name: "返回上级目录", exact: true })).toBeDisabled();

  const fixtureRead = page.waitForResponse(response => new URL(response.url()).searchParams.get("path") === fixture.directory + "/");
  await enter(fixture.directory + "/", fixture.directory_name);
  const rootUri = (await (await fixtureRead).json()).data.path;
  await expect(address).toHaveValue(fixture.directory);
  await enter(".", fixture.directory_name);
  await expect(address).toHaveValue(fixture.directory);
  await address.fill("普通文件.txt");
  await address.press("Enter");
  await dialog.locator(".workspace-add-path .panel-feedback-toggle").click();
  await expect(page.locator(".panel-feedback-message")).toContainText("所选资源不是目录");
  await page.keyboard.press("Escape");
  await expect(add).toBeDisabled();
  await enter(rootUri, fixture.directory_name);
  await close.click();

  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(tree).toBeVisible({ timeout: 30_000 });
  await page.setViewportSize({ width: 480, height: 740 });
  await expect(page.locator(".part.sidebar")).toBeHidden();
  await page.getByRole("tab", { name: /^资源管理器/ }).click();
  await expect(tree).toBeVisible({ timeout: 30_000 });
  const treeBox = await tree.boundingBox();
  assert.ok(treeBox && treeBox.height > 47);
  await tree.click({ button: "right", position: { x: 16, y: Math.floor(treeBox.height) - 12 } });
  await page.getByRole("menuitem", { name: "添加工作区", exact: true }).click();
  await openFolderBrowser();
  await enter(rootUri, fixture.directory_name);
  const folders = dialog.locator(".workspace-add-folders");
  await expect(folders.getByRole("button", { name: ".隐藏目录", exact: true })).toHaveCount(0);
  const hidden = dialog.getByRole("checkbox", { name: "显示隐藏目录" });
  await hidden.check();
  await expect(folders.getByRole("button", { name: ".隐藏目录", exact: true })).toBeVisible();
  await hidden.uncheck();

  await expect(add).toBeVisible();
  await expect(folders.getByRole("button", { name: fixture.target_name, exact: true })).toBeVisible();
  await dialog.screenshot({ path: dirname(output) + "/directory-picker.png", animations: "disabled" });
  const colors = () => dialog.evaluate(element => {
    const style = getComputedStyle(element);
    return [style.backgroundColor, style.color];
  });
  const originalColors = await colors();
  const toggleTheme = () => page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.toggleLightDarkThemes"));
  await toggleTheme();
  await expect.poll(colors).not.toEqual(originalColors);
  await expect(add).toBeVisible();
  await dialog.screenshot({ path: dirname(output) + "/directory-picker-alternate-theme.png", animations: "disabled" });
  await toggleTheme();
  await address.focus();
  await folders.getByRole("button", { name: fixture.target_name, exact: true }).click();
  await loaded(fixture.target_name);
  await dialog.getByRole("button", { name: "返回上级目录", exact: true }).click();
  await loaded(fixture.directory_name);
  const targetRead = page.waitForResponse(response => new URL(response.url()).pathname === "/api/gateway/local-directories");
  await folders.getByRole("button", { name: fixture.target_name, exact: true }).press("Enter");
  await loaded(fixture.target_name);
  const targetUri = (await (await targetRead).json()).data.path;
  await expect(address).toHaveValue(join(fixture.directory, fixture.target_name));
  const created = page.waitForResponse((response) => response.request().method() === "POST"
    && new URL(response.url()).pathname === "/api/gateway/managed-workspaces", { timeout: 120_000 });
  await dialog.getByRole("button", { name: "添加工作区", exact: true }).click();
  const response = await created;
  const body = await response.json();
  assert.equal(response.status(), 200, JSON.stringify(body));
  assert.equal(body.request_id, response.headers()["x-request-id"]);
  const request = response.request().postDataJSON();
  assert.equal(request.root_path, targetUri);
  assert.equal(request.create_directory, false);
  await dialog.waitFor({ state: "hidden", timeout: 120_000 });

  const filesSection = page.getByRole("button", { name: "文件部分", exact: true });
  const files = page.locator(".browse-workspace-files");
  const workspaceButton = files.locator(".files-workspace-select");
  const workspaceMenu = page.locator(".backyard-search-dropdown");
  const chooseWorkspace = name => workspaceMenu.getByRole("option", { name, exact: true });
  const searchWorkspaces = workspaceMenu.getByRole("combobox", { name: "搜索工作区", exact: true });
  const scrollList = workspaceMenu.locator(".search-dropdown-scroll");
  await expect(filesSection).toBeVisible();
  if (await filesSection.getAttribute("aria-expanded") !== "true") await filesSection.click();
  await workspaceButton.press("Enter");
  await expect(scrollList.getByRole("option")).toHaveCount(8);
  await expect(searchWorkspaces).toHaveCount(0);
  await expect(workspaceMenu.getByRole("listbox")).toBeFocused();
  await expect.poll(() => scrollList.evaluate(list => list.scrollHeight > list.clientHeight)).toBe(false);
  await page.keyboard.press("Escape");
  await expect(workspaceButton).toBeFocused();

  await page.setViewportSize({ width: 1920, height: 1100 });
  await sessionHeader.hover();
  const folderRow = tree.getByTestId(`workspace-folder-node-${fixture.folder_id}`);
  const createWorkspace = folderRow.getByRole("button", { name: "添加工作区", exact: true });
  await expect(createWorkspace).toHaveCSS("opacity", "0");
  await folderRow.hover();
  await expect(createWorkspace).toHaveCSS("opacity", "1");
  await expect(createWorkspace).toBeEnabled();
  const folderTooltip = page.getByRole("tooltip").filter({ hasText: /^添加工作区$/ });
  for (const theme of ["initial", "alternate"]) {
    await createWorkspace.hover();
    await expect(folderTooltip).toBeVisible();
    const { stdout, stderr } = await promisify(execFile)("bun", [
      "run", "check:theme-contrast", "--", page.url(), "--cdp", `http://127.0.0.1:${fixture.cdp_port}`,
      "--selector", ".part.sidebar .backyard-react-surface >> .product-tooltip",
    ], { timeout: 20_000 });
    await writeFile(join(dirname(output), `workspace-folder-contrast-${theme}.log`), stdout + stderr);
    await page.screenshot({ path: join(dirname(output), `workspace-folder-action-${theme}.png`) });
    await toggleTheme();
  }
  await createWorkspace.click();
  await openFolderBrowser();
  await enter(rootUri, fixture.directory_name);
  const missingPath = join(await address.inputValue(), "新建项目", "子 工程%");
  const missingRead = page.waitForResponse(response => new URL(response.url()).searchParams.get("path") === missingPath);
  await address.fill(missingPath);
  const missing = (await (await missingRead).json()).data.missing;
  await expect(dialog.getByRole("status").filter({ hasText: "尚未创建" })).toContainText(missingPath);
  await expect(dialog.getByRole("heading", { name: fixture.directory_name, exact: true })).toBeVisible();
  await add.click();
  await expect(dialog.getByRole("status").filter({ hasText: "并添加为工作区" })).toContainText(missingPath);
  await dialog.getByRole("button", { name: "返回修改", exact: true }).click();
  await expect(address).toHaveValue(missingPath);
  await expect(address).toBeFocused();
  assert.equal(workspaceWrites.length, 1);
  await add.click();
  const createdMissing = page.waitForResponse(response => response.request().method() === "POST"
    && new URL(response.url()).pathname === "/api/gateway/managed-workspaces", { timeout: 120_000 });
  await dialog.getByRole("button", { name: "创建并添加", exact: true }).click();
  const creation = await createdMissing;
  const createdBody = await creation.json();
  assert.equal(creation.status(), 200, JSON.stringify(createdBody));
  assert.equal(createdBody.request_id, creation.headers()["x-request-id"]);
  const creationRequest = creation.request().postDataJSON();
  assert.equal(creationRequest.root_path, missing.path);
  assert.equal(creationRequest.create_directory, true);
  assert.equal(creationRequest.navigation_parent_node_id, fixture.folder_id);
  assert.ok(createdBody.data.created_workspace_id);
  await dialog.waitFor({ state: "hidden", timeout: 120_000 });
  await expect(folderRow.locator("..").getByText("子 工程%", { exact: true })).toBeVisible({ timeout: 20_000 });

  const workspaceRoot = name => files.locator(".files-tree-row.root").filter({ hasText: name });
  const expectScrollable = async () => {
    await expect(scrollList.getByRole("option")).toHaveCount(9);
    await expect.poll(() => scrollList.evaluate(list => list.clientHeight / list.firstElementChild.getBoundingClientRect().height)).toBe(8);
    await expect.poll(() => scrollList.evaluate(list => list.scrollHeight > list.clientHeight)).toBe(true);
  };
  const screenshot = name => page.screenshot({ path: join(dirname(output), name + ".png"), animations: "disabled" });
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => {
    await globalThis.workbench.commands.executeCommand(id, ...args);
  }, { id, args });
  await page.setViewportSize({ width: 1500, height: 950 });
  await workspaceButton.click();
  await expect(searchWorkspaces).toBeFocused();
  await expect(workspaceMenu.locator(".search-dropdown-fixed")).toHaveCount(0);
  await expectScrollable();
  await screenshot("workspace-dropdown-files");
  await expect(page.locator(".quick-input-widget")).toBeHidden();
  await searchWorkspaces.fill("alpha");
  await expect(workspaceMenu.getByRole("option")).toHaveCount(1);
  await searchWorkspaces.press("Enter");
  await expect(workspaceButton).toHaveText(fixture.target_name);
  const targetRoot = workspaceRoot(fixture.target_name);
  await expect(targetRoot).toBeEnabled();
  if (await targetRoot.getAttribute("aria-expanded") !== "true") await targetRoot.click();
  await expect(files.getByText("test.md", { exact: true })).toBeVisible();
  await workspaceButton.press("Enter");
  await expect(chooseWorkspace(fixture.target_name)).toHaveAttribute("aria-selected", "true");
  await expect(workspaceButton).toHaveAttribute("aria-expanded", "true");
  await page.keyboard.press("Escape");
  await expect(workspaceMenu).toHaveCount(0);
  await expect(workspaceButton).toBeFocused();
  await workspaceButton.click();
  await chooseWorkspace("子 工程%").click();
  await expect(workspaceButton).toHaveText("子 工程%");
  await expect(workspaceRoot("子 工程%")).toBeEnabled();
  await expect(files.getByText("test.md", { exact: true })).toHaveCount(0);
  await page.setViewportSize({ width: 760, height: 600 });
  await workspaceButton.click();
  await expect(searchWorkspaces).toBeFocused();
  await expectScrollable();
  const narrowBounds = await workspaceMenu.boundingBox();
  assert.ok(narrowBounds && narrowBounds.x >= 0 && narrowBounds.y >= 0
    && narrowBounds.x + narrowBounds.width <= 760 && narrowBounds.y + narrowBounds.height <= 600);
  await searchWorkspaces.press("Escape");
  await page.setViewportSize({ width: 1500, height: 950 });

  await command("backyard.archivedSessions.focus");
  const archive = page.getByRole("button", { name: "归档会话工作区", exact: true });
  await archive.click();
  await expect(searchWorkspaces).toBeFocused();
  await expectScrollable();
  await screenshot("workspace-dropdown-archive");
  await searchWorkspaces.fill("草稿");
  await chooseWorkspace("草稿实验").click();
  await expect(archive).toHaveText("草稿实验");
  await expect(workspaceButton).toHaveText("子 工程%");

  await command("backyard.gateway.runtime");
  const panelWorkspace = page.locator('.part.panel [data-scope-command="backyard.panel.selectWorkspace"]');
  await panelWorkspace.click();
  await expect(searchWorkspaces).toBeFocused();
  await expectScrollable();
  await screenshot("workspace-dropdown-panel");
  await searchWorkspaces.fill("alpha");
  await chooseWorkspace(fixture.target_name).click();
  await expect(panelWorkspace).toHaveText(fixture.target_name);
  await expect(archive).toHaveText("草稿实验");
  await command("workbench.action.closePanel");

  await command("workbench.action.openSettings");
  const settings = page.locator(".settings-editor:visible");
  await settings.locator(".settings-toc-container").getByText("Agent 管理", { exact: true }).click();
  const scope = settings.getByRole("button", { name: "配置范围", exact: true });
  await expect(scope).toHaveText("home");
  for (const theme of ["initial", "alternate"]) {
    await scope.click();
    await expect(searchWorkspaces).toBeFocused();
    await expect(workspaceMenu.locator(".search-dropdown-fixed").getByRole("option"))
      .toHaveText(["Gateway 设置", "工作区共享默认设置"]);
    await expect(chooseWorkspace("home")).toHaveAttribute("aria-selected", "true");
    await expectScrollable();
    const scheme = await page.locator(".monaco-workbench").evaluate(element => element.classList.contains("vs") ? "light" : "dark");
    await screenshot("workspace-dropdown-settings-" + scheme);
    const { stdout, stderr } = await promisify(execFile)("bun", [
      "run", "check:theme-contrast", "--", page.url(), "--cdp", "http://127.0.0.1:" + fixture.cdp_port,
      "--selector", ".backyard-search-dropdown",
    ], { timeout: 20_000 });
    await writeFile(join(dirname(output), "workspace-menu-contrast-" + theme + ".log"), stdout + stderr);
    const fixedTop = await workspaceMenu.locator(".search-dropdown-fixed").boundingBox();
    const searchBounds = await searchWorkspaces.boundingBox();
    await scrollList.hover();
    await page.mouse.wheel(0, 120);
    await expect.poll(() => scrollList.evaluate(list => list.scrollTop)).toBeGreaterThan(0);
    assert.deepEqual(await workspaceMenu.locator(".search-dropdown-fixed").boundingBox(), fixedTop);
    assert.deepEqual(await searchWorkspaces.boundingBox(), searchBounds);
    await searchWorkspaces.fill("子 工程");
    await expect(searchWorkspaces).toBeFocused();
    await expect(workspaceMenu.locator(".search-dropdown-fixed").getByRole("option")).toHaveCount(2);
    await expect(scrollList.getByRole("option")).toHaveCount(1);
    await page.keyboard.press("Escape");
    await expect(workspaceMenu).toBeHidden();
    await expect(scope).toHaveAttribute("aria-expanded", "false");
    await expect(scope).toBeFocused();
    await toggleTheme();
  }
  await scope.click();
  await chooseWorkspace(fixture.target_name).click();
  await expect(scope).toHaveText(fixture.target_name);

  // 同一窗口保持四个不同选择。在分屏切焦后从原区域再次读取，核对真实目标。
  await page.setViewportSize({ width: 1920, height: 1100 });
  await page.locator('.monaco-modal-editor-block [aria-label="在主窗口中打开模式编辑器"]').click();
  await expect(page.locator(".monaco-modal-editor-block")).toBeHidden();
  const api = (path, target, data) => page.evaluate(async ({ path, target, data }) => {
    const credential = await (await fetch("/api/gateway/auth/local-credential")).json();
    const reply = await fetch(path, { method: data ? "POST" : "GET", body: JSON.stringify(data),
      headers: { "X-Local-Token": credential.data.token, "Content-Type": "application/json",
        ...target && { "X-Backyard-Target-Gateway-Id": target.gateway_id, "X-Backyard-Workspace-Id": target.workspace_id } } });
    const body = await reply.json();
    if (!reply.ok || body.request_id !== reply.headers.get("X-Request-ID")) throw new Error(JSON.stringify(body));
    return body.data;
  }, { path, target, data });
  const listing = await api("/api/gateway/workspaces");
  const owner = name => listing.items.find(item => item.name === name);
  const navigation = owner("home"), panel = owner("运行观察"), repository = owner(fixture.target_name), preferences = owner("草稿实验");
  const regions = [navigation, panel, repository, preferences].map(item => item.workspace_id);
  assert.equal(new Set(regions).size, 4);
  const workspaceKey = JSON.stringify([navigation.gateway_id, navigation.workspace_id]);
  const selected = tree.getByTestId("workspace-node-" + workspaceKey);
  await command("backyard.workspace.activate", { gatewayId: navigation.gateway_id, workspaceId: navigation.workspace_id });
  await expect(selected).toHaveAttribute("aria-current", "location");
  await workspaceButton.click();
  await chooseWorkspace(repository.name).click();
  await expect(files.getByText("selected-owner.txt", { exact: true })).toBeVisible();
  await command("backyard.gateway.runtime");
  await panelWorkspace.click();
  await chooseWorkspace(panel.name).click();
  await expect(panelWorkspace).toHaveText(panel.name);
  await scope.click();
  await chooseWorkspace(preferences.name).click();
  await expect(scope).toHaveText(preferences.name);
  const threads = [];
  for (const target of [navigation, repository]) {
    const session = await api("/api/v1/sessions", target, { title: "联合验证 " + target.name, agent_id: "default" });
    const main = await api("/api/v1/sessions/" + session.session_id + "/main-thread", target);
    const thread = { session: session.session_id, thread: main.thread_id };
    if (threads.length) await command("workbench.action.newGroupRight");
    const uri = "backyard-thread://" + target.gateway_id + "/" + target.workspace_id + "/" + thread.session + "/" + thread.thread;
    const read = page.waitForResponse(reply => reply.url().includes("/sessions/" + thread.session + "/") && reply.ok());
    await command("_workbench.open", uri, [undefined, { pinned: true }]);
    const reply = await read;
    assert.equal(reply.request().headers()["x-backyard-workspace-id"], target.workspace_id);
    const input = page.locator('section.backyard-thread[data-thread-id="' + thread.thread + '"]:visible').getByTestId("composer-input");
    await input.fill(target.name);
    threads.push({ input, target, requestId: reply.headers()["x-request-id"] });
  }
  for (const { input, target } of threads) {
    await input.focus();
    await expect(input).toHaveValue(target.name);
  }
  await page.keyboard.press("F1");
  const prompt = page.locator(".quick-input-widget:visible input").first();
  await expect(prompt).toBeFocused();
  await command("workbench.action.closePanel");
  await expect(prompt).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(panelWorkspace).toBeHidden();
  await expect(workspaceButton).toHaveText(repository.name);
  await expect(selected).toHaveAttribute("aria-current", "location");
  await command("workbench.view.scm");
  await expect(page.locator(".scm-view").getByRole("treeitem").filter({ hasText: "selected-owner.txt" })).toBeVisible();
  await command("workbench.view.explorer");
  await command("backyard.gateway.runtime");
  await expect(panelWorkspace).toHaveText(panel.name);
  await command("workbench.action.focusFirstEditorGroup");
  await command("workbench.action.previousEditorInGroup");
  await expect(scope).toHaveText(preferences.name);
  await screenshot("independent-regions");

  await Promise.all(pending);
  assert.deepEqual(errors, []);
  await writeFile(output, JSON.stringify({ root_uri: rootUri, target_uri: targetUri, request,
    result: body, creation_request: creationRequest, created_workspace_id: createdBody.data.created_workspace_id,
    regions, threadRequests: threads.map(item => item.requestId),
    workspace_write_count: workspaceWrites.length, exchanges, page_errors: errors }, null, 2) + "\n");
} catch (error) {
  if (page) {
    await page.screenshot({ path: dirname(output) + "/failure.png", fullPage: true });
    await writeFile(dirname(output) + "/failure.html", await page.content());
  }
  throw error;
} finally {
  try { if (context) await context.close(); }
  finally { try { if (browser) await browser.close(); } finally { await releaseChromiumTemporaryDirectory(); } }
}
