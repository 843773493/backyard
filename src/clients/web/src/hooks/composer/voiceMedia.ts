import { t } from "../../../../shared/core/i18n/index.js";

export type VoicePreferences = { microphone?: string; speaker?: string; voice?: string };
export type CaptionRole = "user" | "assistant";

export async function captureVoice(signal: AbortSignal, onLost: () => void, microphone?: string) {
  if (!globalThis.isSecureContext || !navigator.mediaDevices?.getUserMedia) throw new Error(t("voice.composer.secure"));
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: microphone ? { deviceId: { exact: microphone } } : true,
  });
  const release = () => stream.getTracks().forEach(track => track.stop());
  if (signal.aborted) release();
  signal.throwIfAborted();
  signal.addEventListener("abort", release, { once: true });
  for (const track of stream.getTracks()) track.addEventListener("ended", onLost, { signal });
  return stream;
}

export function recordVoice(stream: MediaStream, signal: AbortSignal, finish: (audio: Blob) => void, fail: (error: Error) => void) {
  const mimeType = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/wav", "audio/mpeg"]
    .find(type => globalThis.MediaRecorder?.isTypeSupported(type));
  if (!mimeType) throw new Error(t("voice.composer.unsupported"));
  const recorder = new MediaRecorder(stream, { mimeType });
  const parts: Blob[] = [];
  let bytes = 0;
  const stop = () => { if (recorder.state !== "inactive") recorder.stop(); };
  signal.addEventListener("abort", () => { stop(); parts.length = 0; }, { once: true });
  recorder.ondataavailable = event => {
    if (signal.aborted) return;
    bytes += event.data.size;
    if (bytes > 25_000_000) return fail(new Error(t("voice.composer.limit")));
    parts.push(event.data);
  };
  recorder.onerror = () => fail(new Error(t("voice.composer.recordError")));
  recorder.onstop = () => {
    stream.getTracks().forEach(track => track.stop());
    if (signal.aborted) return;
    if (!bytes) return fail(new Error(t("voice.composer.empty")));
    finish(new Blob(parts, { type: mimeType }));
    parts.length = 0;
  };
  recorder.start(500);
  return stop;
}

export async function connectVoice({ signal, speaker, stream, negotiate, onEnded, onConnected, onCaption }: {
  signal: AbortSignal; speaker?: string; stream?: MediaStream;
  negotiate: (sdp: string) => Promise<string>;
  onEnded: (error?: Error) => void; onConnected?: () => void;
  onCaption?: (role: CaptionRole, delta: string) => void;
}) {
  signal.throwIfAborted();
  const audio = new Audio();
  const peer = new RTCPeerConnection();
  const disconnected = () => { if (!signal.aborted) onEnded(new Error(t("voice.composer.disconnected"))); };
  signal.addEventListener("abort", () => {
    peer.close();
    audio.pause();
    audio.srcObject = null;
  }, { once: true });
  if (speaker) {
    if (!audio.setSinkId) throw new Error(t("voice.composer.speakerError"));
    await audio.setSinkId(speaker);
    signal.throwIfAborted();
  }
  peer.ontrack = ({ track }) => {
    if (signal.aborted) return;
    track.onended = disconnected;
    audio.srcObject = new MediaStream([track]);
    void audio.play().catch(error => { if (!signal.aborted) onEnded(error); });
  };
  peer.onconnectionstatechange = () => {
    if (signal.aborted) return;
    if (peer.connectionState === "connected") onConnected?.();
    if (["closed", "failed", "disconnected"].includes(peer.connectionState)) disconnected();
  };
  if (stream) peer.addTrack(stream.getAudioTracks()[0], stream);
  else peer.addTransceiver("audio", { direction: "recvonly" });
  const events = peer.createDataChannel("oai-events");
  events.onerror = events.onclose = disconnected;
  const seen = new Set<string>();
  events.onmessage = ({ data }) => {
    if (signal.aborted) return;
    let event;
    try { event = JSON.parse(data); }
    catch { disconnected(); return; }
    if (!event || typeof event.type !== "string") return disconnected();
    if (event.type === "session.closed") return onEnded();
    if (event.type === "error") return disconnected();
    if (!onCaption || typeof event.delta !== "string" || typeof event.event_id !== "string" || seen.has(event.event_id)) return;
    const role = event.type === "session.input_transcript.delta" ? "user"
      : event.type === "session.output_transcript.delta" ? "assistant" : undefined;
    if (!role) return;
    seen.add(event.event_id);
    if (seen.size > 512) seen.delete(seen.values().next().value!);
    onCaption(role, event.delta);
  };
  const offer = await peer.createOffer();
  await peer.setLocalDescription(offer);
  signal.throwIfAborted();
  const sdp = await negotiate(peer.localDescription!.sdp);
  signal.throwIfAborted();
  await peer.setRemoteDescription({ type: "answer", sdp });
  return events;
}
