import { create, toJson, type JsonObject } from "@bufbuild/protobuf";
import {
  BrowserClientMessageSchema,
  type BrowserClientMessage,
} from "@backyard/plugin-sdk/generated/backyard/browser/v1/browser_input_pb.js";
import {
  BrowserServerMessageSchema,
} from "@backyard/plugin-sdk/generated/backyard/browser/v1/browser_page_pb.js";

function assertPlainObject(value: unknown, label: string): asserts value is Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(`${label} 必须是 JSON object`);
  }
}

function normalizeJsonSerializableValue(value: Record<string, unknown>): JsonObject {
  const serialized = JSON.stringify(value);
  if (serialized === undefined) {
    throw new Error("Browser 协议消息无法转换为 JSON");
  }
  return JSON.parse(serialized);
}

function clientProtoFromJson(message: JsonObject): BrowserClientMessage {
  if (message.type === "attach") {
    const value = { browserId: message.browserId as string, grantToken: message.grantToken as string,
      participantId: message.participantId as string | undefined };
    return create(BrowserClientMessageSchema, {
      payload: { case: "attach", value },
    });
  }
  if (message.type === "detach") {
    const value = { browserId: message.browserId as string | undefined };
    return create(BrowserClientMessageSchema, {
      payload: { case: "detach", value },
    });
  }
  if (message.type === "viewport") {
    return create(BrowserClientMessageSchema, {
      payload: {
        case: "viewport",
        value: { width: message.width as number, height: message.height as number },
      },
    });
  }
  const { type, ...payload } = message;
  return create(BrowserClientMessageSchema, {
    payload: { case: "json", value: { type: type as string, payload } },
  });
}

function clientMessageFromProto(message: BrowserClientMessage) {
  const protobufJson = toJson(BrowserClientMessageSchema, message) as Record<string, JsonObject>;
  const messageOneofCase = Object.keys(protobufJson)[0];
  if (!messageOneofCase) {
    throw new Error("Browser WebSocket 消息缺少 payload");
  }
  if (messageOneofCase === "json") {
    const { type, payload } = protobufJson.json as { type: string; payload: JsonObject };
    return { type, ...payload };
  }
  return { type: messageOneofCase, ...protobufJson[messageOneofCase] };
}

/** 将已解析的消息投影到schema合同；原始文本解析与业务输入校验归传输入口。 */
export function normalizeBrowserClientMessage(message: unknown) {
  assertPlainObject(message, "Browser WebSocket 消息");
  if (typeof message.type !== "string" || !message.type) {
    throw new Error(`Browser WebSocket 消息缺少 type: ${message.type}`);
  }
  return clientMessageFromProto(
    clientProtoFromJson(normalizeJsonSerializableValue(message)),
  );
}

export function encodeBrowserClientMessage(message: unknown) {
  assertPlainObject(message, "Browser 客户端消息");
  const normalizedMessage = normalizeJsonSerializableValue(message);
  return JSON.stringify(
    clientMessageFromProto(clientProtoFromJson(normalizedMessage)),
  );
}

export function encodeBrowserServerMessage(message: unknown) {
  assertPlainObject(message, "Browser 服务端消息");
  if (typeof message.type !== "string" || !message.type) {
    throw new Error(`Browser 服务端消息缺少 type: ${message.type}`);
  }
  const normalizedMessage = normalizeJsonSerializableValue(message);
  const { type, ...payload } = normalizedMessage;
  const proto = create(BrowserServerMessageSchema, {
    payload: {
      case: "json",
      value: {
        type: type as string,
        payload,
      },
    },
  });
  const protobufJson = toJson(BrowserServerMessageSchema, proto) as { json: { type: string; payload: JsonObject } };
  return JSON.stringify({
    type: protobufJson.json.type,
    ...protobufJson.json.payload,
  });
}

type BrowserFrameMetadata = {
  type: "frame";
  frameId: number;
  browserId: string;
  pageId: string;
  documentRevision: number;
  width: number;
  height: number;
  pixelWidth: number;
  pixelHeight: number;
  pageScaleFactor?: number;
  timestamp?: number;
};

type BrowserFrameInput = Omit<BrowserFrameMetadata, "type" | "pixelWidth" | "pixelHeight"> & {
  jpeg: Uint8Array;
  pixelWidth?: number;
  pixelHeight?: number;
};

const frameTextEncoder = new TextEncoder();
const frameTextDecoder = new TextDecoder("utf-8", { fatal: true });

export function encodeBrowserBinaryFrame(frame: BrowserFrameInput): Uint8Array<ArrayBuffer> {
  const metadata = frameTextEncoder.encode(JSON.stringify({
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
  } satisfies BrowserFrameMetadata));
  const encoded = new Uint8Array(4 + metadata.length + frame.jpeg.byteLength);
  new DataView(encoded.buffer).setUint32(0, metadata.length);
  encoded.set(metadata, 4);
  encoded.set(frame.jpeg, 4 + metadata.length);
  return encoded;
}

export function decodeBrowserBinaryFrame<T extends ArrayBufferLike>(
  bytes: Uint8Array<T>,
): BrowserFrameMetadata & { jpeg: Uint8Array<T> } {
  if (bytes.byteLength < 4) throw new Error("浏览器二进制画面缺少元数据头");
  const metadataLength = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(0);
  const imageOffset = 4 + metadataLength;
  if (metadataLength === 0 || imageOffset >= bytes.length) {
    throw new Error("浏览器二进制画面元数据长度非法或缺少 JPEG");
  }
  const metadata: unknown = JSON.parse(frameTextDecoder.decode(bytes.subarray(4, imageOffset)));
  assertPlainObject(metadata, "浏览器二进制画面元数据");
  if (metadata.type !== "frame" || typeof metadata.browserId !== "string" || typeof metadata.pageId !== "string"
    || ![metadata.frameId, metadata.documentRevision, metadata.width, metadata.height,
      metadata.pixelWidth, metadata.pixelHeight].every(Number.isSafeInteger)) {
    throw new Error("浏览器二进制画面元数据不符合帧协议");
  }
  return { ...metadata as BrowserFrameMetadata, jpeg: bytes.subarray(imageOffset) };
}
