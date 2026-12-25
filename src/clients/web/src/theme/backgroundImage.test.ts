import { describe, expect, test } from "bun:test";
import { DEFAULT_THEME_BACKGROUND_OVERLAY, applyBackground, preloadThemeImage,
  DEFAULT_BACKGROUND, readAppearanceBackground, type AppearanceBackground } from "./backgroundImage";

function rootStub() {
  const values = new Map<string, string>();
  const style = {
    colorScheme: "dark",
    setProperty: (name: string, value: string) => { values.set(name, value); },
    removeProperty: (name: string) => { const previous = values.get(name) ?? ""; values.delete(name); return previous; },
  };
  return { root: { style } as unknown as HTMLElement, style, values };
}
const background = (url: string | null): AppearanceBackground => ({
  ...DEFAULT_BACKGROUND, image: url ?? "", position: "right center", size: "contain", repeat: "repeat-x",
});

describe("Workbench 宿主背景", () => {
  test("图片读取失败保留原始 URL", async () => {
    const image = {} as HTMLImageElement;
    const pending = preloadThemeImage("/missing", new AbortController().signal, () => image);
    image.onerror?.(new Event("error"));
    await expect(pending).rejects.toThrow("背景图片加载失败: /missing");
  });

  test("背景应用保留其它宿主与明暗模式，并可清除旧布局参数", () => {
    const { root, style, values } = rootStub();
    const second = rootStub();
    applyBackground(background("/second"), second.root);
    applyBackground(background("/image"), root);
    expect(Object.fromEntries(values)).toEqual({
      "--bkyd-background-image": 'url("/image")', "--bkyd-background-position": "right center",
      "--bkyd-background-size": "contain", "--bkyd-background-repeat": "repeat-x",
      "--bkyd-background-overlay": DEFAULT_THEME_BACKGROUND_OVERLAY,
    });
    expect(style.colorScheme).toBe("dark");
    applyBackground(background(null), root);
    expect(Object.fromEntries(values)).toEqual({ "--bkyd-background-image": "none" });
    expect(second.values.get("--bkyd-background-image")).toBe('url("/second")');
  });

  test("取消后不等待迟到解码结果", async () => {
    let finishDecode!: () => void;
    const image = { removeAttribute() {}, decode: () => new Promise<void>(resolve => { finishDecode = resolve; }),
      naturalWidth: 64, naturalHeight: 27 } as unknown as HTMLImageElement;
    const controller = new AbortController();
    const pending = preloadThemeImage("/old", controller.signal, () => image);
    image.onload?.(new Event("load"));
    controller.abort(new Error("背景已切换"));
    await expect(pending).rejects.toThrow("背景已切换");
    finishDecode();
  });

  test("释放后的宿主不发起图片读取", async () => {
    const controller = new AbortController();
    controller.abort(new Error("宿主已释放"));
    await expect(preloadThemeImage("/closed", controller.signal,
      () => { throw new Error("不应创建图片"); })).rejects.toThrow("宿主已释放");
  });
});

test("原生配置支持局部对象，并要求图片有明确 HTTP 目标", () => {
  expect(readAppearanceBackground({ image: "https://example.com/bg.png" })).toEqual({ ...DEFAULT_BACKGROUND, image: "https://example.com/bg.png" });
  for (const image of ["/api/gateway/ui-assets/id", "file:///tmp/bg.png"]) expect(() => readAppearanceBackground({ image })).toThrow();
  expect(() => readAppearanceBackground({ image: 42 })).toThrow();
  expect(() => readAppearanceBackground({ constructor: "unknown" })).toThrow();
});

test("整窗壁纸和会话阅读模糊可分别设置，旧配置默认关闭", () => {
  expect(readAppearanceBackground({ blur: 2, readingBlur: 8 })).toEqual({ ...DEFAULT_BACKGROUND, blur: 2, readingBlur: 8 });
  expect(readAppearanceBackground({})).toMatchObject({ blur: 0, readingBlur: 0 });
  for (const value of [-1, 4.5, 25, "8"]) {
    expect(() => readAppearanceBackground({ blur: value })).toThrow();
    expect(() => readAppearanceBackground({ readingBlur: value })).toThrow();
  }
});
