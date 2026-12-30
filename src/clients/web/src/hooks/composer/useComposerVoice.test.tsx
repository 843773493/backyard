import React from "react";
import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
import { apiErrorResponse, apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment,
  TEST_GATEWAY_WORKSPACE_KEY } from "../../tests/fixtures/session/gatewayEnvironment";
import { useComposerVoice, type VoiceEditor } from "./useComposerVoice";
import { VoiceStatus } from "../../components/composer/ComposerVoice";
import { t } from "../../../../shared/core/i18n/index.js";
import { captureVoice, connectVoice, recordVoice } from "./voiceMedia";

useRealtimeSocket();
const saved = new Map<string, PropertyDescriptor | undefined>();
function replace(name: string, value: unknown) {
  saved.set(name, Object.getOwnPropertyDescriptor(globalThis, name));
  Object.defineProperty(globalThis, name, { configurable: true, value });
}
let renderer: ReactTestRenderer | undefined;
afterEach(() => {
  act(() => renderer?.unmount());
  renderer = undefined;
  for (const [key, initial] of saved) {
    if (initial) Object.defineProperty(globalThis, key, initial);
    else Reflect.deleteProperty(globalThis, key);
  }
  saved.clear();
  restoreGatewayTestEnvironment();
});

test.each(["/api/v1/config", "/api/v1/config/events/stream"])("后台语音观察失败只记录诊断，不显示配置提示 %s", async path => {
  const diagnostic = Promise.withResolvers<string>();
  const recovered = Promise.withResolvers<void>();
  let requests = 0, denied = true;
  installGatewayFetch(request => {
    if (request.path.startsWith("/api/v1/config")) requests++;
    if (denied && request.path === path) return apiErrorResponse(403, "config denied");
    if (request.path === "/api/v1/config/events/stream")
      return new Response(new ReadableStream(), { headers: { "Content-Type": "application/x-ndjson" } });
    if (request.path === "/api/v1/config") return apiSuccessResponse({ voice: { realtime: { status: "disabled" } } });
  });
  function Probe({ blocked }: { blocked: boolean }) {
    const state = useComposerVoice({
      target: { port: 0, workspace: TEST_GATEWAY_WORKSPACE_KEY, session: "s", thread: "a" },
      input: { current: null }, title: "A", revision: "r", active: true, writable: true, blocked,
      preferences: () => ({}), reveal() {}, report: message => { throw new Error(message); },
      reportDiagnostic: diagnostic.resolve, confirm: async () => true, insert: async () => true,
    });
    if (state.voice) recovered.resolve();
    return <VoiceStatus state={state} writable configure={() => {}} />;
  }
  await act(async () => { renderer = create(<Probe blocked />); });
  expect(requests).toBe(0);
  act(() => renderer!.update(<Probe blocked={false} />));
  await act(async () => { expect(await diagnostic.promise).toContain("config denied"); });
  expect(renderer!.toJSON()).toBeNull();
  act(() => renderer!.update(<Probe blocked />));
  denied = false;
  act(() => renderer!.update(<Probe blocked={false} />));
  await act(async () => { await recovered.promise; });
  expect(renderer!.toJSON()).toBeNull();
});

class Recorder {
  static isTypeSupported(type: string) { return type === "audio/webm"; }
  state = "inactive";
  ondataavailable?: (event: { data: Blob }) => void;
  onstop?: () => void;
  start() { this.state = "recording"; }
  stop() {
    this.state = "inactive";
    this.ondataavailable?.({ data: new Blob(["sample"]) });
    this.onstop?.();
  }
}

