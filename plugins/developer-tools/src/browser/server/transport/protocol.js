import {
  encodeBrowserServerMessage,
  normalizeBrowserClientMessage,
} from "@boxteam/plugin-sdk/browser-protocol";
import { parseJsonInput } from "@boxteam/plugin-sdk/http";
import { createRuntimeLogger } from "@boxteam/plugin-sdk/logging";
import { browserStreamQuality } from "./browserStreamQuality.js";

const logger = createRuntimeLogger("browser", "browser.protocol");

function rejectUnknownValue(label, value) {
  const error = new Error(label);
  try {
    logger.error("Browser WebSocket 字段拒绝", { stage: "websocket_validate", field: label, value });
  } catch (cause) {
    // 日志次错保留在原拒绝的 cause，不把 sink 位置送入 WebSocket 回执。
    error.cause = cause;
  }
  throw error;
}

export const CLIENT_MESSAGE_TYPES = new Set([
  "attach",
  "detach",
  "pointer",
  "key",
  "paste",
  "command",
  "viewport",
  "viewportPresentation",
  "deviceProfile",
  "deviceSettings",
  "saveDevicePreset",
  "debugSnapshot",
  "captureScreenshot",
  "inspectElement",
  "selectElement",
  "handleDialog",
  "selectFiles",
  "readClipboard",
  "frameAck",
  "frameSubscription",
]);

export const SERVER_MESSAGE_TYPES = new Set([
  "attached",
  "detached",
  "frame",
  "state",
  "commandResult",
  "elementHovered",
  "elementSelected",
  "operationAck",
  "clipboardText",
  "participantPointer",
  "debugSnapshot",
  "screenshotResult",
  "error",
]);

const POINTER_ACTIONS = new Set(["move", "down", "up", "wheel"]);
const POINTER_BUTTONS = new Set(["none", "left", "middle", "right"]);
const KEY_ACTIONS = new Set(["down", "up"]);
const COMMAND_NAMES = new Set([
  "goto",
  "back",
  "forward",
  "reload",
  "stop",
  "newPage",
  "activatePage",
  "closePage",
  "find",
  "clearNetwork",
]);

function assertPlainObject(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("WebSocket 消息必须是 JSON object");
  }
}

function assertBrowserId(message) {
  if (typeof message.browserId !== "string" || !message.browserId.trim()) {
    throw new Error("browserId 不能为空");
  }
}

function assertFiniteNumber(value, fieldName) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new Error(`${fieldName} 必须是有限数字`);
  }
}

function assertPositiveInteger(value, fieldName) {
  if (!Number.isInteger(value) || value <= 0) {
    throw new Error(`${fieldName} 必须是正整数`);
  }
}

function assertOptionalNonNegativeNumber(value, fieldName) {
  if (value === undefined) {
    return;
  }
  assertFiniteNumber(value, fieldName);
  if (value < 0) {
    throw new Error(`${fieldName} 不能为负数`);
  }
}

function validateDeviceSettings(settings) {
  assertPlainObject(settings);
  if (settings.profileId !== undefined
    && (typeof settings.profileId !== "string" || !settings.profileId.trim())) {
    throw new Error("deviceSettings.profileId 不能为空");
  }
  if (settings.orientation !== undefined
    && !["portrait", "landscape"].includes(settings.orientation)) {
    rejectUnknownValue("未知浏览器设备方向", settings.orientation);
  }
  for (const fieldName of ["width", "height"]) {
    if (settings[fieldName] === undefined) continue;
    assertPositiveInteger(settings[fieldName], `deviceSettings.${fieldName}`);
    if (settings[fieldName] > 4096) {
      throw new Error(`deviceSettings.${fieldName} 不能超过 4096`);
    }
  }
  if (settings.deviceScaleFactor !== undefined && settings.deviceScaleFactor !== null) {
    assertFiniteNumber(settings.deviceScaleFactor, "deviceSettings.deviceScaleFactor");
    if (settings.deviceScaleFactor < 0.1 || settings.deviceScaleFactor > 8) {
      throw new Error("deviceSettings.deviceScaleFactor 必须在 0.1 到 8 之间");
    }
  }
  if (settings.userAgent !== undefined && settings.userAgent !== null
    && (typeof settings.userAgent !== "string" || settings.userAgent.length > 2000)) {
    throw new Error("deviceSettings.userAgent 必须是长度不超过 2000 的字符串");
  }
  if (settings.touchSimulation !== undefined && settings.touchSimulation !== null
    && typeof settings.touchSimulation !== "boolean") {
    throw new Error("deviceSettings.touchSimulation 必须是 boolean");
  }
  if (settings.networkProfileId !== undefined
    && (typeof settings.networkProfileId !== "string" || !settings.networkProfileId.trim())) {
    throw new Error("deviceSettings.networkProfileId 不能为空");
  }
  if (settings.reset === true && Object.keys(settings).length > 1) {
    throw new Error("deviceSettings.reset 不能和其他设置同时使用");
  }
}

