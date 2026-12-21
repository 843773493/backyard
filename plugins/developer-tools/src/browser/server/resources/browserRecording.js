import { withTimeout } from "../browserRuntime.js";

const ENCODER_URL = "https://backyard-recorder.invalid/";
const FRAME_INTERVAL_MS = 80;
const ENCODE_TIMEOUT_MS = 4_000;
// WebM 元数据头、轨道及最终索引的固定余量；每个包另计块头/索引开销，写入再硬校验。
const HEADER_RESERVE = 64 * 1024;
const PACKET_RESERVE = 256;

async function initializeEncoder({ width, height }) {
  const canvas = new OffscreenCanvas(width, height);
  const canvasContext = canvas.getContext("2d", { alpha: false });
  const config = {
    codec: "vp09.00.10.08", width, height, bitrate: 1_400_000,
    framerate: 1000 / 80, latencyMode: "realtime", hardwareAcceleration: "prefer-software",
  };
  if (!(await VideoEncoder.isConfigSupported(config)).supported) {
    throw new Error("发行 Chromium 不支持 VP9 编码");
  }
  let output;
  let failure;
  const encoder = new VideoEncoder({
    error: error => { failure = error; },
    output: (chunk, metadata) => {
      const bytes = new Uint8Array(chunk.byteLength);
      chunk.copyTo(bytes);
      output = { data: bytes.toBase64(), type: chunk.type, decoderConfig: metadata?.decoderConfig };
    },
  });
  encoder.configure(config);
  window.encodeDisplayFrame = async ({ jpeg, timestamp, keyFrame }) => {
    const bitmap = await createImageBitmap(new Blob([Uint8Array.from(atob(jpeg), char => char.charCodeAt(0))], { type: "image/jpeg" }));
    canvasContext.fillRect(0, 0, width, height);
    const scale = Math.min(width / bitmap.width, height / bitmap.height);
    canvasContext.drawImage(bitmap, (width - bitmap.width * scale) / 2, (height - bitmap.height * scale) / 2,
      bitmap.width * scale, bitmap.height * scale);
    bitmap.close();
    const frame = new VideoFrame(canvas, { timestamp });
    try {
      output = undefined;
      encoder.encode(frame, { keyFrame });
      await encoder.flush();
      if (failure || !output) throw failure ?? new Error("VP9 未产生帧");
      return output;
    } finally {
      frame.close();
    }
  };
}

/** 一次录制只消费所属 Page 的现有帧，最多一个在编码和一个待替换帧。 */
export class BrowserRecording {
  constructor({ pool, store, pageId, width, height, maxBytes, onStop }) {
    this.pool = pool;
    this.store = store;
    this.pageId = pageId;
    this.width = Math.max(2, width - width % 2);
    this.height = Math.max(2, height - height % 2);
    this.maxBytes = maxBytes;
    this.onStop = onStop;
    this.phase = "starting";
    this.estimatedBytes = HEADER_RESERVE;
    this.bytes = 0;
    this.frames = 0;
    this.droppedFrames = 0;
    this.activeMs = 0;
    this.lastKeySecond = -Infinity;
    this.lastOfferedAt = -Infinity;
  }

  start() {
    this.initialization = this.initialize();
    return this.initialization;
  }

  async initialize() {
    const media = await import("mediabunny");
    this.media = media;
    this.target = await this.store.openCapture(".webm");
    const target = new media.StreamTarget(new WritableStream({
      write: async ({ data, position }) => {
        const end = position + data.byteLength;
        if (end > this.maxBytes) throw new Error("WebM 容器超过录制字节上限");
        for (let offset = 0; offset < data.byteLength;) {
          const { bytesWritten } = await this.target.file.write(data, offset, data.byteLength - offset, position + offset);
          if (!bytesWritten) throw new Error("WebM 文件写入没有进展");
          offset += bytesWritten;
        }
        this.bytes = Math.max(end, this.bytes);
      },
    }), { chunked: true, chunkSize: 256 * 1024 });
    this.output = new media.Output({ format: new media.WebMOutputFormat(), target });
    this.source = new media.EncodedVideoPacketSource("vp9");
    this.output.addVideoTrack(this.source);
    await this.output.start();
    ({ context: this.context } = await this.pool.acquireContext({ serviceWorkers: "block" }));
    await this.context.route("**/*", route => route.request().url() === ENCODER_URL
      ? route.fulfill({ status: 200, contentType: "text/html", body: "<!doctype html><title>Recorder</title>" })
      : route.abort());
    this.encoderPage = await this.context.newPage();
    await this.encoderPage.goto(ENCODER_URL, { timeout: ENCODE_TIMEOUT_MS });
    await withTimeout(this.encoderPage.evaluate(initializeEncoder, { width: this.width, height: this.height }),
      ENCODE_TIMEOUT_MS, "初始化浏览器录制编码器");
    if (this.phase === "starting") this.resume();
  }

