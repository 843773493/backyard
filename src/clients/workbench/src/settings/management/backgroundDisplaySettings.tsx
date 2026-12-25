import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import { BusyLabel } from '../../../../web/src/components/feedback/ActionButton.js';
import { useState, type CSSProperties } from 'react';
import { formatNumber, t } from '../../../../shared/core/i18n/index.js';
import TooltipButton, { TooltipText } from '../../../../web/src/components/overlays/TooltipButton.js';
import { MAX_BACKGROUND_BLUR, type AppearanceBackground } from '../../../../web/src/theme/backgroundImage.js';
import type { BackgroundOverride } from '../../../../web/src/theme/appearance.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { readWorkbenchBackground } from '../../theme/appearanceConfiguration.js';
import type { resolveWorkbenchBackground } from '../../theme/workbenchBackground.js';

const repeatOptions = {
  'no-repeat': 'gateway.theme.noRepeat', repeat: 'gateway.theme.repeatAll',
  'repeat-x': 'gateway.theme.repeatHorizontal', 'repeat-y': 'gateway.theme.repeatVertical',
  space: 'gateway.theme.spaceEvenly', round: 'gateway.theme.scaleToFit',
} as const;

const sizeOptions = {
  cover: 'appearance.imageFill', contain: 'appearance.imageContain', auto: 'appearance.imageActualSize',
} as const;

const positions = [
  ['left top', 'appearance.positionTopLeft', '↖'], ['center top', 'appearance.positionTop', '↑'], ['right top', 'appearance.positionTopRight', '↗'],
  ['left center', 'appearance.positionLeft', '←'], ['center', 'appearance.positionCenter', '•'], ['right center', 'appearance.positionRight', '→'],
  ['left bottom', 'appearance.positionBottomLeft', '↙'], ['center bottom', 'appearance.positionBottom', '↓'], ['right bottom', 'appearance.positionBottomRight', '↘'],
] as const;

type Display = Omit<AppearanceBackground, 'image'>;
const blurFields = {
  blur: ['appearance.backgroundBlur', 'appearance.backgroundBlurDescription'],
  readingBlur: ['appearance.readingBlur', 'appearance.readingBlurDescription'],
} as const;
const fields = ['position', 'size', 'repeat', 'overlay', 'blur', 'readingBlur'] as const;
const hexColor = /^#[a-f\d]{6}(?:[a-f\d]{2})?$/i;
const CUSTOM = '__custom__';

function previewStyle(values: AppearanceBackground): CSSProperties {
  const { image, overlay, size, position, repeat, blur, readingBlur } = readWorkbenchBackground(values);
  return {
    '--appearance-preview-image': `url(${JSON.stringify(image)})`,
    '--appearance-preview-size': size, '--appearance-preview-position': position,
    '--appearance-preview-repeat': repeat, '--appearance-preview-overlay': overlay,
    '--appearance-preview-blur': blur ? `blur(${blur}px)` : 'none',
    '--appearance-preview-reading-blur': readingBlur ? `blur(${readingBlur}px)` : 'none',
  } as CSSProperties;
}

function DisplayValue({ value, display, source }: { value: string; display?: string; source: string }) {
  return <small className="appearance-display-value">
    <TooltipText tooltip={display && display !== value ? value : undefined}>{display ?? value}</TooltipText>
    {' · '}{source}
  </small>;
}