function validateModifiers(modifiers) {
  if (modifiers === undefined) {
    return { alt: false, ctrl: false, meta: false, shift: false };
  }
  assertPlainObject(modifiers);
  return {
    alt: modifiers.alt === true,
    ctrl: modifiers.ctrl === true,
    meta: modifiers.meta === true,
    shift: modifiers.shift === true,
  };
}

function validatePointerMessage(message) {
  if (!POINTER_ACTIONS.has(message.action)) {
    rejectUnknownValue("未知 pointer action", message.action);
  }
  assertFiniteNumber(message.x, "x");
  assertFiniteNumber(message.y, "y");
  if (message.x < 0 || message.y < 0) {
    throw new Error("x/y 不能为负数");
  }
  const button = message.button ?? "none";
  if (!POINTER_BUTTONS.has(button)) {
    rejectUnknownValue("未知 pointer button", button);
  }
  if (message.action === "wheel") {
    assertFiniteNumber(message.deltaX, "deltaX");
    assertFiniteNumber(message.deltaY, "deltaY");
  }
  if (message.buttons !== undefined && (!Number.isInteger(message.buttons) || message.buttons < 0 || message.buttons > 31)) {
    throw new Error("buttons 必须是 0 到 31 的整数");
  }
  if (message.clickCount !== undefined
    && (!Number.isInteger(message.clickCount) || message.clickCount < 1 || message.clickCount > 3)) {
    throw new Error("clickCount 必须是 1 到 3 的整数");
  }
  message.buttons = message.buttons ?? 0;
  message.button = button;
  message.modifiers = validateModifiers(message.modifiers);
}

function validateKeyMessage(message) {
  if (!KEY_ACTIONS.has(message.action)) {
    rejectUnknownValue("未知 key action", message.action);
  }
  if (typeof message.key !== "string" || message.key.length === 0) {
    throw new Error("key 不能为空");
  }
  if (typeof message.code !== "string" || !message.code.trim()) {
    throw new Error("code 不能为空");
  }
  if (message.text !== undefined && typeof message.text !== "string") {
    throw new Error("text 必须是字符串");
  }
  message.repeat = message.repeat === true;
  message.modifiers = validateModifiers(message.modifiers);
}

function validateFileSelectionMessage(message) {
  if (!Array.isArray(message.files) || message.files.length > 20) {
    throw new Error("files 必须是最多包含 20 个文件的数组");
  }
  let encodedBytes = 0;
  for (const file of message.files) {
    assertPlainObject(file);
    if (typeof file.name !== "string" || !file.name || /[\\/]/.test(file.name)) {
      throw new Error("文件名不能为空且不能包含路径分隔符");
    }
    if (typeof file.mimeType !== "string") {
      throw new Error("mimeType 必须是字符串");
    }
    if (typeof file.data !== "string" || !/^[A-Za-z0-9+/]*={0,2}$/.test(file.data)) {
      throw new Error("文件 data 必须是 base64 字符串");
    }
    encodedBytes += file.data.length;
  }
  if (encodedBytes > 35_000_000) {
    throw new Error("单次文件选择总大小不能超过 25 MiB");
  }
}

