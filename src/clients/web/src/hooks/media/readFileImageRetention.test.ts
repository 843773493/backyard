import { beforeEach, afterEach, expect, spyOn, test } from "bun:test";
import { ReadFileImageRetention } from "./readFileImageRetention";

let now = 0;
let time: ReturnType<typeof spyOn<Performance, "now">>;
let timer: ReturnType<typeof spyOn<typeof globalThis, "setTimeout">>;

beforeEach(() => {
  now = 0;
  time = spyOn(performance, "now").mockImplementation(() => now);
  timer = spyOn(globalThis, "setTimeout").mockImplementation(Object.assign(() => 1, setTimeout));
});

afterEach(() => {
  timer.mockRestore();
  time.mockRestore();
});

test("关闭后保留 60 秒，重开再关闭重新计时", () => {
  const cache = new ReadFileImageRetention();
  cache.retain("item", "image");
  now = 59_999;
  expect(cache.read("item")).toBe("image");
  cache.retain("item", "image");
  now = 60_000;
  expect(cache.read("item")).toBe("image");
  now = 119_999;
  expect(cache.read("item")).toBeUndefined();
});

test("图片超额时优先回收最早关闭项，超大单图不占缓存", () => {
  const cache = new ReadFileImageRetention();
  const picture = "a".repeat(2 * 1024 * 1024);
  cache.retain("first", picture);
  cache.retain("second", picture);
  cache.retain("third", picture);
  expect(cache.read("first")).toBeUndefined();
  expect(cache.read("second")).toBe(picture);
  expect(cache.read("third")).toBe(picture);
  cache.retain("oversized", `${picture}${picture}a`);
  expect(cache.read("oversized")).toBeUndefined();
  expect(cache.read("second")).toBe(picture);
});
