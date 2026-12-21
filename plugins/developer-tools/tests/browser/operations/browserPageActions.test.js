import { inspect } from "node:util";
import { describe, expect, spyOn, test } from "bun:test";
import {
  clickElement,
  handleDialog,
  runPlaywrightCode,
  runWithStaleSelectorRecovery,
} from "../../../src/browser/server/operations/browserPageActions.js";
import { withTimeout } from "../../../src/browser/server/browserRuntime.js";

describe("用户处理浏览器文件选择", () => {
  test.each(["selectFiles", "filePayloads"])("%s失败保留原原因与选择器，重试复用同一原生入口", async (input) => {
    const cause = Object.assign(new Error("ENOENT /private/selected-file"), { code: "ENOENT", statusCode: 503 });
    const calls = [];
    let fail = true;
    const page = {};
    const chooser = { page: () => page, setFiles: async (files) => { calls.push(files); if (fail) throw cause; } };
    const session = {
      id: "browser_files", activePageId: "another_page", pendingFileChooser: chooser,
      pageEntries: new Map([["page_files", { pageId: "page_files", page }]]),
    };
    const selected = input === "selectFiles" ? ["/private/selected-file"]
      : [{ name: "selected.txt", data: Buffer.from("文件正文").toString("base64") }];
    const diagnostics = spyOn(process.stderr, "write").mockImplementation(() => undefined);
    try {
      const failure = await handleDialog(session, { [input]: selected }).catch((error) => error);
      expect(failure).toMatchObject({ cause, code: "ENOENT", statusCode: 503 });
      expect(failure.message).toContain("stage=select_files");
      expect(failure.message).toContain("page_id=page_files");
      expect(failure.message).not.toContain("another_page");
      expect(failure.message).not.toContain("/private/selected-file");
      expect(session.pendingFileChooser).toBe(chooser);
      expect(diagnostics.mock.calls[0][0]).toContain(inspect(cause));
      fail = false;
      expect((await handleDialog(session, { [input]: selected })).summary).toContain("1 个文件");
      expect(session.pendingFileChooser).toBeNull();
      expect(calls).toHaveLength(2);
      if (input === "selectFiles") expect(calls[1]).toBe(selected);
      else expect(calls[1][0].buffer.toString("utf8")).toBe("文件正文");
    } finally { diagnostics.mockRestore(); }
  });

  test("将用户设备文件以内存载荷交给 Playwright", async () => {
    let selectedFiles = null;
    const session = {
      pendingDialog: null,
      pageEntries: new Map(),
      pendingFileChooser: {
        page: () => ({}),
        setFiles: async (files) => {
          selectedFiles = files;
        },
      },
    };

    const result = await handleDialog(session, {
      filePayloads: [{
        name: "hello.txt",
        mimeType: "text/plain",
        data: Buffer.from("你好").toString("base64"),
      }],
    });

    expect(result.summary).toContain("1 个文件");
    expect(selectedFiles[0].name).toBe("hello.txt");
    expect(selectedFiles[0].buffer.toString("utf8")).toBe("你好");
    expect(session.pendingFileChooser).toBeNull();
  });
});

describe("原生对话框失败与重试", () => {
  for (const nativePath of ["/private/browser/dialog", "C:\\private\\dialog", "\\\\server\\private\\dialog"]) {
    test.each([
      ["dismiss", { acceptModal: false }, undefined, "已取消"],
      ["accept", {}, undefined, "已接受"],
      ["accept", { promptText: "新的输入" }, "新的输入", "已接受"],
    ])(`%s失败保留原对话框和诊断：${nativePath}`, async (method, args, expectedText, summary) => {
      const cause = Object.assign(new Error(`EACCES ${nativePath}`), { code: "EACCES", statusCode: 503 });
      let fail = true;
      const calls = [];
      const dialog = { [method]: async (...values) => { calls.push(values); if (fail) throw cause; } };
      const pending = { pageId: "dialog_page", message: "原生提示", dialog };
      const session = { id: "browser_dialog", activePageId: "another_page", pendingDialog: pending };
      const diagnostics = spyOn(process.stderr, "write").mockImplementation(() => undefined);
      try {
        const failure = await handleDialog(session, args).catch((error) => error);
        expect(failure).toMatchObject({ cause, code: "EACCES", statusCode: 503 });
        expect(failure.message).toContain(`stage=dialog.${method}`);
        expect(failure.message).toContain("browser_id=browser_dialog, page_id=dialog_page");
        expect(failure.message).not.toContain(nativePath);
        expect(session.pendingDialog).toBe(pending);
        expect(diagnostics.mock.calls[0][0]).toContain(inspect(cause));
        fail = false;
        expect((await handleDialog(session, args)).summary).toBe(`${summary}对话框: 原生提示`);
        expect(session.pendingDialog).toBeNull();
        expect(calls).toEqual([expectedText === undefined ? [] : [expectedText], expectedText === undefined ? [] : [expectedText]]);
      } finally { diagnostics.mockRestore(); }
    });
  }
});

