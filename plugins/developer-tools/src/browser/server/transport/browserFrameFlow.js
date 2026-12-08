const DEFAULT_ACK_TIMEOUT_MS = 1_500;
const DEFAULT_BUFFER_RETRY_MS = 8;
const DEFAULT_MAX_BUFFERED_BYTES = 128 * 1024;

/**
 * 单连接画面发送与确认。now 是同一单调时钟的毫秒读数，默认 performance.now；
 * 只计算发送至 ACK 的差值，不是 Unix 时间，不与 CDP 的帧时间戳比较。
 */
export class BrowserFrameFlow {
  constructor({
    socket,
    encodeFrame,
    isOpen = () => socket.readyState === 1,
    ackTimeoutMs = DEFAULT_ACK_TIMEOUT_MS,
    bufferRetryMs = DEFAULT_BUFFER_RETRY_MS,
    maxBufferedBytes = DEFAULT_MAX_BUFFERED_BYTES,
    now = () => performance.now(),
    schedule = (callback, delay) => setTimeout(callback, delay),
    cancel = (timer) => clearTimeout(timer),
  }) {
    this.socket = socket;
    this.encodeFrame = encodeFrame;
    this.isOpen = isOpen;
    this.ackTimeoutMs = ackTimeoutMs;
    this.bufferRetryMs = bufferRetryMs;
    this.maxBufferedBytes = maxBufferedBytes;
    this.now = now;
    this.schedule = schedule;
    this.cancel = cancel;
    this.awaitingFrame = null;
    this.displayedFrame = null;
    this.pendingFrame = null;
    this.ackTimer = null;
    this.bufferRetryTimer = null;
    this.lastSentBytes = 0;
    this.lastSentAt = -Infinity;
    this.closed = false;
    this.framesSent = 0;
    this.framesSuperseded = 0;
    this.ackTimeouts = 0;
    this.lastAckRttMs = null;
    this.maxAckRttMs = 0;
    this.lastClientDecodeMs = null;
    this.lastClientDrawMs = null;
  }

  offer(frame) {
    if (this.closed || !this.isOpen()) {
      return false;
    }
    if (this.pendingFrame !== null) {
      this.framesSuperseded += 1;
    }
    // 先替换唯一待发帧，再统一发送，避免积压解除时绕过旧待发帧。
    this.pendingFrame = frame;
    this.flushLatest();
    return true;
  }

  acknowledge(frameId, metrics = {}) {
    if (this.closed || !this.awaitingFrame || frameId !== this.awaitingFrame.frameId) {
      return false;
    }
    this.clearAckTimer();
    if (metrics.displayed === true) this.displayedFrame = this.awaitingFrame;
    this.awaitingFrame = null;
    this.lastAckRttMs = Math.max(0, this.now() - this.lastSentAt);
    this.maxAckRttMs = Math.max(this.maxAckRttMs, this.lastAckRttMs);
    this.lastClientDecodeMs = finiteNonNegative(metrics.decodeMs);
    this.lastClientDrawMs = finiteNonNegative(metrics.drawMs);
    this.flushLatest();
    return true;
  }

  /**
   * ACK RTT 从 WebSocket.send 返回后计到 ACK 到达，包括传输、客户端处理与排队，
   * 不能当作纯网络 RTT；decode/draw 是客户端 performance.now 差值上报，
   * draw 只计 drawImage 调用，不证明像素已显示，丢弃的帧也可能被确认。
   */
  snapshot() {
    return {
      awaiting_frame_id: this.awaitingFrame?.frameId ?? null,
      has_pending_frame: this.pendingFrame !== null,
      frames_sent: this.framesSent,
      frames_superseded: this.framesSuperseded,
      ack_timeouts: this.ackTimeouts,
      last_ack_rtt_ms: this.lastAckRttMs,
      max_ack_rtt_ms: this.maxAckRttMs,
      last_client_decode_ms: this.lastClientDecodeMs,
      last_client_draw_ms: this.lastClientDrawMs,
    };
  }

  acknowledgedFrame(frameId) {
    return this.displayedFrame?.frameId === frameId ? this.displayedFrame : null;
  }

  discardPending() {
    this.awaitingFrame = null;
    this.displayedFrame = null;
    this.pendingFrame = null;
    this.lastSentBytes = 0;
    this.lastSentAt = -Infinity;
    this.clearAckTimer();
    if (this.bufferRetryTimer !== null) {
      this.cancel(this.bufferRetryTimer);
      this.bufferRetryTimer = null;
    }
  }

  reset() {
    this.discardPending();
    this.framesSent = 0;
    this.framesSuperseded = 0;
    this.ackTimeouts = 0;
    this.lastAckRttMs = null;
    this.maxAckRttMs = 0;
    this.lastClientDecodeMs = null;
    this.lastClientDrawMs = null;
  }

  close() {
    this.reset();
    this.closed = true;
  }

  transmit(frame) {
    const encoded = this.encodeFrame(frame);
    this.socket.send(encoded, { binary: true });
    this.lastSentBytes = encoded.byteLength;
    this.lastSentAt = this.now();
    this.framesSent += 1;
    this.awaitingFrame = frame;
    this.ackTimer = this.schedule(() => {
      this.ackTimer = null;
      if (!this.awaitingFrame || this.closed) {
        return;
      }
      this.ackTimeouts += 1;
      this.awaitingFrame = null;
      this.flushLatest();
    }, this.ackTimeoutMs);
    this.ackTimer?.unref?.();
  }

  flushLatest() {
    if (this.closed || this.awaitingFrame || this.pendingFrame === null) {
      return;
    }
    if (!this.isOpen()) {
      this.pendingFrame = null;
      return;
    }
    const delivery = this.pendingFrame.delivery;
    // CDP 保留唯一重绘；在现有待发槽中合并高频帧，并保证最后一帧仍会发出。
    const paceRemaining = delivery ? this.lastSentAt + Math.max(
      delivery.intervalMs, this.lastSentBytes * 1000 / delivery.bytesPerSecond,
    ) - this.now() : 0;
    const retryDelay = Math.max(paceRemaining, this.socket.bufferedAmount > this.maxBufferedBytes ? this.bufferRetryMs : 0);
    if (retryDelay > 0) {
      this.scheduleBufferRetry(Math.ceil(retryDelay));
      return;
    }
    const frame = this.pendingFrame;
    this.pendingFrame = null;
    this.transmit(frame);
  }

  scheduleBufferRetry(delay) {
    if (this.bufferRetryTimer !== null || this.closed) {
      return;
    }
    this.bufferRetryTimer = this.schedule(() => {
      this.bufferRetryTimer = null;
      this.flushLatest();
    }, delay);
    this.bufferRetryTimer?.unref?.();
  }

  clearAckTimer() {
    if (this.ackTimer !== null) {
      this.cancel(this.ackTimer);
      this.ackTimer = null;
    }
  }
}

function finiteNonNegative(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : null;
}
