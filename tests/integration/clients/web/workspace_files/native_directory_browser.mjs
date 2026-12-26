// Integration：完整生产页面、Gateway 与文件 owner；文件引用场景由本地 Provider 桩回显 Markdown。
import assert from "node:assert/strict";
import { dirname, join } from "node:path";
import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { filePreviewEditor, pasteEditorText, readFilePreviewText } from "../../../../support/workbench/file-preview.mjs";

import { configureChromiumTemporaryDirectory } from "./chromium-temporary-directory.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const output = process.env.BACKYARD_BROWSER_RESULT_PATH;
assert.ok(output && process.env.BACKYARD_BROWSER_BASE_URL);
const artifacts = dirname(output);
await mkdir(artifacts, { recursive: true });
const runtime = process.env.BACKYARD_BROWSER_RUNTIME_PATH;
assert.ok(runtime);
const releaseChromiumTemporaryDirectory = await configureChromiumTemporaryDirectory(runtime);
const pageErrors = [], exchanges = [], failedRequests = [], pending = [];
const promptHomeErrors = [];
let context, page;
let observeFileResponse;
try {
  context = await chromium.launchPersistentContext(join(runtime, `profile-${fixture.session_id}`), {
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    viewport: { width: 1920, height: 1100 },
    downloadsPath: join(runtime, "downloads"),
  });
  await context.addCookies(fixture.cookies ?? []);
  page = await context.newPage();
  page.setDefaultTimeout(15_000);
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  page.on("console", message => {
    const text = message.text();
    if (message.type() === "error" && text.includes("No file system handle registered") && text.includes("file:///.")) {
      promptHomeErrors.push(text);
    }
  });
  const isFileRequest = request => /\/api\/v1\/(?:workspace\/files|sessions\/[^/]+\/file-tree)/.test(request.url());
  // 文件树切走后会取消在途读取；不能把只收到响应头的取消请求当成完整 JSON。
  page.on("requestfailed", request => {
    if (isFileRequest(request)) failedRequests.push({ url: request.url(), failure: request.failure() });
  });
  observeFileResponse = (request) => {
    if (request.method() !== "HEAD" && isFileRequest(request)) {
      const captured = (async () => {
        const response = await request.response();
        assert.ok(response);
        if (!response.headers()["content-type"]?.includes("application/json")) return;
        const body = await response.json();
        assert.equal(body.request_id, response.headers()["x-request-id"]);
        assert.ok(body.request_id);
        const requested = new URL(response.url()).searchParams.get("path");
        // 缺失链接允许原样指明用户请求的路径，不允许透露文件 owner 的其它原生目录。
        const serialized = JSON.stringify(body);
        const payload = fixture.missing && response.status() === 404 && requested === fixture.missing
          ? serialized.replaceAll(JSON.stringify(requested).slice(1, -1), "") : serialized;
        assert.ok(!payload.includes(JSON.stringify(fixture.directory).slice(1, -1)), "文件响应泄露原生绝对目录");
        exchanges.push({ url: response.url(), status: response.status(), body,
          reads: JSON.parse(response.headers()["x-test-backend-fs-reads"] ?? "null") });
      })().catch(cause => { throw new Error(`读取验收响应失败: ${request.method()} ${request.url()}`, { cause }); });
      // 正文读取可能早于断言失败。先注册处理，检查点仍会报告原错误。
      void captured.catch(() => {});
      pending.push(captured);
    }
  };
  page.on("requestfinished", observeFileResponse);
  const thread = page.locator(`section.backyard-thread[data-session-id="${fixture.session_id}"]`);
  const selectSession = async () => {
    // 等原生编辑区恢复完成，避免启动页切换活动编辑器时撤销文件验收的打开意图。
    await page.waitForFunction(() => performance.getEntriesByName("code/didRestoreEditors", "mark").length > 0);
    const sessionButton = page.locator(`button[data-session-id="${fixture.session_id}"]`);
    // 进入会话只需单击；双击另外触发固定，产生两次打开意图。
    if (fixture.relocations) await sessionButton.click();
    else await sessionButton.dblclick();
    await expect(thread).toBeVisible();
    const toggle = thread.getByRole("button", { name: "切换会话资源", exact: true });
    if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
    await thread.getByRole("tab", { name: "文件", exact: true }).click();
    await thread.locator(".files-tree-root button.root").first().waitFor();
  };
  const revealTreeRow = async (row) => {
    const scroller = thread.locator(".files-tree-virtualized");
    if (await row.count() === 0 && await scroller.count() > 0) {
      await scroller.evaluate((element) => element.scrollTo({ top: 0, behavior: "instant" }));
      await scroller.hover();
      await page.waitForTimeout(50);
      const deadline = Date.now() + 15_000;
      while (await row.count() === 0 && Date.now() < deadline) {
        // 大目录只挂载可视行；像用户一样逐屏滚动，保留点击和真实 HTTP 验证。
        await page.mouse.wheel(0, await scroller.evaluate((element) => Math.max(1, element.clientHeight * 0.75)));
        await page.waitForTimeout(50);
      }
    }
    await row.waitFor({ state: "visible" });
    return row;
  };
  await page.goto(new URL("/", process.env.BACKYARD_BROWSER_BASE_URL).href, { waitUntil: "domcontentloaded" });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
  if (fixture.workspace_favorite) {
    const section = page.getByRole("button", { name: "文件部分", exact: true });
    await section.waitFor({ state: "visible" });
    if (await section.getAttribute("aria-expanded") !== "true") await section.click();
    const leftFiles = page.locator(".browse-workspace-files");
    const folderName = decodeURIComponent(fixture.workspace_favorite.split("/").at(-1));
    const row = leftFiles.getByText(folderName, { exact: true });
    const bookmark = leftFiles.locator(".files-tree-favorite-main").and(
      leftFiles.locator("[data-file-uri=" + JSON.stringify(fixture.workspace_favorite) + "]"),
    );
    const menu = name => page.getByRole("menuitem", { name, exact: true });
    const favoriteResponse = method => page.waitForResponse(response => response.request().method() === method
      && new URL(response.url()).pathname === "/api/v1/workspace/files/shortcuts");
    if (fixture.reopened) {
      await expect(bookmark).toBeVisible();
      await bookmark.click({ button: "right" });
      const removed = favoriteResponse("DELETE");
      await menu("取消工作区收藏").click({ delay: 120 });
      assert.equal((await removed).status(), 200);
      await expect(bookmark).toHaveCount(0);
    } else {
      const root = leftFiles.locator("button.root").first();
      await expect(root).toBeEnabled({ timeout: 15_000 });
      if (await root.getAttribute("aria-expanded") !== "true") await root.click();
      await row.click({ button: "right" });
      await context.grantPermissions(["clipboard-read", "clipboard-write"]);
      for (const [label, expected] of [["复制绝对路径（目标主机）", join(fixture.directory, folderName)], ["复制相对路径（工作区根目录）", folderName]]) {
        await menu(label).click({ delay: 120 });
        await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(expected);
        await row.click({ button: "right" });
      }
      const address = page.waitForResponse(response => new URL(response.url()).pathname === "/api/gateway/resource-addresses/parse");
      await menu("复制资源链接").click({ delay: 120 });
      const { data } = await (await address).json();
      assert.equal(data.uri, fixture.workspace_favorite);
      await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(data.reference_uri);
      await row.click({ button: "right" });
      await expect(menu("收藏到当前会话")).toHaveCount(0);
      await expect(menu("刷新此文件夹")).toBeVisible();
      const added = favoriteResponse("POST");
      await menu("收藏到工作区").click({ delay: 120 });
      assert.equal((await added).status(), 200);
      await expect(bookmark).toBeVisible();
    }
  }
  const sessionFavoritesResponse = fixture.workspace_favorite
    ? page.waitForResponse(response => response.request().method() === "GET"
      && new URL(response.url()).pathname === `/api/v1/sessions/${fixture.session_id}/file-tree-settings`)
    : null;
  await selectSession();
  const flushView = () => page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  const verifyNativeContent = async (content) => {
    const editor = page.locator(".monaco-editor:visible");
    await expect(editor).toBeVisible();
    await expect.poll(async () => (await editor.locator(".view-line").allTextContents())
      .join("\n").replaceAll("\u00a0", " ").trimEnd()).toBe(content.trimEnd());
  };
  if (fixture.reactivation) {
    const folder = join(fixture.directory, "tree-resume");
    const tree = thread.getByRole("tree", { name: "工作区文件树" });
    const toggle = thread.getByRole("button", { name: "切换会话资源", exact: true });
    await tree.getByText("tree-resume", { exact: true }).click();
    await expect(tree.getByText("first.txt", { exact: true })).toBeVisible();
    const samples = [];
    let name = "first.txt";
    for (let index = 0; index < 20; index++) {
      await toggle.click();
      await expect(tree).toBeHidden();
      if (index % 2) {
        const next = "external-" + index + ".txt";
        await rename(join(folder, name), join(folder, next));
        name = next;
      }
      await Promise.all(pending);
      const offset = exchanges.length;
      const settings = page.waitForResponse(response => new URL(response.url()).pathname === `/api/v1/sessions/${fixture.session_id}/file-tree-settings`);
      const synced = page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname === "/api/v1/workspace/files" && url.searchParams.get("path") === fixture.reactivation + "/tree-resume";
      });
      const started = performance.now();
      await toggle.click();
      await tree.waitFor({ state: "visible" });
      const visible_ms = performance.now() - started;
      const response = await synced;
      const { data } = await response.json();
      const complete_ms = performance.now() - started;
      assert.deepEqual(data.items.map(item => item.name), [name]);
      await expect(tree.getByText(name, { exact: true })).toBeEnabled();
      await expect(tree).toHaveAttribute("aria-busy", "false");
      const usable_ms = performance.now() - started;
      // 收藏设置单独延迟读取，下一轮切换前也须结清，不能把取消算作去重。
      assert.equal((await (await settings).json()).code, 0);
      await Promise.all(pending);
      const lists = exchanges.slice(offset).filter(item => new URL(item.url).pathname === "/api/v1/workspace/files")
        .map(({ body, reads }) => ({ path: body.data.path, count: body.data.items.length, bytes: Buffer.byteLength(JSON.stringify(body)),
          request_id: body.request_id, scans: reads?.["os.scandir"] }));
      samples.push({ changed: Boolean(index % 2), visible_ms, complete_ms, usable_ms, lists });
    }
    await writeFile(output, JSON.stringify({ samples, page_errors: pageErrors, failed_requests: failedRequests }, null, 2));
  } else if (fixture.workspace_favorite) {
    const settings = await (await sessionFavoritesResponse).json();
    assert.equal(settings.code, 0);
    const sessionFavorite = thread.locator(".files-tree-shortcut").locator("[data-file-uri=" + JSON.stringify(fixture.workspace_favorite) + "]");
    if (fixture.reopened) {
      await expect(sessionFavorite).toBeVisible();
    } else {
      const directory = thread.locator(".files-tree-node").locator("[data-file-uri=" + JSON.stringify(fixture.workspace_favorite) + "]");
      await expect(sessionFavorite).toHaveCount(0);
      await directory.click({ button: "right" });
      await expect(page.getByRole("menuitem", { name: "取消工作区收藏", exact: true })).toHaveCount(0);
      const added = page.waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === `/api/v1/sessions/${fixture.session_id}/file-tree-shortcuts`);
      await page.getByRole("menuitem", { name: "收藏到当前会话", exact: true }).click({ delay: 120 });
      assert.equal((await added).status(), 200);
      await expect(sessionFavorite).toBeVisible();
    }
    await Promise.all(pending);
    assert.deepEqual(pageErrors, []);
    await writeFile(output, JSON.stringify({ page_errors: pageErrors }));
  } else if (fixture.relocations) {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const { root, parents, from, renamed, folder, moved } = fixture.relocations;
    const row = uri => thread.locator("[data-file-uri=" + JSON.stringify(uri) + "]");
    const menu = label => page.getByRole("menuitem", { name: label, exact: true });
    const dialog = page.getByRole("dialog");
    const rootButton = thread.locator(".files-tree-root button.root").first();
    // 新会话默认展开工作区；等启动恢复结束，不能用禁用按钮的初始状态决定点击。
    await expect(rootButton).toHaveAttribute("aria-expanded", "true");
    for (const parent of parents) await (await revealTreeRow(row(parent))).click();
    await (await revealTreeRow(row(from))).click({ button: "right" });
    await menu("重命名").click({ delay: 120 });
    await dialog.getByRole("textbox", { name: "新名称" }).fill("重命名.txt");
    await dialog.getByRole("button", { name: "重命名", exact: true }).click();
    await expect(row(from)).toHaveCount(0);
    await (await revealTreeRow(row(renamed))).click({ button: "right" });
    await page.getByRole("menuitem", { name: /^剪切（移动）/ }).click({ delay: 120 });
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(renamed.slice("backyard://".length));
    const destination = await revealTreeRow(row(folder));
    await destination.click();
    await destination.click({ button: "right" });
    await page.getByRole("menuitem", { name: /^粘贴/ }).click({ delay: 120 });
    await expect(row(renamed)).toHaveCount(0);
    await (await revealTreeRow(row(moved))).click({ button: "right" });
    await menu("删除").click({ delay: 120 });
    await dialog.getByRole("button", { name: "取消", exact: true }).click();
    await expect(row(moved)).toBeVisible();
    await row(moved).click({ button: "right" });
    await menu("删除").click({ delay: 120 });
    await expect(dialog).toContainText("此操作不可撤销");
    await dialog.getByRole("button", { name: "删除", exact: true }).click();
    await expect(row(moved)).toHaveCount(0);
    await Promise.all(pending);
    const operations = exchanges.filter(item => new URL(item.url).pathname.endsWith("/files/relocations"));
    assert.equal(operations.length, 3, "取消不提交操作");
    assert.deepEqual(operations.map(item => [item.status, item.body.data.kind]), [[202, "move"], [202, "move"], [202, "delete"]]);
    assert.ok(operations.every(item => new URL(item.url).searchParams.get("path").startsWith(root)));
    assert.deepEqual(pageErrors, []);
    await writeFile(output, JSON.stringify({ operations, page_errors: pageErrors }, null, 2) + "\n");
  } else if (fixture.references) {
    const { uri: dotFile, content: dotText, edited: dotEdited } = fixture.dot_file;
    const cache = dotFile.slice(0, dotFile.lastIndexOf("/"));
    const storage = cache.slice(0, cache.lastIndexOf("/"));
    const workspaceRoot = thread.locator(".files-tree-root button.root").first();
    await expect(workspaceRoot).toHaveAttribute("aria-expanded", "true");
    for (const uri of [storage, cache, dotFile]) {
      await (await revealTreeRow(thread.locator("[data-file-uri=" + JSON.stringify(uri) + "]"))).click();
    }
    const preview = await filePreviewEditor(page, thread, dotFile);
    await expect.poll(() => readFilePreviewText(preview)).toBe(dotText);
    await expect(thread.getByRole("button", { name: "编辑文件", exact: true })).toBeVisible();
    await thread.getByRole("button", { name: "在右侧原生编辑器打开", exact: true }).click();
    const native = page.locator('.monaco-editor[data-uri^="backyard-file:"]:visible');
    await expect.poll(() => readFilePreviewText(native)).toBe(dotText);
    await pasteEditorText(page, native, dotEdited);
    const saved = page.waitForResponse(response => response.request().method() === "PUT"
      && new URL(response.url()).pathname === "/api/v1/workspace/files/content");
    await page.keyboard.press("ControlOrMeta+s");
    const response = await saved;
    assert.equal(response.status(), 200, await response.text());
    assert.equal((await response.json()).data.content, dotEdited);
    await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeEditorsAndGroup"));
    await expect(native).toHaveCount(0);
    await thread.getByRole("button", { name: "关闭文件预览", exact: true }).click();
    const opened = [];
    const openedDirectories = [];
    const verifyRightPreview = async (reference, line = null) => {
      const preview = await filePreviewEditor(page, thread, reference.uri);
      await expect.poll(async () => (await readFilePreviewText(preview)).trimEnd()).toBe(reference.content.trimEnd());
      if (line !== null) await expect(preview.locator(".line-numbers.active-line-number")).toHaveText(line);
      await expect(thread).toBeVisible();
    };
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const copyUri = async (link, uri, suffix = "") => {
      const bodyReads = [];
      const record = request => {
        const url = new URL(request.url());
        if (request.method() === "GET" && (/\/files\/(?:content|raw)$/.test(url.pathname)
          || url.pathname.endsWith("/files/reference-target") && url.searchParams.get("preview_text") !== "false")) bodyReads.push(request.url());
      };
      page.on("request", record);
      try {
        await link.click({ button: "right" });
        const address = page.waitForResponse(response => new URL(response.url()).pathname === "/api/gateway/resource-addresses/parse");
        // 原生菜单在弹出 100ms 内忽略鼠标释放，沿既有真实菜单验收节奏点击。
        await page.getByRole("menuitem", { name: suffix ? "复制带行号的链接" : "复制资源链接", exact: true }).click({ delay: 120 });
        const response = await address;
        assert.ok(response.ok());
        const { data } = await response.json();
        assert.equal(data.uri, uri);
        assert.equal(data.gateway_id, fixture.gateway_id);
        await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(data.reference_uri + suffix);
        assert.deepEqual(bodyReads, [], "复制 URI 不应读取文件正文");
        await expect(thread).toBeVisible();
      } finally { page.off("request", record); }
    };
    const menu = name => page.getByRole("menuitem", { name, exact: true });
    const anchor = thread.getByRole("link", { name: "跳到标题", exact: true });
    const anchorsBefore = new URL(page.url()).hash;
    await anchor.click();
    await expect(thread.locator('[data-markdown-heading="定位示例"]')).toBeFocused();
    assert.equal(new URL(page.url()).hash, anchorsBefore);
    const menuFile = thread.locator("button.chat-file-reference").filter({ hasText: "简写菜单文件" });
    await copyUri(menuFile, fixture.menu_file.uri, "#L1");
    await menuFile.click({ button: "right" });
    await menu("在右侧文件树中定位").click({ delay: 120 });
    await expect(thread.locator(`[data-file-uri=${JSON.stringify(fixture.menu_file.uri)}].active`)).toBeVisible();
    await menuFile.click({ button: "right" });
    const menuDownload = page.waitForEvent("download");
    const menuBinding = page.waitForResponse(response => new URL(response.url()).pathname === "/api/gateway/files/download-binding");
    await menu("下载").click({ delay: 120 });
    assert.equal(new URL((await menuBinding).url()).searchParams.get("path"), fixture.menu_file.uri);
    const menuDownloadPath = join(artifacts, "menu-download.txt");
    await (await menuDownload).saveAs(menuDownloadPath);
    assert.equal(await readFile(menuDownloadPath, "utf8"), fixture.menu_file.content);
    for (const reference of fixture.references) {
      await selectSession();
      const link = thread.locator("button.chat-file-reference").filter({ hasText: reference.label });
      await link.waitFor();
      if (reference.label === "相对文件" || reference.label === "外部原生") await copyUri(link, reference.uri);
      const exchangeStart = exchanges.length;
      await link.click();
      await verifyRightPreview(reference, "2");
      await expect.poll(() => exchanges.slice(exchangeStart).some(item => item.status === 200
        && new URL(item.url).pathname.endsWith("/files/reference-target") && item.body.data?.path === reference.uri)).toBe(true);
      if (reference.breadcrumbs) {
        await link.click({ button: "right" });
        await page.getByRole("menuitem", { name: "在编辑器中打开", exact: true }).click({ delay: 120 });
        await verifyNativeContent(reference.content);
        await expect(page.locator('[id="status.editor.selection"]')).toContainText(/(?:Ln|行)\s*2\b/u);
        const labels = page.locator(".monaco-breadcrumbs:visible .monaco-breadcrumb-item .label-name");
        await expect(labels).toHaveText(reference.breadcrumbs);
        await labels.first().click();
        await expect(page.locator(".monaco-breadcrumbs-picker:visible .picker-item").getByText(reference.breadcrumbs[1], { exact: true })).toBeVisible();
        await page.keyboard.press("Escape");
      }
      opened.push(reference.uri);
    }
    await selectSession();
    for (const directory of fixture.directories) {
      const link = thread.locator("button.chat-file-reference.inline-code").filter({ hasText: directory.label }).first();
      const lookup = page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname.endsWith("/files/reference-target") && url.searchParams.get("path") === directory.target;
      });
      await link.click();
      const response = await lookup;
      assert.equal(response.status(), 200, await response.text());
      const { data } = await response.json();
      assert.equal(data.kind, "directory");
      assert.equal(data.preview ?? null, null);
      const selected = thread.locator(`[data-file-uri=${JSON.stringify(data.path)}].active`);
      await expect(selected).toBeVisible();
      await expect(selected).toHaveAttribute("aria-expanded", "true");
      const child = thread.locator(`[data-file-uri=${JSON.stringify(data.path + "/" + encodeURIComponent(directory.child))}]`);
      await expect(child).toBeVisible();
      if (directory === fixture.directories[0]) {
        await link.click({ button: "right" });
        await expect(menu("在右侧文件树中定位")).toBeVisible();
        await expect(menu("下载目录为 ZIP")).toBeVisible();
        await expect(menu("在编辑器中打开")).toHaveCount(0);
        const directoryDownload = page.waitForEvent("download");
        await menu("下载目录为 ZIP").click({ delay: 120 });
        await (await directoryDownload).saveAs(join(artifacts, "directory-download.zip"));
      }
      openedDirectories.push(data.path);
    }
    await thread.locator("button.chat-file-reference").filter({ hasText: "工作区根" }).click({ button: "right" });
    await expect(menu("在右侧文件树中定位")).toBeVisible();
    await expect(menu("下载目录为 ZIP")).toHaveCount(0);
    await page.keyboard.press("Escape");
    const download = page.waitForEvent("download");
    const binding = page.waitForResponse(response => new URL(response.url()).pathname === "/api/gateway/files/download-binding");
    await thread.locator("button.chat-file-reference").filter({ hasText: "交付报告" }).click();
    const downloadBinding = await binding;
    assert.equal(downloadBinding.status(), 200);
    assert.equal(new URL(downloadBinding.url()).searchParams.get("path"), fixture.binary.uri);
    const file = await download;
    assert.equal(file.suggestedFilename(), fixture.binary.name);
    const binaryDownloadPath = join(artifacts, "binary-download.pdf");
    await file.saveAs(binaryDownloadPath);
    assert.deepEqual([...await readFile(binaryDownloadPath)], fixture.binary.bytes);
    await thread.locator("button.chat-file-reference").filter({ hasText: "缺失绝对" }).click();
    await thread.locator(".chat-file-reference-fallback").filter({ hasText: "缺失绝对" }).waitFor();
    const inline = thread.locator("button.chat-file-reference.inline-code").filter({ hasText: fixture.references[0].uri });
    await inline.waitFor();
    await copyUri(inline, fixture.references[0].uri);
    await inline.click();
    await verifyRightPreview(fixture.references[0]);
    await flushView();
    // 先停止接收旧 document 的响应，再结清已捕获的正文并刷新。
    page.off("requestfinished", observeFileResponse);
    await Promise.all(pending);
    await page.reload({ waitUntil: "domcontentloaded" });
    page.on("requestfinished", observeFileResponse);
    await selectSession();
    const reopened = thread.locator("button.chat-file-reference").filter({ hasText: fixture.references[3].label });
    await reopened.waitFor();
    await reopened.click();
    await verifyRightPreview(fixture.references[3], "2");
    await Promise.all(pending);
    assert.ok(exchanges.some((item) => new URL(item.url).searchParams.get("path") === fixture.missing
      && item.status === 404));
    assert.ok(!exchanges.some((item) => item.status === 200
      && item.body.data?.path?.includes("不存在")));
    assert.ok(failedRequests.every(item => item.failure?.errorText === "net::ERR_ABORTED"), JSON.stringify(failedRequests));
    assert.deepEqual(pageErrors, []);
    assert.deepEqual(promptHomeErrors, []);
    const browserLink = thread.getByRole("link", { name: "本机网页", exact: true });
    await browserLink.click({ button: "right" });
    const browserCreated = page.waitForResponse(response => response.request().method() === "POST"
      && new URL(response.url()).pathname === "/api/v1/resources/browsers");
    await menu("在工作台浏览器中打开").click({ delay: 120 });
    const browserResponse = await browserCreated;
    assert.equal(browserResponse.status(), 200, await browserResponse.text());
    assert.equal(browserResponse.request().postDataJSON().url, fixture.browser_url);
    await expect(page.locator(".monaco-workbench .tab.active")).toContainText("浏览器");
    await writeFile(output, JSON.stringify({ references: opened, directories: openedDirectories, page_errors: pageErrors, exchanges, failed_requests: failedRequests }, null, 2) + "\n");
  } else {
  let shortcut;
  if (fixture.shortcut_uri) {
    shortcut = { path: fixture.shortcut_uri };
  } else {
    const roots = thread.locator(".files-tree-root button.root");
    const workspaceRoot = roots.first(), filesystemRoot = roots.last();
    if (await workspaceRoot.getAttribute("aria-expanded") === "true") await workspaceRoot.click();
    await Promise.all(pending);
    const filesystemUri = exchanges.find((item) => new URL(item.url).pathname.endsWith("/files/roots")).body.data.filesystem_uri;
    const directoryResponse = (uri) => page.waitForResponse((response) => {
      const url = new URL(response.url());
      return response.request().method() === "GET" && url.pathname === "/api/v1/workspace/files"
        && url.searchParams.get("path") === uri;
    });
    assert.equal(await filesystemRoot.getAttribute("aria-expanded"), "false");
    let response = directoryResponse(filesystemUri);
    await filesystemRoot.click();
    let listing = (await (await response).json()).data;
    for (const segment of fixture.directory.split("/").filter(Boolean)) {
      const child = listing.items.find((item) => item.name === segment);
      assert.ok(child, `真实目录结果缺少 ${segment}`);
      response = directoryResponse(child.path);
      await (await revealTreeRow(thread.locator("[data-file-uri=" + JSON.stringify(child.path) + "]"))).click();
      listing = (await (await response).json()).data;
    }
    const directoryUri = listing.path;
    const file = listing.items.find((item) => item.name === fixture.file_name);
    assert.ok(file);
    await (await revealTreeRow(thread.locator("[data-file-uri=" + JSON.stringify(file.path) + "]"))).click();

    const editor = await filePreviewEditor(page, thread, file.path);
    await expect.poll(() => readFilePreviewText(editor)).toBe(fixture.original);
    await editor.locator(".view-line").first().click();
    await expect(thread.getByRole("button", { name: "编辑文件", exact: true })).toBeVisible();
    const openNative = thread.getByRole("button", { name: "在右侧原生编辑器打开", exact: true });
    await thread.getByRole("button", { name: "编辑文件", exact: true }).click();
    await editor.getByRole("textbox").press("ControlOrMeta+A");
    await page.keyboard.insertText(fixture.quick_edit);
    const previewLines = editor.locator(".view-line");
    await expect.poll(() => previewLines.count()).toBeGreaterThan(1);
    await expect.poll(async () => (await previewLines.allTextContents()).join("")).toBe(fixture.quick_edit);
    await expect(openNative).toBeDisabled();
    const saveResponse = page.waitForResponse((response) => response.request().method() === "PUT"
      && new URL(response.url()).pathname === "/api/v1/workspace/files/content");
    await thread.getByRole("button", { name: "保存", exact: true }).click();
    const saved = await saveResponse;
    assert.equal(saved.status(), 200, await saved.text());
    assert.equal((await saved.json()).data.content, fixture.quick_edit, "软换行不能写入文件");
    const previewBody = thread.locator(".workspace-preview-content").filter({
      has: page.locator(".workspace-preview-text-editor-shell"),
    });
    await previewBody.getByRole("button", { name: "取消", exact: true }).click();
    await expect(previewBody.getByRole("button", { name: "编辑文件", exact: true })).toBeVisible();
    await openNative.click();
    const native = page.locator('.monaco-editor[data-uri^="backyard-file:"]:visible');
    await expect(native).toBeVisible();
    await expect.poll(() => readFilePreviewText(native)).toBe(fixture.quick_edit);
    await expect(thread).toBeVisible();
    const [conversationBounds, fileBounds] = await Promise.all([thread.boundingBox(), native.boundingBox()]);
    assert.ok(fileBounds.x >= conversationBounds.x + conversationBounds.width - 1, "原生编辑器必须显示在会话右侧的独立分屏");
    // 分屏后的只读预览仍展示完整的单行文件，外层不提供第二条正文滚动栏。
    await expect.poll(() => previewLines.count()).toBeGreaterThan(1);
    await expect.poll(async () => (await previewLines.allTextContents()).join("")).toBe(fixture.quick_edit);
    await expect(previewBody).toHaveCSS("overflow", "hidden");
    await expect(editor.locator(".line-numbers").first()).toHaveText("1");
    const gutterWidth = target => target.locator(".margin").evaluate(node => node.getBoundingClientRect().width);
    await expect.poll(() => gutterWidth(editor), { message: "右栏短文件的行号应贴近正文" }).toBeLessThan(28);
    assert.ok(await gutterWidth(native) > await gutterWidth(editor), "原生编辑器不应套用右栏的紧凑行号槽");

    // 通过真正的原生主题选择器热切换，同一个已打开的预览和编辑器不重建。
    await page.waitForFunction(() => performance.getEntriesByName("code/didHandleExtensionPoint/themes", "mark").length > 0);
    const palette = target => target.evaluate(node => {
      const { color, backgroundColor } = getComputedStyle(node);
      return [color, backgroundColor];
    });
    const backgrounds = new Set();
    for (const [name, scheme] of [["Light Modern", "vs"], ["Dark Modern", "vs-dark"], ["Dark High Contrast", "hc-black"]]) {
      const selected = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
      const picker = page.locator(".quick-input-widget input");
      await picker.fill(name);
      await page.locator(".quick-input-list .monaco-list-row").getByText(name, { exact: true }).click();
      await selected;
      await expect(page.locator("#workbench .monaco-workbench")).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
      const nativeColors = await palette(native);
      await expect.poll(() => palette(editor)).toEqual(nativeColors);
      backgrounds.add(nativeColors[1]);
      if (scheme === "vs-dark") await page.screenshot({ path: `${artifacts}/preview-and-native-editor.png` });
    }
    assert.equal(backgrounds.size, 3, "三种主题必须更新正文底色");
    await pasteEditorText(page, native, fixture.edited);
    const nativeWrite = page.waitForResponse(response => response.request().method() === "PUT"
      && new URL(response.url()).pathname === "/api/v1/workspace/files/content");
    await page.keyboard.press("ControlOrMeta+s");
    const nativeSaved = await nativeWrite;
    assert.equal(nativeSaved.status(), 200, await nativeSaved.text());
    const groupClosed = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeEditorsAndGroup"));
    await groupClosed;
    await expect(native).toHaveCount(0);
    // 轻量预览显示已读取的快照；关闭再打开走真实文件 owner，不把原生未保存文本冒充落盘正文。
    await thread.getByRole("button", { name: "关闭文件预览", exact: true }).click();
    await (await revealTreeRow(thread.locator("[data-file-uri=" + JSON.stringify(file.path) + "]"))).click();
    const reopened = await filePreviewEditor(page, thread, file.path);
    await (await revealTreeRow(thread.locator("[data-file-uri=" + JSON.stringify(directoryUri) + "]"))).click({ button: "right" });
    const shortcutResponse = page.waitForResponse((response) => response.request().method() === "POST"
      && new URL(response.url()).pathname === `/api/v1/sessions/${fixture.session_id}/file-tree-shortcuts`);
    await page.getByRole("menuitem", { name: "收藏到当前会话", exact: true }).click({ delay: 120 });
    const added = await shortcutResponse;
    assert.equal(added.status(), 200, await added.text());
    const settings = (await added.json()).data;
    assert.equal(settings.session_shortcuts.length, 1);
    shortcut = settings.session_shortcuts[0];
    assert.ok(shortcut.path.startsWith("backyard://gateway/"));
    await expect.poll(() => readFilePreviewText(reopened)).toBe(fixture.edited);
    await flushView();
    await page.reload({ waitUntil: "domcontentloaded" });
    await selectSession();
  }
  const shortcutRow = await revealTreeRow(thread.locator("[data-file-uri=" + JSON.stringify(shortcut.path) + "]").and(thread.locator("button.root")));
  assert.equal(await shortcutRow.getAttribute("data-file-uri"), shortcut.path);
  // 冷启动必须直接恢复展开状态；不能靠测试重新展开而掩盖丢失的视图。
  await expect(shortcutRow).toHaveAttribute("aria-expanded", "true");
  const fileRow = thread.locator(".files-tree-root button.files-tree-item").filter({
    has: page.locator(".file-label").getByText(fixture.file_name, { exact: true }),
  }).first();
  await revealTreeRow(fileRow);
  const previewUri = await fileRow.getAttribute("data-file-uri");
  assert.ok(previewUri?.startsWith(shortcut.path + "/"));
  if (fixture.persist_files) {
    const restored = await filePreviewEditor(page, thread, previewUri);
    await expect.poll(() => readFilePreviewText(restored)).toBe(fixture.edited);
  }
  await fileRow.click();
  const editor = await filePreviewEditor(page, thread, previewUri);
  await expect.poll(() => readFilePreviewText(editor)).toBe(fixture.edited);
  const reopenedContent = await readFilePreviewText(editor);
  await Promise.all(pending);
  assert.deepEqual(pageErrors, []);
  assert.ok(exchanges.some(item => new URL(item.url).pathname.endsWith("/files/content")
    && item.status === 200 && item.body.data.path === previewUri
    && item.body.data.content === fixture.edited), "重开必须从真实文件 owner 读取已保存正文");
  await flushView();
  await writeFile(output, JSON.stringify({ shortcut_uri: shortcut.path, reopened_content: reopenedContent,
    preview_uri: previewUri, expanded_restored: true, page_errors: pageErrors, exchanges }, null, 2) + "\n");
  }
  page.off("requestfinished", observeFileResponse);
  await Promise.all(pending);
  await page.screenshot({ path: `${artifacts}/native-directory-browser.png` });
} catch (error) {
  if (page && observeFileResponse) page.off("requestfinished", observeFileResponse);
  await Promise.allSettled(pending);
  await writeFile(`${artifacts}/native-directory-failure-exchanges.json`, JSON.stringify({ page_errors: pageErrors, exchanges, failed_requests: failedRequests }, null, 2) + "\n");
  if (page) {
    await writeFile(`${artifacts}/native-directory-failure.html`, await page.content());
    await page.screenshot({ path: `${artifacts}/native-directory-failure.png` });
  }
  throw error;
} finally {
  try { if (context) await context.close(); }
  finally {
    await releaseChromiumTemporaryDirectory();
  }
}
