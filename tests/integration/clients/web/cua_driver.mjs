import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { writeFile } from "node:fs/promises";
import path from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { selectPluginSource, waitForPluginWorkbench } from "../../../support/workbench/service_plugin_controls.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
  args: fixture.cdp ? ["--remote-debugging-port=" + fixture.cdp] : [] });
const evidence = { requests: [], errors: [] };
let page;
try {
  page = await browser.newPage({ viewport: { width: 1620, height: 1060 } });
  page.on("pageerror", error => evidence.errors.push(error.message));
  page.on("response", response => {
    const pathname = new URL(response.url()).pathname;
    if (["/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"].includes(pathname)) {
      evidence.requests.push({ pathname, status: response.status(), requestId: response.headers()["x-request-id"] });
    }
  });
  await page.goto(fixture.baseUrl, { waitUntil: "domcontentloaded" });
  await waitForPluginWorkbench(page);
  if (fixture.step === "register") {
    await page.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.mcp.focus", { preserveFocus: true }));
    await page.locator(".part.panel .title-actions").getByRole("button", { name: "添加 MCP 服务", exact: true }).click();
    const form = page.locator(".mcp-registration:visible");
    await expect(form).toBeVisible();
    await form.locator("summary").click();
    await form.getByLabel("Server ID").fill("desktop");
    await form.getByLabel("选择 MCP 服务来源").selectOption("plugin");
    if (fixture.remote) {
      await form.getByRole("button", { name: "Gateway 连接" }).click();
      const choice = page.locator(".quick-input-widget .monaco-list-row").filter({ hasText: fixture.remote.gateway_connection_id });
      if (fixture.remote.reverse_channel_id) {
        await expect(choice).toContainText("反向访问");
        await page.screenshot({ path: path.join(artifacts, "reverse-picker.png") });
      }
      await choice.click();
      await expect(form).toContainText(fixture.remote.gateway_connection_id);
    } else await form.locator("select[name=service]").selectOption({
      label: `backyard.cua-driver@${fixture.version} · desktop/mcp`,
    });
    await form.getByLabel("启用自动连接").check();
    await expect(form.getByLabel("保存到工作区")).toBeChecked();
    await page.screenshot({ path: path.join(artifacts, "registration.png") });
    if (fixture.cdp) {
      evidence.contrast = {};
      for (const [theme, scheme] of [["Dark Modern", "vs-dark"], ["Light Modern", "vs"]]) {
        const selection = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
        await page.locator(".quick-input-widget:visible input").first().fill(theme);
        await page.locator(".quick-input-list .monaco-list-row").filter({ hasText: theme }).first().click();
        await selection;
        await expect(page.locator(".monaco-workbench").first()).toHaveClass(new RegExp("(?:^| )" + scheme + "(?: |$)"));
        for (const width of [1440, 710]) {
          await page.setViewportSize({ width, height: 900 });
          await page.screenshot({ path: path.join(artifacts, scheme + "-" + width + ".png") });
          assert(await form.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
        }
        await page.setViewportSize({ width: 1440, height: 960 });
        const check = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
          "--cdp", "http://127.0.0.1:" + fixture.cdp, "--selector", ".backyard-react-surface >> .mcp-registration"], { timeout: 25000 });
        evidence.contrast[scheme] = check.stdout + check.stderr;
      }
    }
    const base = "/api/v1/mcp/registrations";
    const preview = page.waitForResponse(r => new URL(r.url()).pathname === base + "/preview");
    await form.getByRole("button", { name: "预览变更" }).click();
    const checked = await preview;
    assert.equal(checked.status(), 200, await checked.text());
    const submitted = page.waitForResponse(r => new URL(r.url()).pathname === base);
    await page.locator(".monaco-dialog-box").getByRole("button", { name: "添加 MCP 服务" }).click();
    const response = await submitted;
    assert.equal(response.status(), 200, await response.text());
    if (fixture.remote) {
      assert.deepEqual(checked.request().postDataJSON().service_route, fixture.remote);
      assert.deepEqual(response.request().postDataJSON().service_route, fixture.remote);
    }
    const body = await response.json();
    assert.equal(body.data.preview_id, (await checked.json()).data.preview_id);
    assert.equal(body.request_id, response.headers()["x-request-id"]);
    assert.equal(body.target.workspace_id, fixture.workspaceId);
    assert.equal(body.target.gateway_id, fixture.gatewayId);
    assert.equal(body.data.server_id, "desktop");
    assert.equal(body.data.persistent, true);
    evidence.registration = body;
    await expect(form).not.toBeVisible();
  } else if (fixture.step.startsWith("settings-")) {
    const prepare = async (page, allow, schema = false) => {
      const quick = page.locator(".quick-input-widget");
      const pick = label => quick.locator(".monaco-list-row").filter({ hasText: label }).click();
      const openSettings = async () => {
        await page.evaluate(() => { void globalThis.workbench.commands.executeCommand("backyard.settings.pluginParameters"); });
        await pick("Gateway 插件参数");
        // 版本说明的悬浮提示会覆盖行中心。核实当前选中项后用键盘确认。
        await expect(quick.locator(".monaco-list-row.focused")).toContainText("电脑操作");
        await quick.locator("input").first().press("Enter");
      };
      await openSettings();
      if (schema) {
        await pick("查看参数 schema");
        const dialog = page.locator('.monaco-dialog-box[role="dialog"]');
        await expect(dialog).toContainText("允许控制系统鼠标及前台窗口");
        await expect(dialog).toContainText("可能干扰");
        await expect(dialog).toContainText(/"default":\s*false/);
        await page.screenshot({ path: path.join(artifacts, "schema.png") });
        await dialog.getByRole("button", { name: "确定", exact: true }).click();
        await openSettings();
      }
      await pick("编辑参数 JSON");
      await selectPluginSource(page, "gateway_mutable_override");
      await pick("编辑此来源的参数");
      const input = quick.locator("input").first();
      if (!allow) await expect(input).toHaveValue(/"allow_foreground_control":\s*true/);
      await input.fill(JSON.stringify({ allow_foreground_control: allow }));
      await input.press("Enter");
      await expect(quick).toContainText("确认保存Gateway插件参数");
      return async (status = 200) => {
        const saved = page.waitForResponse(r => r.request().method() === "PUT" &&
          new URL(r.url()).pathname.endsWith("/config/sources/gateway_mutable_override"));
        await pick("确认保存Gateway插件参数");
        const response = await saved;
        assert.equal(response.status(), status, await response.text());
        const body = await response.json();
        if (status === 409) {
          const notice = page.locator(".notification-list-item-message").filter({ hasText: /变化|冲突|旧版本|409|改变/ });
          await expect(notice.last()).toBeVisible();
          evidence.conflict = { message: await notice.last().innerText(), requestId: response.headers()["x-request-id"] };
          await page.screenshot({ path: path.join(artifacts, "stale-setting.png") });
        } else {
          assert.equal(body.request_id, response.headers()["x-request-id"]);
          assert.equal(body.data.edit.state, "active");
          evidence.settings.push({ requestId: body.request_id, allow });
        }
        await expect(quick).not.toBeVisible();
      };
    };
    evidence.settings = [];
    if (fixture.step === "settings-conflict") {
      const second = await browser.newPage({ viewport: { width: 1440, height: 960 } });
      second.on("pageerror", error => evidence.errors.push(error.message));
      await second.goto(fixture.baseUrl, { waitUntil: "domcontentloaded" });
      await waitForPluginWorkbench(second);
      const stale = await prepare(second, true);
      await (await prepare(page, true))();
      await (await prepare(page, false))();
      await stale(409);
      await second.close();
    } else {
      await (await prepare(page, fixture.allow, fixture.allow))();
    }
  } else {
    await page.locator(`button[data-session-id="${fixture.sessionId}"]`).dblclick();
    const thread = page.locator(`section.backyard-thread[data-session-id="${fixture.sessionId}"][data-thread-id="${fixture.threadId}"]`);
    await expect(thread).toContainText("核验完成", { timeout: 20000 });
    const collapsed = thread.locator(".chat-process-header .chat-thinking-toggle[aria-expanded=false]");
    if (await collapsed.count()) await collapsed.last().click();
    const group = thread.locator(".chat-activity-group > .chat-thinking-toggle[aria-expanded=false]");
    await expect(thread.locator(".chat-activity-group, .chat-tool-row").last()).toBeVisible();
    if (await group.count()) await group.last().click();
    const tool = thread.locator(".chat-tool-row").last();
    await tool.locator(".chat-tool-summary").click();
    await expect(tool).toContainText(fixture.receipt, { timeout: 15000 });
    evidence.preview = await tool.innerText();
  }
  assert.deepEqual(evidence.errors, []);
  evidence.complete = true;
} finally {
  try {
    if (page) {
      if (!evidence.complete) evidence.visible = (await page.locator("body").innerText()).slice(-3500);
      await page.screenshot({ path: path.join(artifacts, fixture.step + ".png") });
    }
    await writeFile(path.join(artifacts, fixture.step + ".json"), JSON.stringify(evidence, null, 2));
  } finally {
    await browser.close();
  }
}