describe("失效元素 ref", () => {
  test("目标已移除时立即返回专用错误", async () => {
    const locator = {
      count: async () => 0,
      click: async () => {
        throw new Error("不应执行 click");
      },
    };
    const page = { locator: () => ({ first: () => locator }) };
    const refs = new Map([["r1_e1", { selector: "[data-backyard-ref=r1_e1]" }]]);

    try {
      await clickElement(page, refs, { ref: "r1_e1" });
      throw new Error("预期 clickElement 失败");
    } catch (error) {
      expect(error.code).toBe("browser_stale_element_ref");
      expect(error.message).toContain("请重新调用 readPage");
    }
  });

  test("导航后显式 selector 短暂缺失时等待并完成点击", async () => {
    let available = false;
    let clicked = false;
    const locator = {
      count: async () => (available ? 1 : 0),
      click: async () => {
        clicked = true;
      },
    };
    const page = {
      locator: () => ({ first: () => locator }),
      waitForSelector: async (selector, options) => {
        expect(selector).toBe("#game");
        expect(options).toMatchObject({ state: "attached" });
        available = true;
      },
    };

    await clickElement(page, new Map(), { selector: "#game" });

    expect(clicked).toBe(true);
  });

  test("selector stale 时只重新读取一次并重新定位，仍失败则停止", async () => {
    let actionCount = 0;
    let refreshCount = 0;
    const stale = Object.assign(new Error("stale"), { code: "browser_stale_element_ref" });
    const result = await runWithStaleSelectorRecovery(
      {},
      new Map(),
      { selector: "#game" },
      async () => {
        actionCount += 1;
        if (actionCount === 1) throw stale;
        return "clicked";
      },
      async () => {
        refreshCount += 1;
      },
    );

    expect(result).toBe("clicked");
    expect(actionCount).toBe(2);
    expect(refreshCount).toBe(1);
  });
});

describe("Playwright 代码超时", () => {
  test("用户脚本的页面 action 超时预算短于工具预算", async () => {
    const timeouts = [];
    const page = {
      setDefaultTimeout: (timeoutMs) => timeouts.push(["action", timeoutMs]),
      setDefaultNavigationTimeout: (timeoutMs) => timeouts.push(["navigation", timeoutMs]),
    };

    const result = await runPlaywrightCode(
      { page, context: {}, browser: {}, trackExecution: (execution) => execution },
      { code: "return 'ok';", timeoutMs: 1000 },
    );

    expect(result.result).toBe("ok");
    expect(timeouts).toEqual([
      ["action", 750],
      ["navigation", 750],
    ]);
  });

  test("触发取消信号并返回可重试的超时错误", async () => {
    let timeoutError = null;
    const run = runPlaywrightCode(
      { page: {}, context: {}, browser: {}, trackExecution: (execution) => execution },
      {
        code: "await new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason)));",
        timeoutMs: 10,
      },
      {
        onTimeout: (error) => {
          timeoutError = error;
        },
      },
    );

    await expect(run).rejects.toMatchObject({
      code: "browser_tool_timeout",
      timeout_ms: 10,
      retryable: true,
      recovery: "page_reset",
    });
    expect(timeoutError).toMatchObject({ code: "browser_tool_timeout" });
  });

  test("超时不等待页面 reset，恢复 promise 由调用方单独收敛", async () => {
    let recoveryFinished = false;
    let finishRecovery;
    const recovery = new Promise((resolve) => {
      finishRecovery = () => {
        recoveryFinished = true;
        resolve();
      };
    });

    await expect(
      withTimeout(new Promise(() => undefined), 5, "Playwright 代码执行", {
        onTimeout: () => recovery,
      }),
    ).rejects.toMatchObject({
      code: "browser_tool_timeout",
      retryable: true,
    });

    expect(recoveryFinished).toBe(false);
    finishRecovery();
    await recovery;
    expect(recoveryFinished).toBe(true);
  });

  test.each(["sync", "async", "deferred"])("恢复失败只公开阶段，原异常保留在诊断与 cause: %s", async (mode) => {
    const cause = new Error("EACCES: /private/browser/profile; C:\\Users\\test\\profile; \\\\host\\share\\profile");
    const diagnostics = spyOn(process.stderr, "write").mockImplementation(() => undefined);
    let rejectRecovery;
    const recovery = new Promise((_, reject) => { rejectRecovery = reject; });
    try {
      const failure = await withTimeout(new Promise(() => undefined), 5, "Playwright 代码执行", {
        onTimeout: () => {
          if (mode === "sync") throw cause;
          return mode === "async" ? Promise.reject(cause) : recovery;
        },
      }).catch((error) => error);
      if (mode === "deferred") {
        expect(failure.recovery).toBe("page_reset");
        expect(diagnostics).not.toHaveBeenCalled();
        rejectRecovery(cause);
        await new Promise((resolve) => setTimeout(resolve, 0));
      }
      expect(failure).toMatchObject({
        code: "browser_tool_timeout", timeout_ms: 5, retryable: true,
        recovery: "page_reset_failed",
        recovery_error: "浏览器页面重置失败: stage=reset_page",
      });
      expect(failure.message).toContain("stage=reset_page");
      expect(failure.message).not.toContain(cause.message);
      expect(failure.cause).toBe(cause);
      expect(diagnostics).toHaveBeenCalledTimes(1);
      expect(diagnostics.mock.calls[0][0]).toContain(inspect(cause));
    } finally {
      diagnostics.mockRestore();
    }
  });
});
