import { useEffect, useRef, useState } from 'react';
import type { ConfiguredModelDTO, ConfigSourceDocumentDTO } from '@backyard/protocol/json/workspace/v2/public';
import { t } from '../../../../shared/core/i18n/index.js';
import { closeCall } from '../../api/voice.js';
import { listVoices, previewVoice } from '../../api/voicePreview.js';
import { connectVoice, type VoicePreferences } from '../../hooks/composer/voiceMedia.js';
import type { ModelReference } from '../../types/backend.js';
import { configuredModelLabel, sameModel } from '../../utils/modelReference.js';
import { errorSummary } from '../../utils/errorMessage.js';
import { definitionValue, type DefinitionObject } from './configurationDefinition.js';
import ModelReferencePicker from './ModelReferencePicker.js';

export const voiceUses = ['transcription', 'realtime'] as const;
export type VoiceUse = typeof voiceUses[number];

export function VoiceSettings({ document, draft, error, workspace, preferences, onPreference, inspect, draftKey, onEdit, onModels, prepareChoice }: {
  document: ConfigSourceDocumentDTO; draft?: DefinitionObject; error?: string; workspace: string;
  preferences: VoicePreferences; onPreference(key: keyof VoicePreferences, value: string): void;
  inspect?: (signal: AbortSignal) => Promise<ConfiguredModelDTO[]>; draftKey: string;
  onEdit(use: VoiceUse, model?: ModelReference | null): void; onModels(model?: ModelReference): void;
  prepareChoice(apply: (model: ModelReference) => void): (model: ModelReference) => void;
}) {
  const [preview, setPreview] = useState<{ key: string; models?: ConfiguredModelDTO[]; failure?: string }>();
  useEffect(() => {
    if (!inspect) return;
    const controller = new AbortController();
    void inspect(controller.signal).then(models => {
      if (!controller.signal.aborted) setPreview({ key: draftKey, models });
    }, cause => {
      if (!controller.signal.aborted) setPreview({ key: draftKey, failure: errorSummary(cause) });
    });
    return () => controller.abort();
  }, [draftKey, inspect]);
  const current = preview?.key === draftKey ? preview : undefined;
  const models = inspect ? current?.models : document.voice_models;
  const disabled = !document.writable || !draft;
  return <section className="configuration-entity-content" data-definition-kind="voice">
    <div className="configuration-entity-columns"><article>
      <h2>{t('voice.settings.models')}</h2>
      {error || current?.failure ? <p role="alert">{errorSummary(error || current?.failure)}</p> : null}
      {voiceUses.map(use => {
        const path = ['voice', use, 'model'];
        const local = definitionValue(draft, ['settings', 'workspace', ...path]);
        const value = local === undefined ? definitionValue(document.source_inherited, path) : local;
        const selected = models?.find(model => sameModel(model.model_ref, value as ModelReference));
        const choices = (models ?? []).flatMap(model => model.model_ref && model.voice?.[`${use}_status`] === 'available'
          ? [{ reference: model.model_ref, name: model.name, model: model.model, providerName: model.provider_name }] : []);
        const caption = !value ? t('voice.settings.off') : selected ? configuredModelLabel(selected)
          : t(models ? 'configuration.modelPicker.missingModel' : 'configuration.inspect.loading');
        const choose = (model: ModelReference) => onEdit(use, model);
        return <section key={use} className="configuration-entity-field">
          <span>{t(`voice.settings.${use}`)}</span>
          <div className="configuration-definition-heading">
            <ModelReferencePicker label={t(`voice.settings.${use}`)} caption={caption} choices={choices}
              selected={selected?.model_ref ? [selected.model_ref] : []} disabled={disabled} onChoose={choose}
              prepareChoice={() => prepareChoice(choose)} />
            <button type="button" disabled={disabled || local === null} onClick={() => onEdit(use, null)}>{t('voice.settings.off')}</button>
            <button type="button" disabled={disabled || local === undefined} onClick={() => onEdit(use, undefined)}>{t('configuration.entities.restoreField')}</button>
          </div>
          <small>{local === undefined ? t('configuration.entities.inherit') : document.source_key}</small>
          {models && !choices.length && <small>{t('voice.settings.none')}</small>}
          {selected?.voice?.[`${use}_reason`] && <small role="alert">{selected.voice[`${use}_reason`]}</small>}
        </section>;
      })}
      <button type="button" onClick={() => onModels()}>{t('workbench.settings.modelsProviders')}</button>
      {!!models?.length && <details className="configuration-option-section">
        <summary>{t('voice.settings.compatibility')}</summary>
        {models.map(({ model_ref, voice, ...model }) => model_ref && <div key={JSON.stringify(model_ref)} className="configuration-entity-field">
          <button type="button" onClick={() => onModels(model_ref)}>{configuredModelLabel(model)}</button>
          {voiceUses.map(use => <small key={use}>{t(`voice.settings.${use}`)} · {voice?.[`${use}_reason`] ??
            t(voice?.[`${use}_status`] === 'available' ? 'voice.settings.available' : 'voice.settings.unknown')}</small>)}
        </div>)}
      </details>}
      <VoiceDevices key={workspace} workspace={workspace} revision={document.active_revision}
        preferences={preferences} onPreference={onPreference} />
    </article></div>
  </section>;
}

