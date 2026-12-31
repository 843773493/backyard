import { expect, test } from "bun:test";
import { chromium } from "playwright";

test("独立文档在窄工具栏保留按钮名称、焦点、键盘操作和主题色", async () => {
  const server = Bun.serve({
    hostname: "127.0.0.1", port: 0,
    fetch(request) {
      if (new URL(request.url).pathname === "/action-button.css") {
        return new Response(Bun.file(new URL(import.meta.resolve("@backyard/ui/action-button.css"))));
      }
      return new Response(`<!doctype html>
        <link rel="stylesheet" href="/action-button.css">
        <section style="width: 360px; container: bkyd-action-toolbar / inline-size">
          <button class="button-with-icon" data-compact-label aria-label="刷新">
            <span class="codicon" aria-hidden="true">↻</span><span class="button-label">刷新</span>
          </button>
        </section>`, { headers: { "Content-Type": "text/html; charset=utf-8" } });
    },
  });
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  try {
    const page = await browser.newPage();
    await page.goto(server.url.href);
    const toolbar = page.locator("section");
    const button = page.getByRole("button", { name: "刷新" });
    const label = button.locator(".button-label");
    expect(await label.isVisible()).toBe(true);
    await toolbar.evaluate(node => { node.style.width = "150px"; });
    expect(await label.isVisible()).toBe(false);
    expect((await button.boundingBox()).width).toBeGreaterThanOrEqual(24);
    await page.keyboard.press("Tab");
    expect(await button.evaluate(node => node.matches(":focus-visible"))).toBe(true);
    const oldFocus = await button.evaluate(node => getComputedStyle(node).outlineColor);
    await toolbar.evaluate(node => node.style.setProperty("--bkyd-focus-border", "#124567"));
    expect(await button.evaluate(node => getComputedStyle(node).outlineColor)).toBe("rgb(18, 69, 103)");
    expect(oldFocus).not.toBe("rgb(18, 69, 103)");
    await toolbar.evaluate(node => node.style.removeProperty("--bkyd-focus-border"));
    expect(await button.evaluate(node => getComputedStyle(node).outlineColor)).toBe(oldFocus);
    await toolbar.evaluate(node => {
      node.style.setProperty("--bkyd-toolbar-hover-background", "#345678");
      node.style.setProperty("--bkyd-toolbar-active-background", "#123456");
      node.style.setProperty("--bkyd-text-disabled", "#56789a");
    });
    await button.hover();
    expect(await button.evaluate(node => getComputedStyle(node).backgroundColor)).toBe("rgb(52, 86, 120)");
    await page.mouse.down();
    expect(await button.evaluate(node => getComputedStyle(node).backgroundColor)).toBe("rgb(18, 52, 86)");
    await page.mouse.up();
    expect(await button.evaluate(node => getComputedStyle(node).backgroundColor)).toBe("rgb(52, 86, 120)");
    await button.evaluate(node => {
      node.addEventListener("click", () => { node.dataset.activated = "yes"; });
    });
    await page.keyboard.press("Enter");
    expect(await button.getAttribute("data-activated")).toBe("yes");
    await button.evaluate(node => { node.disabled = true; delete node.dataset.activated; });
    await page.keyboard.press("Enter");
    expect(await button.getAttribute("data-activated")).toBeNull();
    expect(await button.evaluate(node => getComputedStyle(node).color)).toBe("rgb(86, 120, 154)");
    await toolbar.evaluate(node => {
      for (const role of ["text-disabled", "toolbar-hover-background", "toolbar-active-background"]) {
        node.style.removeProperty("--bkyd-" + role);
      }
    });
    expect(await button.evaluate(node => getComputedStyle(node).color)).not.toBe("rgb(86, 120, 154)");
    await toolbar.evaluate(node => { node.style.width = "360px"; });
    expect(await label.isVisible()).toBe(true);
  } finally {
    await browser.close();
    await server.stop(true);
  }
});
