import { describe, expect, test } from "bun:test";

import {
  SESSION_STREAM_MAX_RECONNECT_ATTEMPTS,
  sessionStreamReconnectDelay,
} from "./sessionEventStreamPolicy";

describe("会话事件流策略", () => {
  test("重连使用带抖动的指数退避并限制最大等待", () => {
    expect(sessionStreamReconnectDelay(0, 0.5)).toBe(1_000);
    expect(sessionStreamReconnectDelay(3, 0.5)).toBe(8_000);
    expect(sessionStreamReconnectDelay(20, 1)).toBe(30_000);
    expect(sessionStreamReconnectDelay(0, 0)).toBe(800);
    expect(sessionStreamReconnectDelay(0, 1)).toBe(1_200);
  });

  test("拒绝无效重连次数", () => {
    expect(() => sessionStreamReconnectDelay(-1, 0.5)).toThrow(
      "事件流重连次数无效",
    );
    expect(() => sessionStreamReconnectDelay(1.5, 0.5)).toThrow(
      "事件流重连次数无效",
    );
  });

  test("轮询频率保持低开销，重连上限保持有界", () => {
    expect(SESSION_STREAM_MAX_RECONNECT_ATTEMPTS).toBe(6);
  });
});
