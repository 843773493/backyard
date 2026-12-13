// Integration：生产页面与真实 Gateway/Backend；仅模型 Provider 使用协议桩。
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { dirname, join } from "node:path";
import { mkdir, writeFile } from "node:fs/promises";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { expect } from "playwright/test";

import { configureChromiumTemporaryDirectory } from "./chromium-temporary-directory.mjs";

const fixture = JSON.parse(process.env.BOXTEAM_BROWSER_FIXTURE);
const output = process.env.BOXTEAM_BROWSER_RESULT_PATH;
assert.ok(output && process.env.BOXTEAM_BROWSER_BASE_URL && process.env.BOXTEAM_BROWSER_RUNTIME_PATH);
await mkdir(dirname(output), { recursive: true });
const releaseChromiumTemporaryDirectory = await configureChromiumTemporaryDirectory(process.env.BOXTEAM_BROWSER_RUNTIME_PATH);
const errors = [], exchanges = [], pending = [];
const workspaceWrites = [];
let browser, context, page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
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
        assert.ok(data.path.startsWith("boxteam://gateway/"));
        assert.ok(data.home_path.startsWith("boxteam://gateway/"));
        assert.ok(data.parent_path === null || data.parent_path.startsWith("boxteam://gateway/"));
        assert.ok(data.entries.every((entry) => entry.path.startsWith("boxteam://gateway/")));
        exchanges.push({ request: response.request().url(), body });
      })());
    }
  });
  await page.goto(new URL("/", process.env.BOXTEAM_BROWSER_BASE_URL).href, { waitUntil: "domcontentloaded" });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
  const tree = page.getByTestId("workspace-navigation-root-drop-target");
  const dialog = page.getByRole("dialog", { name: "选择工作区文件夹" });
  const address = dialog.getByRole("textbox", { name: "目录地址" });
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
  await expect(toolbar.getByRole("button", { name: "新建工作区文件夹", exact: true })).toHaveCount(0);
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
  await expect(dialog.getByRole("alert")).toContainText("所选资源不是目录");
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
      "--selector", ".part.sidebar .boxteam-react-surface >> .product-tooltip",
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
  await Promise.all(pending);
  assert.deepEqual(errors, []);
  await writeFile(output, JSON.stringify({ root_uri: rootUri, target_uri: targetUri, request,
    result: body, creation_request: creationRequest, created_workspace_id: createdBody.data.created_workspace_id,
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
