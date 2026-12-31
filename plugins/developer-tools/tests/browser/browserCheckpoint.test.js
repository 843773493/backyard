import { inspect } from "node:util";
import { describe, expect, spyOn, test } from "bun:test";
import { BrowserSession } from "../../src/browser/server/browserSession.js";
import { captureBrowserCheckpoint, checkpointRestoreUrl, restoreBrowserCheckpoint } from "../../src/browser/server/resources/browserCheckpoint.js";

describe("浏览器检查点的运行时失败", () => {
  test.each(["capture_page", "capture_context", "acquire_context", "create_page", "restore_navigation", "restore_controls"])(
    "%s 保留原始异常与失败阶段，不复制原生存储位置", async (stage) => {
      const cause = Object.assign(new Error("EACCES /private/browser/profile"), { code: "EACCES" });
      const fail = async () => { throw cause; };
      const logged = spyOn(process.stderr, "write").mockImplementation(() => undefined);
      const browser = new BrowserSession({ manager: { persist: async () => undefined }, record: {
        browser_id: "browser_checkpoint_error", status: "running", reconciliation_status: "verified",
      } });
      const page = {
        isClosed: () => false, title: async () => "页面", url: () => "file:///user/opened.html",
        evaluate: stage === "capture_page" || stage === "restore_controls" ? fail : async () => ({}),
        goto: stage === "restore_navigation" ? fail : async () => undefined,
      };
      browser.context = {
        route: async () => undefined,
        storageState: stage === "capture_context" ? fail : async () => ({}),
        newPage: stage === "create_page" ? fail : async () => page,
      };
      const entry = { pageId: "page_checkpoint", page };
      browser.pageEntries.set(entry.pageId, entry);
      browser.registerPage = async () => entry;
      let releases = 0;
      browser.manager.runtimePool = {
        acquireContext: stage === "acquire_context" ? fail : async () => ({ browser: {}, context: browser.context }),
        releaseContext: async () => { releases += 1; },
      };
      try {
        const operation = stage.startsWith("capture_") ? captureBrowserCheckpoint(browser) : restoreBrowserCheckpoint(browser, {
          version: 1, browser_id: browser.id, pages: [{ page_id: entry.pageId, url: page.url() }],
        });
        const error = await operation.catch((failure) => failure);
        expect(error.cause).toBe(cause);
        expect(error.message).toContain(`stage=${stage}`);
        expect(error.message).toContain(browser.id);
        expect(error.message).not.toContain("/private/browser/profile");
        expect(error.code).toBe(stage.startsWith("restore_") ? "browser_checkpoint_page_restore_failed" : "EACCES");
        if (stage.startsWith("restore_")) expect(error.message).toContain(page.url());
        expect(logged.mock.calls.some((args) => args[0].includes(inspect(cause)))).toBe(true);
        expect(releases).toBe(stage === "create_page" || stage.startsWith("restore_") ? 1 : 0);
      } finally { logged.mockRestore(); }
    },
  );
});

describe("浏览器检查点恢复地址", () => {
  test("显式导航不访问已失效的活动页，仍恢复其他页，普通唤醒仍报告故障", async () => {
    const visited = [];
    let nextId = 0;
    const session = {
      id: "browser_test", record: {}, acquireRuntime: async () => {}, releaseRuntime: async () => {},
      createRuntimePage: async () => ({
        goto: async url => { visited.push(url); if (url.includes("127.0.0.1")) throw new Error("旧服务已关闭"); },
        evaluate: async () => { expect(visited.at(-1)).toBe("https://example.org/"); },
      }),
      registerPage: async () => ({ pageId: `new_${++nextId}` }), bindContextPageEvents() {},
      activatePage: async id => { expect(id).toBe("new_2"); },
    };
    const checkpoint = { version: 1, browser_id: session.id, active_page_id: "old",
      pages: [{ page_id: "other", url: "https://example.org/" }, { page_id: "old", url: "http://127.0.0.1:42617/" }] };
    await restoreBrowserCheckpoint(session, checkpoint, { replaceActivePage: true });
    expect(visited).toEqual(["https://example.org/"]);
    await expect(restoreBrowserCheckpoint(session, checkpoint)).rejects.toMatchObject({ code: "browser_checkpoint_page_restore_failed" });
  });

  test("普通SPA优先恢复pushState后的实际地址", () => {
    expect(checkpointRestoreUrl({
      url: "https://example.test/app/current-route",
      requested_url: "https://example.test/app",
      navigation_error: null,
    })).toBe("https://example.test/app/current-route");
  });

  test("Chromium错误页改用用户请求地址重试", () => {
    expect(checkpointRestoreUrl({
      url: "chrome-error://chromewebdata/",
      requested_url: "https://unreachable.example.test/",
      navigation_error: { message: "ERR_CONNECTION_REFUSED" },
    })).toBe("https://unreachable.example.test/");
  });

  test("被拒的内部预览重定向不能作为冷恢复的导航目标", () => {
    const preview = "https://old.backyard-preview.invalid/workspace-document/other-document.html";
    expect(checkpointRestoreUrl({
      url: "chrome-error://chromewebdata/", requested_url: preview, navigation_error: { message: "拒绝" },
    })).toBe("about:blank");
    expect(checkpointRestoreUrl({
      url: "https://example.test/", requested_url: preview, navigation_error: { message: "拒绝" },
    })).toBe("https://example.test/");
  });

  test("保存被拒的内部导航时只记录原网页，不记录临时地址", async () => {
    const preview = "https://old.backyard-preview.invalid/workspace-document/other-document.html";
    const original = "https://example.test/";
    const browser = new BrowserSession({ manager: {}, record: {
      browser_id: "browser_preview_checkpoint", status: "running", reconciliation_status: "verified",
    } });
    browser.context = {
      storageState: async () => ({ cookies: [], origins: [{ origin: new URL(preview).origin }] }),
    };
    browser.pageEntries.set("page_preview", {
      pageId: "page_preview", requestedUrl: preview, navigationError: { requested_url: preview },
      page: { isClosed: () => false, url: () => original, title: async () => "网页", evaluate: async () => ({}) },
    });
    browser.record.navigation_error = { requested_url: preview };
    const checkpoint = await captureBrowserCheckpoint(browser);
    expect(checkpointRestoreUrl(checkpoint.pages[0])).toBe(original);
    expect(JSON.stringify(checkpoint)).not.toContain("backyard-preview.invalid");
    expect(browser.toRecord().navigation_error).toBeNull();
  });
});
