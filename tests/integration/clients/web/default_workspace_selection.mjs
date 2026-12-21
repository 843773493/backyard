import { writeFile } from "node:fs/promises";
import process from "node:process";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { gatewayWorkspaceKey } from "../../../../src/clients/web/src/api/workspaceIdentity.ts";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const browser = await chromium.launch({
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  headless: true,
});
const errors = [];
let first;
try {
  const context = await browser.newContext({ locale: "zh-CN", viewport: { width: 1440, height: 900 } });
  const observer = await browser.newContext({ locale: "zh-CN", viewport: { width: 1440, height: 900 } });
  first = await context.newPage();
  const second = await observer.newPage();
  for (const page of [first, second]) page.on("pageerror", error => errors.push(error.message));
  const progress = [];
  let firstSockets = 0;
  first.on("websocket", socket => {
    if (new URL(socket.url()).pathname !== "/api/gateway/realtime") return;
    firstSockets += 1;
    socket.on("framereceived", ({ payload }) => {
      const frame = JSON.parse(String(payload));
      if (frame.event === "workspace_copy_progress") progress.push(frame.data);
    });
  });
  const row = (page, workspace) => page.getByTestId(`workspace-node-${gatewayWorkspaceKey(workspace)}`);
  const openMenu = async (page, workspace) => {
    await row(page, workspace).click({ button: "right", timeout: 30_000 });
    return page.getByRole("menu").filter({ hasText: "工作区详情" });
  };
  await Promise.all([first, second].map(page => page.goto(process.env.BACKYARD_BROWSER_BASE_URL, {
    waitUntil: "domcontentloaded",
  })));
  if (fixture.migration) {
    const targetKey = gatewayWorkspaceKey(fixture.target);
    const catalogRow = (page, id) => page.getByTestId(`catalog-node-${targetKey}-${id}`);
    const existing = catalogRow(second, fixture.existingFolder);
    const openTarget = async page => {
      await expect(row(page, fixture.target)).toBeVisible({ timeout: 30_000 });
      const expansion = row(page, fixture.target).getByRole('button', { name: `展开工作区 ${fixture.target.name}` });
      if (await expansion.count()) await expansion.click();
    };
    await openTarget(second);
    await expect(existing).toBeVisible();
    const menu = await openMenu(first, fixture.original);
    await menu.getByRole("menuitem", { name: "复制会话到其他工作区…" }).click();
    const dialog = first.getByRole("dialog").filter({ hasText: "复制会话到其他工作区" });
    const target = dialog.getByRole("button", { name: "复制到" });
    await target.press("Enter");
    await expect(dialog.getByRole("listbox", { name: "复制到" })).toBeFocused();
    await first.keyboard.press("Escape");
    await expect(dialog).toBeVisible();
    await expect(target).toBeFocused();
    await target.click();
    await dialog.locator(".backyard-search-dropdown").getByText(fixture.target.name, { exact: true }).click();
    await dialog.getByRole("button", { name: "预览范围" }).click();
    await expect(dialog.getByText("3 个会话（3 个已归档），1 个文件夹")).toBeVisible();
    // 让真实 Gateway 拒绝过期预览；没有回执的首次拒绝不能把目标锁死。
    const migrationEndpoint = url => url.pathname.includes("/migrations/");
    const staleConfirmation = async route => {
      if (route.request().method() !== "PUT") return route.continue();
      const confirmation = route.request().postDataJSON();
      await route.continue({ postData: { ...confirmation, source_catalog_revision: confirmation.source_catalog_revision + 1 } });
    };
    await first.route(migrationEndpoint, staleConfirmation);
    const rejected = first.waitForResponse(response => migrationEndpoint(new URL(response.url())) && response.request().method() === "PUT");
    await dialog.getByRole("button", { name: "确认复制" }).click();
    expect((await rejected).status()).toBe(409);
    await expect(target).toBeEnabled();
    await first.unroute(migrationEndpoint, staleConfirmation);
    await dialog.getByRole("button", { name: "预览范围" }).click();
    await expect(dialog.getByText("3 个会话（3 个已归档），1 个文件夹")).toBeVisible();
    const requests = [];
    const track = request => {
      const path = new URL(request.url()).pathname;
      if (/\/session-catalog\/(children|breadcrumb|snapshot)|\/migrations\//.test(path)) {
        requests.push({ url: request.url(), method: request.method() });
      }
    };
    first.on("request", track);
    second.on("request", track);
    // 真实 Gateway 已经提交，丢弃返回浏览器的 PUT 响应。只能用原批次补读，不能再提交或显示假失败。
    let committed;
    await first.route(url => url.pathname.includes("/migrations/"), async route => {
      if (route.request().method() !== "PUT") return route.continue();
      const delivered = await route.fetch({ timeout: 90_000 });
      committed = { status: delivered.status(), payload: await delivered.json(), headers: delivered.headers() };
      await route.abort("connectionreset");
    });
    const recovered = first.waitForResponse(response => response.request().method() === "GET"
      && new URL(response.url()).pathname.includes("/migrations/"), { timeout: 90_000 });
    await dialog.getByRole("button", { name: "确认复制" }).click();
    const response = await recovered;
    const payload = await response.json();
    expect(response.status(), JSON.stringify(payload)).toBe(200);
    expect(committed.status, JSON.stringify(committed.payload)).toBe(200);
    expect(committed.payload.request_id).toBe(committed.headers["x-request-id"]);
    expect(committed.payload.data).toEqual(payload.data);
    expect(payload.request_id).toBe(response.headers()["x-request-id"]);
    expect(payload.data.entries.map(entry => entry.status), JSON.stringify(payload)).toEqual(Array(4).fill("published"));
    await expect(dialog.getByText("已复制 3 / 3 个会话")).toBeVisible();
    await expect(dialog.getByRole("alert")).toHaveCount(0);
    const { target_node_id: root } = payload.data.root;
    await expect(catalogRow(second, root)).toBeVisible({ timeout: 15_000 });
    await expect(existing).toBeVisible();
    const revision = Math.max(payload.data.root.catalog_revision, ...payload.data.entries.map(entry => entry.catalog_revision));
    await dialog.getByRole("button", { name: "定位导入文件夹" }).click();
    await expect(catalogRow(first, root)).toBeVisible();
    expect(requests.some(({ url }) => {
      const path = new URL(url);
      return path.pathname.endsWith(`/breadcrumb/${root}`)
        && Number(path.searchParams.get("minimum_catalog_revision")) >= revision;
    })).toBe(true);
    await context.close();
    await expect(catalogRow(second, root)).toBeVisible();
    // 重开独立连接再读同一目录，不能重新提交迁移。短窗口内没有迁移轮询。
    await second.reload({ waitUntil: "domcontentloaded" });
    await openTarget(second);
    await expect(catalogRow(second, root)).toBeVisible({ timeout: 15_000 });
    await new Promise(resolve => setTimeout(resolve, 3000));
    const idleStarts = requests.length;
    await new Promise(resolve => setTimeout(resolve, 3000));
    expect(requests.slice(idleStarts)).toEqual([]);
    expect(requests.filter(request => new URL(request.url).pathname.includes("/migrations/"))
      .map(request => request.method)).toEqual(["PUT", "GET"]);
    expect(errors).toEqual([]);
    expect(firstSockets).toBe(1);
    expect(progress.some(event => event.operation_id === payload.data.operation_id && event.total_sessions === 3)).toBe(true);
    await writeFile(process.env.BACKYARD_BROWSER_RESULT_PATH, JSON.stringify({ ...payload, requests, idleStarts, progress, firstSockets }));
  } else {
    const option = "设为默认工作区";
    const remove = "移除工作区登记";
    const menuBefore = await openMenu(second, fixture.original);
    const currentDefault = menuBefore.getByRole("menuitem", { name: option });
    const protectedRemove = menuBefore.getByRole("menuitem", { name: remove });
    const tip = second.getByRole("tooltip");
    await expect(currentDefault).toBeDisabled();
    await expect(protectedRemove).toBeDisabled();
    await expect(tip).toHaveCount(0);
    await expect(menuBefore.getByText("当前默认工作区", { exact: true })).toHaveCount(0);
    await expect(menuBefore.getByText("请先将其他工作区设为默认，再移除此工作区。", { exact: true })).toHaveCount(0);
    await currentDefault.hover();
    await expect(tip).toHaveText("当前默认工作区");
    await protectedRemove.hover();
    await expect(tip).toHaveText("请先将其他工作区设为默认，再移除此工作区。");
    await protectedRemove.click({ force: true });
    await expect(menuBefore).toBeVisible();
    await expect(second.getByRole("dialog")).toHaveCount(0);
    await second.keyboard.press("Escape");
    await (await openMenu(first, fixture.target)).getByRole("menuitem", { name: option }).click();
    const confirm = first.getByRole("dialog").filter({ hasText: option });
    await expect(confirm).toContainText(fixture.original.name);
    await expect(confirm).toContainText(fixture.target.name);
    await confirm.getByRole("button", { name: "取消", exact: true }).click();
    await (await openMenu(first, fixture.target)).getByRole("menuitem", { name: option }).click();
    const receipt = first.waitForResponse(response => response.request().method() === "PUT"
      && new URL(response.url()).pathname === `/api/gateway/workspaces/${fixture.target.workspace_id}/default`);
    await confirm.getByRole("button", { name: option, exact: true }).click();
    const response = await receipt;
    const payload = await response.json();
    expect(response.status(), JSON.stringify(payload)).toBe(200);
    expect(payload.request_id).toBe(response.headers()["x-request-id"]);
    expect(payload.data.items.find(item => item.system_default).workspace_id).toBe(fixture.target.workspace_id);

    // 第二端不刷新页面；原共享实时通知触发目录补读后菜单应显示已提交状态。
    await expect(async () => {
      const menu = await openMenu(second, fixture.target);
      try {
        await expect(menu.getByRole("menuitem", { name: option })).toBeDisabled({ timeout: 500 });
        await expect(menu.getByRole("menuitem", { name: remove })).toBeDisabled({ timeout: 500 });
      } finally {
        await second.keyboard.press("Escape");
      }
    }).toPass({ timeout: 10_000 });
    await context.close();
    const menu = await openMenu(second, fixture.original);
    await expect(menu.getByRole("menuitem", { name: remove })).toBeEnabled();
    expect(errors).toEqual([]);
    await writeFile(process.env.BACKYARD_BROWSER_RESULT_PATH, JSON.stringify(payload));
  }
} catch (error) {
  if (first && !first.isClosed()) {
    await first.screenshot({ path: process.env.BACKYARD_BROWSER_SCREENSHOT_PATH, timeout: 5000 });
  }
  throw error;
} finally {
  await browser.close();
}