  snapshot() {
    return { phase: this.phase, maxBytes: this.maxBytes, ...(this.result && { capture: this.result }),
      ...(this.failure && { message: this.failure.message }) };
  }

  resume() {
    this.phase = "recording";
    this.resumedAt = performance.now();
    this.lastOfferedAt = -Infinity;
  }

  pause() {
    if (this.phase !== "recording") return;
    this.activeMs += performance.now() - this.resumedAt;
    this.phase = "paused";
    this.pending = undefined;
  }

  offer(frame) {
    if (this.phase !== "recording" || frame.pageId !== this.pageId) return;
    const now = performance.now();
    if (now - this.lastOfferedAt < FRAME_INTERVAL_MS) { this.droppedFrames++; return; }
    this.lastOfferedAt = now;
    if (this.pending) this.droppedFrames++;
    this.pending = { frame, timestamp: this.activeMs + now - this.resumedAt };
    this.pump();
  }

  pump() {
    if (this.encoding) return;
    this.encoding = this.encodeQueuedFrames().then(reason => ({ reason }), failure => ({ failure }))
      .then(outcome => {
        this.encoding = undefined;
        if (outcome.failure || outcome.reason) this.onStop(outcome);
        else if (this.pending) this.pump();
        return outcome;
      });
  }

  async encodeQueuedFrames() {
    while (this.pending && this.phase === "recording") {
      const { frame, timestamp } = this.pending;
      this.pending = undefined;
      const seconds = timestamp / 1000;
      const keyFrame = seconds - this.lastKeySecond >= 2;
      const packet = await withTimeout(this.encoderPage.evaluate(input => window.encodeDisplayFrame(input), {
        jpeg: frame.jpeg.toString("base64"), timestamp: Math.round(timestamp * 1000), keyFrame,
      }), ENCODE_TIMEOUT_MS, "录制帧编码");
      if (packet.type === "key") this.lastKeySecond = seconds;
      const data = Buffer.from(packet.data, "base64");
      if (this.estimatedBytes + data.byteLength + PACKET_RESERVE > this.maxBytes) return "limit";
      this.estimatedBytes += data.byteLength + PACKET_RESERVE;
      if (this.packet) await this.writePacket(seconds);
      this.packet = { ...packet, data, seconds };
    }
  }

  async writePacket(end) {
    const { data, type, seconds, decoderConfig } = this.packet;
    await this.source.add(new this.media.EncodedPacket(data, type, seconds, Math.max(0.001, end - seconds)),
      decoderConfig ? { decoderConfig } : undefined);
    this.frames++;
    this.packet = undefined;
  }

  stop({ reason = "stopped", failure } = {}) {
    this.pause();
    this.phase = "finishing";
    return this.finalize(reason, failure);
  }

  async finalize(reason, failure) {
    try {
      // 运行时在异步获取编码器时仍可能释放；先结算启动，不能遗留临时文件或 Context。
      await this.initialization;
      const outcome = await this.encoding;
      if (failure || outcome?.failure) throw failure || outcome.failure;
      if (!this.packet) throw new Error("尚未取得可录制的浏览器画面");
      await this.writePacket(Math.max(this.activeMs / 1000, this.packet.seconds + FRAME_INTERVAL_MS / 1000));
      await this.output.finalize();
      await this.releaseEncoder();
      await this.target.publish();
      this.result = {
        id: this.target.id, uri: this.target.uri, bytes: this.bytes, mediaType: "video/webm",
        frames: this.frames, droppedFrames: this.droppedFrames, reason: outcome?.reason ?? reason,
      };
      this.phase = "saved";
    } catch (error) {
      this.failure = error;
      this.phase = "failed";
      const outputCleanup = this.output && !["finalized", "canceled"].includes(this.output.state)
        ? this.output.cancel() : undefined;
      const cleanup = await Promise.allSettled([outputCleanup, this.releaseEncoder()]);
      // 必须等容器写入停止，再关句柄及清理私有文件。
      cleanup.push(...await Promise.allSettled([this.target?.discard()]));
      for (const result of cleanup) {
        if (result.status === "rejected") this.failure = new AggregateError([this.failure, result.reason], this.failure.message);
      }
      throw this.failure;
    }
  }

  async releaseEncoder() {
    if (this.context) {
      await this.pool.releaseContext(this.context);
      this.context = undefined;
    }
  }
}