for (const outcome of ["success", "conflict", "cancel", "switch", "empty", "429", "401", "504", "unsupported"]) {
  test("听写共享配置、按原选区提交、释放录音 · " + outcome, async () => {
    const response = Promise.withResolvers<Response>();
    const started = Promise.withResolvers<void>();
    const ready = Promise.withResolvers<void>();
    const win = new EventTarget();
    const input = { current: { ownerDocument: { defaultView: win }, selectionStart: 1, selectionEnd: 3 } as HTMLTextAreaElement };
    let reads = 0, captures = 0, uploads = 0;
    const track = Object.assign(new EventTarget(), { stopped: false, stop() { this.stopped = true; } });
    replace("isSecureContext", true);
    replace("MediaRecorder", Recorder);
    replace("navigator", { mediaDevices: { getUserMedia: async () => { captures++; return { getTracks: () => [track] }; } } });
    installGatewayFetch(({ path, init }) => {
      if (path === "/api/v1/config/events/stream") return new Response(new ReadableStream(), { headers: { "Content-Type": "application/x-ndjson" } });
      if (path === "/api/v1/config") {
        reads++;
        return apiSuccessResponse({ voice: { transcription: { model: { provider_id: "p", model_id: "m" },
          status: outcome === "unsupported" ? "unsupported" : "available" } } });
      }
      if (path === "/api/v1/voice/transcriptions") {
        uploads++;
        expect(new Headers(init?.headers).get("Content-Type")).toBe("audio/webm");
        expect(init?.body).toBeInstanceOf(Blob);
        started.resolve();
        return response.promise;
      }
    });
    const writes: unknown[][] = [];
    let voice!: ReturnType<typeof useComposerVoice>;
    const editor: VoiceEditor = {
      target: { port: 0, workspace: TEST_GATEWAY_WORKSPACE_KEY, session: "s", thread: "a" },
      input, title: "A", revision: "r", active: true, writable: true, blocked: false,
      preferences: () => ({}), reveal() {}, report: message => { throw new Error(message); }, reportDiagnostic: console.error,
      confirm: async () => true, insert: async (...args) => { writes.push(args); return true; },
    };
    function Probe() {
      voice = useComposerVoice(editor);
      const sibling = useComposerVoice({ ...editor, target: { ...editor.target, thread: "b" } });
      if (voice.voice && sibling.voice) ready.resolve();
      return voice.error ? <VoiceStatus state={voice} writable configure={() => {}} /> : null;
    }
    act(() => { renderer = create(<Probe />); });
    await act(async () => { await ready.promise; });
    expect(reads).toBe(1);
    await act(async () => { await Promise.all([voice.begin(false), voice.begin(false)]); });
    if (outcome === "unsupported") {
      expect(captures).toBe(0);
      expect(renderer!.root.findAllByType("button").map(button => button.children[0])).toEqual([
        t("voice.composer.configure"), t("voice.composer.dismiss"),
      ]);
      act(() => voice.dismiss());
      expect(reads).toBe(1);
      return;
    }
    expect(captures).toBe(1);
    await act(async () => { voice.activity!.finish!(); await started.promise; });
    expect(voice.activity?.phase).toBe("transcribing");
    expect(track.stopped).toBeTrue();
    if (outcome === "conflict") editor.revision = "edited";
    if (outcome === "switch") editor.target = { ...editor.target, thread: "other" };
    act(() => {
      if (outcome === "cancel") voice.current?.cancel();
      renderer!.update(<Probe />);
    });
    await act(async () => {
      response.resolve(Number(outcome) ? apiErrorResponse(Number(outcome), "offline") : apiSuccessResponse({ text: outcome === "empty" ? "" : "ok" }));
    });
    expect(voice.activity).toBeUndefined();
    expect(uploads).toBe(1);
    expect(writes).toEqual(outcome === "success" ? [["ok", 1, 3]] : []);
    if (outcome === "conflict") {
      expect(voice.pending).toBe("ok");
      await act(async () => { await voice.insert(); });
      expect(writes).toEqual([["ok", 1, 3]]);
      expect(voice.pending).toBeUndefined();
    }
    if (Number(outcome) || outcome === "empty") {
      expect(voice.error?.message).toBeTruthy();
      expect(renderer!.root.findAllByType("button").map(button => button.children[0])).toEqual([t("voice.composer.dismiss")]);
    }
  });
}