export function parseClientMessage(raw) {
  const text = Buffer.isBuffer(raw) ? raw.toString("utf8") : String(raw);
  const message = parseJsonInput(text, { logger, transport: "WebSocket", stage: "websocket_json" });
  assertPlainObject(message);
  if (typeof message.type !== "string" || !CLIENT_MESSAGE_TYPES.has(message.type)) {
    rejectUnknownValue("未知消息类型", message.type);
  }
  if (message.type !== "detach") {
    assertBrowserId(message);
  }
  if (message.type === "frameSubscription" && typeof message.enabled !== "boolean") {
    throw new Error("frameSubscription.enabled 必须是 boolean");
  }
  if (message.type === "attach" && (typeof message.grantToken !== "string" || !message.grantToken)) {
    throw new Error("Browser attach 缺少一次传输授权");
  }
  if (message.type === "attach" && message.participantId !== undefined) {
    if (typeof message.participantId !== "string" || !/^user_[a-zA-Z0-9_-]{8,80}$/.test(message.participantId)) {
      throw new Error("participantId 格式非法");
    }
  }
  if (message.clientOperationId !== undefined
    && (typeof message.clientOperationId !== "string" || message.clientOperationId.length > 120)) {
    throw new Error("clientOperationId 格式非法");
  }
  if (message.type === "pointer") {
    validatePointerMessage(message);
  }
  if (message.type === "key") {
    validateKeyMessage(message);
  }
  if (message.type === "paste" && typeof message.text !== "string") {
    throw new Error("paste.text 必须是字符串");
  }
  if (message.type === "handleDialog") {
    if (typeof message.accept !== "boolean") {
      throw new Error("handleDialog.accept 必须是 boolean");
    }
    if (message.promptText !== undefined && typeof message.promptText !== "string") {
      throw new Error("handleDialog.promptText 必须是字符串");
    }
  }
  if (message.type === "selectFiles") {
    validateFileSelectionMessage(message);
  }
  if (message.type === "viewport") {
    assertPositiveInteger(message.width, "width");
    assertPositiveInteger(message.height, "height");
    if (message.width > 4096 || message.height > 4096) {
      throw new Error(`viewport 过大: ${message.width}x${message.height}`);
    }
  }
  if (message.type === "viewportPresentation") {
    if (message.action === "quality") {
      browserStreamQuality(message.quality);
    } else if (["initialize", "follow", "resize"].includes(message.action)) {
      assertPositiveInteger(message.width, "width");
      assertPositiveInteger(message.height, "height");
      if (message.width > 4096 || message.height > 4096) throw new Error("浏览器视口最大为 4096 × 4096");
    } else if (message.action !== "fixed") {
      throw new Error("未知浏览器视口操作");
    }
  }
  if (message.type === "deviceProfile") {
    if (typeof message.profileId !== "string" || !message.profileId.trim()) {
      throw new Error("deviceProfile.profileId 不能为空");
    }
    if (message.orientation !== undefined
      && !["portrait", "landscape"].includes(message.orientation)) {
      rejectUnknownValue("未知浏览器设备方向", message.orientation);
    }
  }
  if (message.type === "deviceSettings") {
    validateDeviceSettings(message.settings || {});
  }
  if (message.type === "saveDevicePreset") {
    if (typeof message.name !== "string" || !message.name.trim() || message.name.length > 80) {
      throw new Error("saveDevicePreset.name 必须是 1 到 80 个字符");
    }
  }
  if (message.type === "debugSnapshot" && message.panel !== undefined
    && !["elements", "console", "network", "all"].includes(message.panel)) {
    rejectUnknownValue("未知 debugSnapshot.panel", message.panel);
  }
  if (message.type === "captureScreenshot") {
    assertPositiveInteger(message.frameId, "frameId");
    if (typeof message.pageId !== "string" || !message.pageId) throw new Error("截图缺少可见页面");
  }
  if (message.type === "frameAck") {
    if (message.displayed !== undefined && typeof message.displayed !== "boolean") {
      throw new Error("frameAck.displayed 必须是 boolean");
    }
    assertPositiveInteger(message.frameId, "frameId");
    assertOptionalNonNegativeNumber(message.decodeMs, "decodeMs");
    assertOptionalNonNegativeNumber(message.drawMs, "drawMs");
  }
  if (message.type === "inspectElement" || message.type === "selectElement") {
    assertFiniteNumber(message.x, "x");
    assertFiniteNumber(message.y, "y");
    if (message.x < 0 || message.y < 0) {
      throw new Error("x/y 不能为负数");
    }
    if (message.type === "selectElement" && message.mode !== undefined
      && !["basic", "rich"].includes(message.mode)) {
      rejectUnknownValue("未知元素选择模式", message.mode);
    }
  }
  if (message.type === "command") {
    if (!COMMAND_NAMES.has(message.name)) {
      rejectUnknownValue("未知 command name", message.name);
    }
    if (message.name === "goto" && (typeof message.url !== "string" || !message.url.trim())) {
      throw new Error("goto command 必须提供 url");
    }
    if (["activatePage", "closePage"].includes(message.name)
      && (typeof message.pageId !== "string" || !message.pageId)) {
      throw new Error(`${message.name} command 必须提供 pageId`);
    }
    if (message.name === "find" && (typeof message.query !== "string" || !message.query)) {
      throw new Error("find command 必须提供 query");
    }
  }
  return normalizeBrowserClientMessage(message);
}

export function encodeServerMessage(message) {
  assertPlainObject(message);
  if (typeof message.type !== "string" || !SERVER_MESSAGE_TYPES.has(message.type)) {
    throw new Error(`非法服务端消息类型: ${message.type}`);
  }
  return encodeBrowserServerMessage(message);
}

const encodedFrames = new WeakMap();

/** 帧发布后不再修改；同一帧对象跨连接复用已编码封包。 */
export function encodeBinaryFrame(frame) {
  const cached = encodedFrames.get(frame);
  if (cached) return cached;
  const metadata = JSON.stringify({
    type: "frame",
    frameId: frame.frameId,
    browserId: frame.browserId,
    pageId: frame.pageId,
    documentRevision: frame.documentRevision,
    width: frame.width,
    height: frame.height,
    pixelWidth: frame.pixelWidth || frame.width,
    pixelHeight: frame.pixelHeight || frame.height,
    pageScaleFactor: frame.pageScaleFactor,
    timestamp: frame.timestamp,
  });
  const metadataByteLength = Buffer.byteLength(metadata, "utf8");
  const jpegOffset = 4 + metadataByteLength;
  const encoded = Buffer.allocUnsafe(jpegOffset + frame.jpeg.byteLength);
  encoded.writeUInt32BE(metadataByteLength, 0);
  encoded.write(metadata, 4, metadataByteLength, "utf8");
  encoded.set(frame.jpeg, jpegOffset);
  encodedFrames.set(frame, encoded);
  return encoded;
}
