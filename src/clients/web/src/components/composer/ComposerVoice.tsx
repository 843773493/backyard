import { useEffect, useRef, type ReactNode } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import type { useComposerVoice } from "../../hooks/composer/useComposerVoice";
import { buttonThemeSlots } from "../../theme/buttonTextures";
import TooltipButton from "../overlays/TooltipButton";

type Voice = ReturnType<typeof useComposerVoice>;

function Waveform({ stream }: { stream: MediaStream }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const node = canvas.current!;
    const brush = node.getContext("2d")!;
    const context = new AudioContext();
    const analyser = context.createAnalyser();
    analyser.fftSize = 256;
    context.createMediaStreamSource(stream).connect(analyser);
    const samples = new Uint8Array(analyser.fftSize);
    let frame: number;
    const draw = () => {
      analyser.getByteTimeDomainData(samples);
      brush.clearRect(0, 0, node.width, node.height);
      brush.strokeStyle = getComputedStyle(node).color;
      brush.lineWidth = 2;
      brush.beginPath();
      samples.forEach((sample, index) => brush.lineTo(index * node.width / samples.length, sample * node.height / 256));
      brush.stroke();
      frame = requestAnimationFrame(draw);
    };
    draw();
    return () => { cancelAnimationFrame(frame); void context.close(); };
  }, [stream]);
  return <canvas ref={canvas} width={112} height={40} aria-hidden="true" />;
}

export function VoiceStatus({ state, writable, configure }: { state: Voice; writable: boolean; configure: () => void }) {
  const { current, activity, pending, error, caption } = state;
  return <>
    {(error || pending) && <div className="composer-voice-status">
      {error && <span role="alert">{error.message}</span>}
      {error?.configure && <button type="button" onClick={configure}>{t("voice.composer.configure")}</button>}
      {pending && <><span role="status">{t("voice.composer.conflict", pending)}</span>
        <button type="button" disabled={!writable} onClick={state.insert}>{t("voice.composer.insert")}</button></>}
      <button type="button" onClick={state.dismiss}>{t(pending ? "voice.composer.discard" : "voice.composer.dismiss")}</button>
    </div>}
    {current && <div className="composer-voice-status">
      {activity ? <>
        <span role="status">{t(activity.muted ? "voice.composer.muted" : `voice.composer.${activity.phase}`)}</span>
        {current.call && <span>{current.title}</span>}
        {activity.stream && <Waveform stream={activity.stream} />}
        {activity.finish && <button type="button" onClick={activity.finish}>{t("voice.composer.finish")}</button>}
        {activity.mute && <button type="button" onClick={activity.mute} aria-pressed={!!activity.muted}>
          {t(activity.muted ? "voice.composer.unmute" : "voice.composer.mute")}</button>}
      </> : <button type="button" onClick={current.reveal}>{t("voice.composer.return", current.title)}</button>}
      <button type="button" onClick={current.cancel}>{t(current.call ? "voice.composer.end" : "voice.composer.cancel")}</button>
      {activity && current.call && <span className="composer-voice-caption" ref={caption} />}
    </div>}
  </>;
}

export function VoiceActions({ state, writable, idle, children }: {
  state: Voice; writable: boolean; idle: boolean; children: ReactNode;
}) {
  const { voice, current, pending } = state;
  if (current || pending) return children;
  const microphone = t("voice.composer.listen");
  const call = t("voice.composer.call");
  return <>
    {voice?.transcription?.model && <TooltipButton type="button" data-testid="composer-dictate" className="composer-icon-button composer-voice-button"
      data-bkyd-button-slot={buttonThemeSlots.composerDictation} aria-label={microphone} tooltip={microphone}
      disabled={!writable} onClick={() => state.begin(false)}>
      <span className="codicon codicon-mic" aria-hidden="true" />
    </TooltipButton>}
    {voice?.realtime?.model && idle ? <TooltipButton type="button" data-testid="composer-call" className="send-button composer-voice-button"
      data-bkyd-button-slot={buttonThemeSlots.composerCall} aria-label={call} tooltip={call}
      onClick={() => state.begin(true)}>
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
        <path d="M2 7v2M5 4v8M8 2v12M11 5v6M14 7v2" />
      </svg>
    </TooltipButton> : children}
  </>;
}