test("试听不采集，通话字幕按事件去重，关闭后拒绝迟到事件", async () => {
  const captions: string[] = [];
  const channel = { onmessage: (_: { data: string }) => {} };
  let closed = false, receiveOnly = false;
  replace("Audio", class { pause() {} });
  replace("RTCPeerConnection", class {
    localDescription = { sdp: "offer" };
    addTransceiver(_kind: string, options: RTCRtpTransceiverInit) { receiveOnly = options.direction === "recvonly"; }
    createDataChannel() { return channel; }
    createOffer() { return this.localDescription; }
    setLocalDescription() {}
    setRemoteDescription() {}
    close() { closed = true; }
  });
  const controller = new AbortController();
  await connectVoice({ signal: controller.signal, negotiate: async () => "answer", onEnded: () => controller.abort(),
    onCaption: (role, delta) => captions.push(role + delta) });
  expect(receiveOnly).toBeTrue();
  for (const event_id of ["1", "1", "2"]) channel.onmessage({ data: JSON.stringify({ type: "session.output_transcript.delta", event_id, delta: event_id }) });
  channel.onmessage({ data: JSON.stringify({ type: "session.closed" }) });
  channel.onmessage({ data: JSON.stringify({ type: "session.input_transcript.delta", event_id: "3", delta: "old" }) });
  expect(closed).toBeTrue();
  expect(captions).toEqual(["assistant1", "assistant2"]);
});

