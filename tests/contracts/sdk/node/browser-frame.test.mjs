import assert from "node:assert/strict";
import { test } from "node:test";
import { decodeBrowserBinaryFrame, encodeBrowserBinaryFrame } from "@backyard/plugin-sdk/browser-protocol";

// 从迁移前的插件编码器取得，包含多字节 UTF-8 元数据和最短 JPEG 样本。
const wire = Buffer.concat([
  Buffer.from("000000b4", "hex"),
  Buffer.from('{"type":"frame","frameId":7,"browserId":"窗口","pageId":"page_1","documentRevision":2,"width":20,"height":10,"pixelWidth":40,"pixelHeight":20,"pageScaleFactor":2,"timestamp":1.5}'),
  Buffer.from("ffd8ffd9", "hex"),
]);

test("Browser SDK 与旧帧互通，解码直接返回 JPEG 字节视图", () => {
  const { jpeg, ...metadata } = decodeBrowserBinaryFrame(wire);
  assert.deepEqual(metadata, {
    type: "frame", frameId: 7, browserId: "窗口", pageId: "page_1", documentRevision: 2,
    width: 20, height: 10, pixelWidth: 40, pixelHeight: 20, pageScaleFactor: 2, timestamp: 1.5,
  });
  assert.equal(jpeg.buffer, wire.buffer);
  assert.deepEqual(Buffer.from(jpeg), Buffer.from("ffd8ffd9", "hex"));
  assert.deepEqual(Buffer.from(encodeBrowserBinaryFrame({ ...metadata, jpeg })), wire);
});

test("Browser SDK 拒绝截断的帧与不符合协议的元数据", () => {
  assert.throws(() => decodeBrowserBinaryFrame(wire.subarray(0, 3)), /元数据头/);
  assert.throws(() => decodeBrowserBinaryFrame(wire.subarray(0, -4)), /JPEG/);
  assert.throws(() => decodeBrowserBinaryFrame(Buffer.from("000000ff7b7dff", "hex")), /长度/);
  assert.throws(() => decodeBrowserBinaryFrame(Buffer.from("000000027b7dff", "hex")), /帧协议/);
});
