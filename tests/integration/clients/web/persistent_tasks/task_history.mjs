import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { openWorkbench, persistentTasksPanel, selectThread } from "./workbench.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const port = process.env.BACKYARD_TASK_HISTORY_CDP;
assert(artifacts && port, "需要浏览器产物目录和调试端口");
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
  args: ["--disable-dev-shm-usage", `--remote-debugging-port=${port}`] });
let page;
try {
  const first = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const second = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  page = await first.newPage();
  const observer = await second.newPage();
  const errors = [];
  const currentLists = [];
  for (const client of [page, observer]) client.on("request", request => {
    const url = new URL(request.url());
    if (request.method() === "GET" && url.pathname.endsWith("/persistent-tasks") && url.searchParams.get("view") === "current") {
      currentLists.push(url.search);
    }
  });
  page.on("pageerror", error => errors.push(String(error)));
  observer.on("pageerror", error => errors.push(String(error)));
  const command = (id, target = page) => target.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
  const theme = async (name, css) => {
    await page.waitForFunction(() => performance.getEntriesByName("code/didHandleExtensionPoint/themes", "mark").length > 0);
    const choosing = command("workbench.action.selectTheme");
    await page.locator(".quick-input-widget input").fill(name);
    await page.locator(".quick-input-list .monaco-list-row").filter({ hasText: name }).first().click();
    await choosing;
    await expect(page.locator(".monaco-workbench")).toHaveClass(new RegExp(`(?:^| )${css}(?: |$)`));
  };
  const scan = async (label, selector) => {
    const result = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
      "--cdp", `http://127.0.0.1:${port}`, "--selector", `.backyard-react-surface >> ${selector}`], { timeout: 25_000 });
    await writeFile(join(artifacts, `contrast-${label}.log`), result.stdout + result.stderr);
  };
  const name = "构建完成提醒";
  const ended = "一分钟后报时";
  const row = (view, name) => view.getByRole("button", { name, exact: true });
  await openWorkbench(page, fixture.baseUrl);
  await theme("Light Modern", "vs");
  const thread = await selectThread(page, fixture.owner, 0);
  const status = thread.getByTestId("thread-status");
  const trigger = status.locator("button[data-status-section=tasks]");
  await trigger.click();
  await expect(status.locator(".composer-task-row")).toHaveCount(2);
  await expect(row(status, name)).toHaveCount(0);
  await expect(row(status, ended)).toHaveCount(0);
  const composer = thread.getByTestId("composer-input");
  const statusBox = await status.boundingBox();
  const inputBox = await composer.boundingBox();
  assert(statusBox && inputBox);
  await page.screenshot({ path: join(artifacts, "01-composer.png"), clip: {
    x: statusBox.x, y: statusBox.y, width: statusBox.width, height: inputBox.y + inputBox.height + 50 - statusBox.y,
  } });
  await scan("light-composer", "[data-testid='thread-status']");

  await row(status, "检查发布构建").click();
  const side = thread.getByRole("region", { name: "当前会话关联任务", exact: true });
  await expect(side.getByRole("button", { name: "暂停任务", exact: true })).toBeVisible();
  await row(side, "返回任务列表").click();
  await row(side, "历史").click();
  await expect(row(side, name)).toBeVisible();
  await expect(row(side, ended)).toBeVisible();
  await expect(row(side, "同步持续集成状态")).toHaveCount(0);
  await side.screenshot({ path: join(artifacts, "02-session-tasks.png") });
  await scan("light-session", ".persistent-tasks-session");
  await row(side, name).click();
  await row(side, "复制为新任务").click();
  const copy = side.getByRole("form", { name: "创建任务" });
  await expect(copy.getByLabel("任务名称", { exact: true })).toHaveValue(name);
  await row(copy, "取消编辑").click();

  const observerUrl = new URL(fixture.baseUrl);
  observerUrl.searchParams.set("task-history-observer", "1");
  await openWorkbench(observer, observerUrl.href);
  await selectThread(observer, fixture.owner, 0);
  let observed = await persistentTasksPanel(observer);
  await expect(row(observed, "同步持续集成状态")).toBeVisible();
  await expect(row(observed, name)).toHaveCount(0);
  await row(side, "保留在当前列表").click();
  await expect(row(observed, name)).toBeVisible();
  await observer.reload({ waitUntil: "domcontentloaded" });
  await observer.waitForFunction(() => Boolean(globalThis.workbench?.commands?.executeCommand));
  observed = await persistentTasksPanel(observer);
  await expect(row(observed, name)).toBeVisible();
  await row(side, "返回任务列表").click();
  await row(side, "当前").click();
  await expect(row(side, name)).toBeVisible();
  assert.equal(await status.locator(".composer-task-row").filter({ hasText: name }).count(), 0);

  const ownPanel = await persistentTasksPanel(page);
  await expect(row(ownPanel, name)).toBeVisible();
  await ownPanel.getByRole("checkbox", { name: `选择归档 ${name}` }).check();
  await ownPanel.screenshot({ path: join(artifacts, "03-workspace-tasks.png") });
  await scan("light-workspace", ".persistent-tasks:not(.persistent-tasks-session)");
  await row(ownPanel, "将 1 项移入历史").click();
  await expect(row(observed, name)).toHaveCount(0);
  await expect(row(side, name)).toHaveCount(0);
  await row(ownPanel, "历史").click();
  await expect(row(ownPanel, name)).toBeVisible();
  await ownPanel.getByRole("combobox", { name: "所有状态", exact: true }).selectOption("terminated");
  await expect(row(ownPanel, ended)).toBeVisible();
  await expect(row(ownPanel, name)).toHaveCount(0);

  await theme("Dark Modern", "vs-dark");
  await scan("dark-workspace", ".persistent-tasks:not(.persistent-tasks-session)");
  await row(side, "历史").click();
  await expect(row(side, name)).toBeVisible();
  await scan("dark-session", ".persistent-tasks-session");
  if (await trigger.getAttribute("aria-expanded") !== "true") await trigger.click();
  await expect(status.locator(".composer-task-row")).toHaveCount(2);
  await scan("dark-composer", "[data-testid='thread-status']");
  assert.deepEqual(errors, []);
  assert.deepEqual(currentLists, [], "已有实时首帧，切换任务视图或刷新页面不应再读取当前列表");
  await writeFile(join(artifacts, "actual.json"), JSON.stringify({ crossClient: "confirmed", composer: 2 }, null, 2));
} catch (error) {
  if (page) await page.screenshot({ path: join(artifacts, "failure.png") });
  throw error;
} finally {
  await browser.close();
}