export function BackgroundDisplaySettings({ resolved, override, busy, previewVisible, update, openJson }: {
  resolved: ReturnType<typeof resolveWorkbenchBackground>;
  override?: BackgroundOverride;
  busy: boolean;
  previewVisible: boolean;
  update: (patch: BackgroundOverride) => Promise<void>;
  openJson: () => void;
}) {
  const [draft, setDraft] = useState<Partial<Display>>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<unknown>();
  const { background, inherited, declared, scene } = resolved;
  const effective = { ...background };
  for (const key of fields) {
    if (Object.hasOwn(draft, key)) Object.assign(effective, { [key]: draft[key] ?? inherited[key] });
  }
  const dirty = fields.some(key => Object.hasOwn(draft, key));
  const lock = busy || saving;
  let style: CSSProperties | undefined;
  let previewError: unknown;
  if (previewVisible && effective.image) {
    try { style = previewStyle(effective); }
    catch (cause) { previewError = cause; }
  }
  const set = <K extends keyof Display>(key: K, value: Display[K] | undefined) => {
    setError(undefined);
    setDraft(previous => {
      const next = { ...previous, [key]: value };
      if (value === override?.[key]) delete next[key];
      return next;
    });
  };
  const source = (key: 'position' | 'size' | 'repeat' | 'overlay') => Object.hasOwn(draft, key) && draft[key] !== undefined
    ? t('appearance.displayDraft') : !Object.hasOwn(draft, key) && override?.[key] !== undefined
      ? t('appearance.displayUser') : key !== 'repeat' && declared?.[key] !== undefined
        ? t('appearance.displayTheme') : t('appearance.displayDefault');
  const chosen = <K extends keyof Display>(key: K) => Object.hasOwn(draft, key) ? draft[key] : override?.[key];
  const position = chosen('position');
  const size = chosen('size');
  const overlay = chosen('overlay');
  const colorMode = overlay === undefined || overlay === 'none' ? (overlay ?? '') : hexColor.test(overlay) ? 'color' : CUSTOM;
  const customPosition = position !== undefined && !positions.some(([key]) => key === position || key === 'center' && position === 'center center');
  const positionLabel = positions.find(([key]) => key === effective.position || key === 'center' && effective.position === 'center center')?.[1];
  const customSize = size !== undefined && !Object.hasOwn(sizeOptions, size);
  const color = colorMode === 'color' ? overlay!.slice(0, 7) : '#000000';
  const alpha = colorMode === 'color' && overlay!.length === 9 ? Number.parseInt(overlay!.slice(7), 16) : 255;
  const percent = Math.round(alpha * 100 / 255);
  const setColor = (rgb: string, opacity: number) => set('overlay', opacity === 255 ? rgb : `${rgb}${opacity.toString(16).padStart(2, '0')}`);
  const save = async () => {
    setSaving(true);
    setError(undefined);
    try { await update(draft); setDraft({}); }
    catch (cause) { setError(cause); }
    finally { setSaving(false); }
  };
  if (!effective.image) return <p>{t('appearance.displayNeedsImage')}</p>;
  return <form className="appearance-display" onSubmit={event => { event.preventDefault(); void save(); }}>
    <div className="appearance-display-preview-heading">
      <span>{t(scene ? 'appearance.displayScenePreview' : 'appearance.displayPreview')}</span>
      {previewError ? <PanelFeedback message={errorSummary(previewError)} /> : null}
      <small aria-live="polite">{t(dirty ? 'appearance.displayDraft' : 'appearance.displaySaved')}</small>
    </div>
    <p className="appearance-preview-accessible">{t('appearance.displayHighContrast')}</p>
    {previewVisible && <div className="appearance-background-preview" style={style} aria-hidden="true">
      {effective.readingBlur > 0 && <span>{t('appearance.readingBlurPreview')}</span>}
    </div>}
    <div className="appearance-display-fields">
      {!scene && <>
        <div className="appearance-field appearance-position" role="group" aria-label={t('gateway.theme.position')}>
          <span>{t('gateway.theme.position')}</span>
          <div className="appearance-position-grid">
            {positions.map(([value, label, glyph]) => <TooltipButton type="button" key={value} className="button-with-icon"
              tooltip={t(label)} aria-label={t(label)} aria-pressed={effective.position === value || value === 'center' && effective.position === 'center center'}
              disabled={lock} onClick={() => set('position', value)}>{glyph}</TooltipButton>)}
          </div>
          <button className="appearance-follow-field" type="button" disabled={lock || position === undefined}
            onClick={() => set('position', undefined)}>{t('appearance.displayFollow')}</button>
          <DisplayValue value={effective.position} display={positionLabel ? t(positionLabel) : undefined} source={source('position')} />
        </div>
        <div className="appearance-display-stack">
          <label className="appearance-field">
            <span>{t('gateway.theme.size')}</span>
            <select disabled={lock} value={customSize ? CUSTOM : size ?? ''} onChange={event => set('size', event.currentTarget.value || undefined)}>
              <option value="">{t('appearance.displayFollow')}</option>
              {Object.entries(sizeOptions).map(([value, label]) => <option value={value} key={value}>{t(label)}</option>)}
              {customSize && <option value={CUSTOM} disabled>{t('appearance.displayCustom')}</option>}
            </select>
          </label>
          <DisplayValue value={effective.size} display={Object.hasOwn(sizeOptions, effective.size) ? t(sizeOptions[effective.size as keyof typeof sizeOptions]) : undefined} source={source('size')} />
          <label className="appearance-field">
            <span>{t('gateway.theme.repeat')}</span>
            <select disabled={lock} value={chosen('repeat') ?? ''} onChange={event => set('repeat', (event.currentTarget.value || undefined) as Display['repeat'] | undefined)}>
              <option value="">{t('appearance.displayFollow')}</option>
              {Object.entries(repeatOptions).map(([value, label]) => <option value={value} key={value}>{t(label)}</option>)}
            </select>
          </label>
          <DisplayValue value={effective.repeat} display={repeatOptions[effective.repeat] && t(repeatOptions[effective.repeat])} source={source('repeat')} />
        </div>
      </>}
      <div className="appearance-display-stack">
        <label className="appearance-field">
          <span>{t('gateway.theme.overlay')}</span>
          <select disabled={lock} value={colorMode} onChange={event => set('overlay',
            event.currentTarget.value === 'color' ? '#00000040' : event.currentTarget.value || undefined)}>
            <option value="">{t('appearance.displayFollow')}</option>
            <option value="none">{t('appearance.overlayNone')}</option>
            <option value="color">{t('appearance.overlayColor')}</option>
            {colorMode === CUSTOM && <option value={CUSTOM} disabled>{t('appearance.displayCustom')}</option>}
          </select>
        </label>
        <DisplayValue value={effective.overlay} display={effective.overlay === 'none' ? t('appearance.overlayNone')
          : hexColor.test(effective.overlay) ? effective.overlay : t('appearance.displayGradient')} source={source('overlay')} />
        {colorMode === 'color' && <div className="appearance-overlay-tuning">
          <label className="appearance-field">
            <span>{t('appearance.overlayTint')}</span>
            <input type="color" disabled={lock} value={color} onChange={event => setColor(event.currentTarget.value, alpha)} />
          </label>
          <label className="appearance-field">
            <span>{t('appearance.overlayOpacity')} · {formatNumber(percent / 100, { style: 'percent' })}</span>
            <input type="range" min="0" max="100" disabled={lock} value={percent}
              onChange={event => setColor(color, Math.round(event.currentTarget.valueAsNumber * 255 / 100))} />
          </label>
        </div>}
      </div>
    </div>
    <div className="appearance-display-fields appearance-blur-fields">
      {(['blur', 'readingBlur'] as const).map(key => {
        const [label, description] = blurFields[key];
        return <label className="appearance-field" key={key}>
          <span>{t(label)} · {formatNumber(effective[key])} px</span>
          <input type="range" min="0" max={MAX_BACKGROUND_BLUR} disabled={lock} aria-label={t(label)}
            value={effective[key]} onChange={event => set(key, event.currentTarget.valueAsNumber || undefined)} />
          <small>{t(description)}</small>
        </label>;
      })}
    </div>
    <div className="appearance-actions">
      <button type="submit" className="button-with-icon appearance-display-apply" disabled={!dirty || lock || Boolean(previewError)}><BusyLabel busy={saving} label={t('appearance.applyDisplay')} progress={t('dialogs.processing')} /></button>
      {error ? <PanelFeedback message={errorSummary(error)} /> : null}
      {dirty && <button type="button" className="button-with-icon" disabled={lock}
        onClick={() => { setDraft({}); setError(undefined); }}>{t('appearance.displayDiscard')}</button>}
      <button type="button" className="appearance-follow-field" onClick={openJson}>
        {t(customPosition || customSize || colorMode === CUSTOM ? 'appearance.displayCustomJson' : 'appearance.displayAdvanced')}
      </button>
    </div>
  </form>;
}
