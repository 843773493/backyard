import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type RefObject } from "react";
import type { ConfigVoiceDTO } from "@backyard/protocol/json/workspace/v2/public";
import { t } from "../../../../shared/core/i18n/index.js";
import { closeCall, createCall, observeVoice, transcribe, type VoiceTarget } from "../../api/voice";
import { onConnectionInvalidated } from "../../api/gateway/connectionDirectory";
import { onGatewayTokenInvalidated } from "../../api/http";
import { workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import { errorDiagnostic, errorMessage } from "../../utils/errorMessage";
import { captureVoice, connectVoice, recordVoice, type CaptionRole, type VoicePreferences } from "./voiceMedia";

type Capture = { title: string; call: boolean; cancel: () => void; reveal: () => void };
const captures = new WeakMap<Window, Capture>();
const listeners = new Set<() => void>();
function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
function announce() { for (const listener of listeners) listener(); }

export interface VoiceEditor {
  target: VoiceTarget;
  title: string;
  input: RefObject<HTMLTextAreaElement>;
  revision: string;
  blocked: boolean;
  revoked?: boolean;
  writable: boolean;
  active: boolean;
  preferences: () => VoicePreferences;
  reveal: () => void;
  confirm: () => Promise<boolean>;
  insert: (text: string, start: number, end: number) => Promise<boolean>;
  report: (error: string) => void;
  reportDiagnostic: (message: string) => void;
}

type Activity = { phase: "connecting" | "recording" | "transcribing" | "connected"; stream?: MediaStream;
  finish?: () => void; muted?: boolean; mute?: () => void };

export function useComposerVoice(editor: VoiceEditor | undefined) {
  const port = editor?.target.port;
  const workspace = editor?.target.workspace;
  const owner = JSON.stringify(editor?.target);
  const latest = useRef(editor);
  const local = useRef<Capture>();
  const caption = useRef<HTMLSpanElement>(null);
  const [voice, setVoice] = useState<ConfigVoiceDTO>();
  // 首次确认前不抢读；切到其它标签时不拆掉已有配置观察和进行中的通话。
  const observe = !editor?.revoked && (!editor?.blocked || voice !== undefined);
  const [activity, setActivity] = useState<Activity>();
  const [pending, setPending] = useState<string>();
  const [error, setError] = useState<{ message: string; configure?: true }>();
  const current = useSyncExternalStore(subscribe, () => {
    const win = editor?.input.current?.ownerDocument.defaultView;
    return win ? captures.get(win) : undefined;
  }, () => undefined);
  useLayoutEffect(() => {
    latest.current = editor;
    // 不可见编辑器会暂停 Thread 选择观察，重新确认写权限期间仍保留原通话。
    if (editor?.revoked || (!local.current?.call && (editor?.blocked || !editor?.active))) local.current?.cancel();
  });
  useLayoutEffect(() => {
    setPending(undefined);
    setError(undefined);
    return () => local.current?.cancel();
  }, [owner]);
  useEffect(() => {
    setVoice(undefined);
    if (!observe || !workspace || port === undefined) return;
    const controller = new AbortController();
    // 配置观察是后台读取，不能把工作区故障当成用户发起的语音操作。
    const failed = (cause: unknown) => {
      if (controller.signal.aborted) return;
      setVoice(undefined);
      latest.current?.reportDiagnostic(errorDiagnostic(cause));
    };
    void observeVoice(port, workspace, controller.signal, selection => {
      if (selection.error) return failed(selection.error);
      setVoice(selection.voice);
      setError(previous => previous?.configure ? undefined : previous);
    }).catch(failed);
    return () => controller.abort();
  }, [port, workspace, observe]);

  async function begin(call: boolean) {
    const element = editor?.input.current;
    const win = element?.ownerDocument.defaultView;
    if (!editor || !element || !win || !voice || editor.revoked || editor.blocked || !editor.active || (!call && !editor.writable) || captures.has(win) || pending) return;
    const selection = call ? voice.realtime : voice.transcription;
    if (!selection?.model || selection.status !== "available") {
      setError({ message: selection?.reason || t("voice.composer.unavailable"), configure: true });
      return;
    }
    const { target, revision } = editor;
    const { selectionStart, selectionEnd } = element;
    const controller = new AbortController();
    const signal = controller.signal;
    const cancel = () => {
      if (signal.aborted) return;
      controller.abort();
      captures.delete(win);
      local.current = undefined;
      setActivity(undefined);
      announce();
    };
    const fail = (cause?: unknown) => {
      if (signal.aborted) return;
      cancel();
      if (cause) setError({ message: errorMessage(cause) });
    };
    const lost = () => fail(new Error(t("voice.composer.disconnected")));
    const capture = { title: editor.title, call, cancel, reveal: editor.reveal };
    local.current = capture;
    captures.set(win, capture);
    setError(undefined);
    setActivity({ phase: "connecting" });
    announce();
    win.addEventListener("pagehide", cancel, { signal });
    const releaseToken = onGatewayTokenInvalidated(target.port, reason => { if (reason === "invalidated") lost(); });
    signal.addEventListener("abort", releaseToken, { once: true });
    const releaseRoute = onConnectionInvalidated(target.port, workspaceRequestTargetFromKey(target.workspace), lost);
    signal.addEventListener("abort", releaseRoute, { once: true });
    try {
      if (signal.aborted || call && !await editor.confirm()) return cancel();
      signal.throwIfAborted();
      const preferences = editor.preferences();
      const stream = await captureVoice(signal, lost, preferences.microphone);
      signal.throwIfAborted();
      if (!call) {
        const commit = async (audio: Blob) => {
          setActivity({ phase: "transcribing" });
          const text = await transcribe(target, audio, signal);
          signal.throwIfAborted();
          if (!text?.trim()) throw new Error(t("voice.composer.empty"));
          const active = latest.current;
          const inserted = active?.writable && active.revision === revision && active.input.current === element
            && await active.insert(text, selectionStart, selectionEnd);
          if (!signal.aborted && !inserted) setPending(text);
          cancel();
        };
        const stop = recordVoice(stream, signal, audio => { void commit(audio).catch(fail); }, fail);
        setActivity({ phase: "recording", stream, finish: () => { setActivity({ phase: "transcribing" }); stop(); } });
        return;
      }
      const timeout = win.setTimeout(lost, 45_000);
      signal.addEventListener("abort", () => win.clearTimeout(timeout), { once: true });
      let role: CaptionRole | undefined;
      const track = stream.getAudioTracks()[0];
      let channel: RTCDataChannel | undefined;
      const mute = () => {
        if (signal.aborted) return;
        track.enabled = !track.enabled;
        if (channel?.readyState === "open") {
          try { channel.send(JSON.stringify({ type: track.enabled ? "session.input_audio.unmute" : "session.input_audio.mute" })); }
          catch (error) { fail(error); return; }
        }
        setActivity({ phase: "connected", stream, muted: !track.enabled, mute });
      };
      channel = await connectVoice({ signal, stream, speaker: preferences.speaker,
        negotiate: async sdp => {
          // 取消时仍须接收建连回执，按原身份关闭已经创建的会话。
          const answer = await createCall(target, sdp, preferences.voice);
          const close = () => { void closeCall(target, answer.call_id).catch(cause => editor.report(errorMessage(cause))); };
          if (signal.aborted) close();
          else signal.addEventListener("abort", close, { once: true });
          return answer.sdp;
        },
        onConnected: () => { win.clearTimeout(timeout); setActivity({ phase: "connected", stream, mute }); },
        onEnded: fail,
        onCaption: (next, delta) => {
          const node = caption.current;
          if (!node) return;
          node.textContent = ((role === next ? node.textContent : "") + delta).slice(-500);
          role = next;
          node.setAttribute("aria-label", t(`voice.composer.${role}`));
        },
      });
    } catch (cause) { fail(cause); }
  }

  const insert = async () => {
    const element = editor?.input.current;
    if (!pending || !editor?.writable || !element) return;
    const text = pending;
    setPending(undefined);
    try {
      if (!await editor.insert(text, element.selectionStart, element.selectionEnd) && latest.current?.input.current === element)
        setPending(text);
    } catch (cause) { if (latest.current?.input.current === element) setError({ message: errorMessage(cause) }); }
  };
  return { voice, activity, caption, current, error, pending, insert, begin,
    dismiss: () => { setPending(undefined); setError(undefined); } };
}