function VoiceDevices({ workspace, revision, preferences, onPreference }: {
  workspace: string; revision: unknown; preferences: VoicePreferences;
  onPreference(key: keyof VoicePreferences, value: string): void;
}) {
  const [devices, setDevices] = useState<MediaDeviceInfo[]>();
  const [voices, setVoices] = useState<string[]>();
  const [voiceError, setVoiceError] = useState<string>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [playing, setPlaying] = useState(false);
  const playback = useRef<AbortController>();
  useEffect(() => {
    const controller = new AbortController();
    setVoiceError(undefined); setVoices(undefined);
    void listVoices(workspace, controller.signal).then(items => {
      if (!controller.signal.aborted) setVoices(items);
    }, cause => { if (!controller.signal.aborted) setVoiceError(errorSummary(cause)); });
    return () => { controller.abort(); playback.current?.abort(); };
  }, [workspace, revision]);
  const media = globalThis.navigator?.mediaDevices;
  const refresh = async () => {
    setBusy(true); setError(undefined);
    try {
      // 仅在明确请求列出设备时授权，取得设备名后立即释放所有轨道。
      const stream = await media.getUserMedia({ audio: true });
      try { setDevices(await media.enumerateDevices()); }
      finally { for (const track of stream.getTracks()) track.stop(); }
    } catch (cause) { setError(errorSummary(cause)); }
    finally { setBusy(false); }
  };
  const play = async () => {
    if (playback.current) { playback.current.abort(); return; }
    const controller = playback.current = new AbortController();
    setPlaying(true); setError(undefined);
    let callId: string | undefined;
    const stop = () => controller.abort();
    const timer = setTimeout(stop, 30_000);
    try {
      await connectVoice({ signal: controller.signal, speaker: preferences.speaker,
        negotiate: async sdp => {
          const call = await previewVoice(workspace, sdp, preferences.voice);
          callId = call.call_id;
          return call.sdp;
        },
        onEnded: failure => { if (failure) setError(errorSummary(failure)); stop(); },
      });
      if (!controller.signal.aborted) await new Promise<void>(resolve => controller.signal.addEventListener('abort', () => resolve(), { once: true }));
    } catch (cause) { if (!controller.signal.aborted) setError(errorSummary(cause)); }
    finally {
      clearTimeout(timer); stop();
      if (callId) await closeCall({ port: 0, workspace }, callId).catch(cause => setError(errorSummary(cause)));
      playback.current = undefined;
      setPlaying(false);
    }
  };
  const outputSupported = typeof HTMLMediaElement !== 'undefined' && 'setSinkId' in HTMLMediaElement.prototype;
  const supported = typeof media?.getUserMedia === "function" && typeof media.enumerateDevices === "function";
  return <>
    <h2>{t('voice.settings.client')}</h2>
    <p>{t('voice.settings.clientHint')}</p>
    <button type="button" disabled={!supported || busy} onClick={refresh}>{t('voice.settings.devices')}</button>
    {(['microphone', 'speaker', 'voice'] as const).map(key => {
      const options = key === 'voice' ? voices?.map(value => ({ value, label: value }))
        : devices?.filter(device => device.kind === (key === 'microphone' ? 'audioinput' : 'audiooutput') && device.deviceId)
          .map((device, index) => ({ value: device.deviceId, label: device.label || t('voice.settings.device', index + 1) }));
      const enabled = key === 'voice' || (supported && (key === 'microphone' || outputSupported));
      const value = preferences[key] ?? '';
      const missing = !!value && !options?.some(option => option.value === value);
      return <label key={key} className="configuration-entity-field">{t(`voice.settings.${key}`)}
        <select value={value} disabled={playing || (!value && (!enabled || !options?.length))}
          onChange={event => onPreference(key, event.currentTarget.value)}>
          <option value="">{t(key === 'voice' ? 'voice.settings.serviceDefault' : 'voice.settings.systemDefault')}</option>
          {missing && <option disabled value={value}>{t(options ? 'voice.settings.missing' : 'voice.settings.saved')}</option>}
          {enabled && options?.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
        </select>
        {!enabled && <small>{t('voice.settings.unsupported')}</small>}
        {missing && options && <small role="alert">{t('voice.settings.missing')}</small>}
      </label>;
    })}
    {voiceError && <p role="alert">{voiceError}</p>}
    <p>{t('voice.settings.cost')}</p>
    <button type="button" disabled={!playing && (!voices?.length || !!preferences.voice && !voices.includes(preferences.voice))}
      onClick={play}>{t(playing ? 'voice.settings.stop' : 'voice.settings.preview')}</button>
    {error && <p role="alert">{error}</p>}
  </>;
}