test("通话保留原目标，断线、权限撤销、迟到应答与窗口退出均回收原媒体和服务端会话", async () => {
  const ready = Promise.withResolvers<void>();
  const dialing = Promise.withResolvers<void>();
  const late = Promise.withResolvers<Response>();
  const closed: string[] = [];
  const win = Object.assign(new EventTarget(), { setTimeout, clearTimeout });
  const tracks: Array<ReturnType<typeof microphone>> = [];
  function microphone() {
    return Object.assign(new EventTarget(), { enabled: true, stopped: false, stop() { this.stopped = true; } });
  }
  let attempt = 0;
  const peers: Peer[] = [];
  const controls: string[] = [];
  class Peer {
    constructor() { peers.push(this); }
    localDescription = { sdp: "synthetic" };
    connectionState = "new";
    closed = false;
    onconnectionstatechange?: () => void;
    addTrack() {}
    createDataChannel() { return { readyState: "open", send: (data: string) => controls.push(JSON.parse(data).type) }; }
    createOffer() { return this.localDescription; }
    setLocalDescription() {}
    setRemoteDescription() {
      if (attempt === 5) throw new Error("invalid answer");
      this.connectionState = "connected";
      this.onconnectionstatechange?.();
    }
    close() { this.closed = true; }
  }
  replace("isSecureContext", true);
  replace("Audio", class { pause() {} });
  replace("RTCPeerConnection", Peer);
  replace("navigator", { mediaDevices: { getUserMedia: async () => {
    const track = microphone();
    tracks.push(track);
    return { getTracks: () => [track], getAudioTracks: () => [track] };
  } } });
  const selection = { model: { provider_id: "p", model_id: "m" }, status: "available" };
  installGatewayFetch(({ path, method, init }) => {
    if (path === "/api/v1/config/events/stream") return new Response(new ReadableStream(), { headers: { "Content-Type": "application/x-ndjson" } });
    if (path === "/api/v1/config") return apiSuccessResponse({ voice: { realtime: selection, transcription: selection } });
    if (path === "/api/v1/voice/calls") {
      expect(JSON.parse(String(init?.body))).toEqual({ session_id: "s", thread_id: "a", sdp: "synthetic", voice: "ash" });
      if (++attempt === 3) { dialing.resolve(); return late.promise; }
      return apiSuccessResponse({ call_id: String(attempt), sdp: "answer" });
    }
    if (method === "DELETE") { closed.push(path); return apiSuccessResponse({ closed: true }); }
  });
  let voice!: ReturnType<typeof useComposerVoice>;
  let sibling!: typeof voice;
  const editor: VoiceEditor = {
    target: { port: 0, workspace: TEST_GATEWAY_WORKSPACE_KEY, session: "s", thread: "a" },
    input: { current: { ownerDocument: { defaultView: win } } as HTMLTextAreaElement },
    title: "A", revision: "r", active: true, writable: true, blocked: false,
    preferences: () => ({ voice: "ash" }), reveal() {}, report: message => { throw new Error(message); }, reportDiagnostic: console.error,
    confirm: async () => true, insert: async () => { throw new Error("通话不能自动写入草稿"); },
  };
  function Probe() {
    voice = useComposerVoice(editor);
    sibling = useComposerVoice({ ...editor, target: { ...editor.target, thread: "b" } });
    if (voice.voice && sibling.voice) ready.resolve();
    return null;
  }
  act(() => { renderer = create(<Probe />); });
  await act(async () => { await ready.promise; });
  await act(async () => { await voice.begin(true); await sibling.begin(false); });
  expect(voice.activity?.phase).toBe("connected");
  expect(sibling.current?.title).toBe("A");
  expect(tracks).toHaveLength(1);
  act(() => voice.activity?.mute?.());
  expect(tracks[0].enabled).toBeFalse();
  act(() => voice.activity?.mute?.());
  expect(tracks[0].enabled).toBeTrue();
  expect(controls).toEqual(["session.input_audio.mute", "session.input_audio.unmute"]);
  editor.active = false;
  editor.blocked = true;
  act(() => renderer!.update(<Probe />));
  expect(voice.activity?.phase).toBe("connected");
  await act(async () => {
    peers[0].connectionState = "disconnected";
    peers[0].onconnectionstatechange?.();
  });
  expect(voice.error).toBeTruthy();
  editor.active = true;
  editor.blocked = false;
  act(() => renderer!.update(<Probe />));
  await act(async () => { await voice.begin(true); });
  peers[0].onconnectionstatechange?.();
  expect(voice.activity?.phase).toBe("connected");
  await act(async () => { tracks[1].dispatchEvent(new Event("ended")); });
  expect(voice.current).toBeUndefined();
  await act(async () => {
    const start = voice.begin(true);
    await dialing.promise;
    sibling.current?.cancel();
    late.resolve(apiSuccessResponse({ call_id: "3", sdp: "late" }));
    await start;
  });
  await act(async () => { await voice.begin(true); win.dispatchEvent(new Event("pagehide")); });
  await act(async () => { await voice.begin(true); });
  expect(voice.error?.message).toContain("invalid answer");
  expect(voice.error?.configure).toBeUndefined();
  expect(tracks).toHaveLength(5);
  expect(tracks.every(track => track.stopped)).toBeTrue();
  expect(peers.every(peer => peer.closed)).toBeTrue();
  expect(closed).toEqual(["1", "2", "3", "4", "5"].map(id => "/api/v1/voice/calls/" + id));
});

test("麦克风授权迟到时按所选设备释放；录音超限不上传部分内容", async () => {
  const controller = new AbortController();
  const granted = Promise.withResolvers<MediaStream>();
  const track = Object.assign(new EventTarget(), { stopped: false, stop() { this.stopped = true; } });
  const stream = { getTracks: () => [track] } as unknown as MediaStream;
  replace("isSecureContext", true);
  replace("navigator", { mediaDevices: { getUserMedia: (constraints: MediaStreamConstraints) => {
    expect(constraints).toEqual({ audio: { deviceId: { exact: "selected" } } });
    return granted.promise;
  } } });
  const pending = captureVoice(controller.signal, () => {}, "selected");
  controller.abort();
  granted.resolve(stream);
  await expect(pending).rejects.toThrow();
  expect(track.stopped).toBeTrue();
  const operation = new AbortController();
  replace("MediaRecorder", class extends Recorder {
    override start() {
      super.start();
      this.ondataavailable!({ data: { size: 25_000_001 } as Blob });
    }
  });
  let submitted = 0;
  recordVoice(stream, operation.signal, () => { submitted++; }, error => operation.abort(error));
  expect(operation.signal.aborted).toBeTrue();
  expect(submitted).toBe(0);
});
