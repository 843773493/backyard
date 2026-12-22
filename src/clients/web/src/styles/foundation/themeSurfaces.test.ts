import { describe, expect, test } from "bun:test";

function surfaceOpacity(css: string, token: string): number {
  const escapedToken = token.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const definition = css.match(
    new RegExp(
      `${escapedToken}\\s*:\\s*color-mix\\([\\s\\S]*?([0-9]+)%\\s*,\\s*transparent\\s*\\)`,
    ),
  );
  if (!definition) throw new Error(`找不到可计算的语义表面 token：${token}`);
  return Number(definition[1]) / 100;
}

describe("顶层语义表面", () => {
  test("顶层布局只使用语义表面 token", async () => {
    const css = await Bun.file(new URL("./themeSurfaces.css", import.meta.url)).text();

    for (const token of [
      "--bkyd-canvas-background",
      "--bkyd-chrome-surface",
      "--bkyd-workspace-surface",
      "--bkyd-panel-surface",
      "--bkyd-floating-surface",
      "--bkyd-critical-surface",
      "--bkyd-surface-backdrop-filter",
      "--bkyd-chrome-backdrop-filter",
      "--bkyd-workspace-backdrop-filter",
    ]) {
      expect(css).toContain(`var(${token})`);
    }
    expect(css).not.toContain("--bkyd-page-background");
    expect(css).not.toContain("--bkyd-panel-background");
    expect(css).not.toContain("--vscode-");
  });

  test("布局宿主透明且大面积工作区不叠加内容面板", async () => {
    const css = await Bun.file(new URL("./themeSurfaces.css", import.meta.url)).text();

    expect(css).toMatch(/\[data-bkyd-surface="layout"\][\s\S]*?background:\s*transparent/);
    // 新宿主实际应用完整产品样式且不影响外层的行为，由 react_surface.mjs 验证。
    expect(css).toMatch(
      /\[data-bkyd-surface="workspace"\][\s\S]*?backdrop-filter:\s*var\(--bkyd-workspace-backdrop-filter\)/,
    );
  });

  test("辅助区所有标签页及整区列表后代保持透明", async () => {
    const [surfaceCss, layoutCss] = await Promise.all([
      Bun.file(new URL("./themeSurfaces.css", import.meta.url)).text(),
      Bun.file(new URL("./workbenchLayout.css", import.meta.url)).text(),
    ]);
    const contractStart = surfaceCss.indexOf(
      ".thread-resource-panel > .thread-resource-view-body",
    );
    const contractEnd = surfaceCss.indexOf("}", contractStart);
    const contract = surfaceCss.slice(contractStart, contractEnd + 1);

    expect(contractStart).toBeGreaterThanOrEqual(0);
    for (const selector of [
      ".thread-resource-panel > .thread-resource-view-body",
      ".thread-resource-runtime-body > .resource-panel",
      ".thread-resource-runtime-body .panel-list",
      ".thread-resource-runtime-body .resource-tree",
      ".thread-resource-runtime-body .empty-state",
    ]) {
      expect(contract).toContain(selector);
    }
    expect(contract).toMatch(/background:\s*transparent/);
    // 所有六个真实资源标签的 surface 及计算背景色由 react_surface.mjs 逐项核对。
    expect(layoutCss).not.toMatch(
      /\.thread-resource-runtime-body\s*\{[^}]*background:/,
    );
    expect(layoutCss).not.toMatch(
      /\.thread-resource-runtime-body\s+\.(?:resource-panel|panel-list|empty-state)\s*\{[^}]*background:/,
    );
  });

  test("默认遮罩下导航和工作区仍保留可感知的背景透出量", async () => {
    const themeCss = await Bun.file(new URL("./theme.css", import.meta.url)).text();
    const overlayOpacity = 0.44;
    const chromeVisibility =
      (1 - overlayOpacity) * (1 - surfaceOpacity(themeCss, "--bkyd-chrome-surface"));
    const workspaceVisibility =
      (1 - overlayOpacity) * (1 - surfaceOpacity(themeCss, "--bkyd-workspace-surface"));
    const panelOpacity = surfaceOpacity(themeCss, "--bkyd-panel-surface");

    expect(chromeVisibility).toBeGreaterThanOrEqual(0.12);
    expect(workspaceVisibility).toBeGreaterThanOrEqual(0.18);
    expect(panelOpacity).toBeGreaterThanOrEqual(0.8);
    expect(themeCss).toMatch(/--bkyd-workspace-backdrop-filter:\s*none/);
  });

});
