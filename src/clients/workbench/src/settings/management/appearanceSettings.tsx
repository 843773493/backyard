import { useState, type FormEvent } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import GatewayBackgroundAssets from '../../../../web/src/components/workspace/gateway/GatewayBackgroundAssets.js';
import type { AppearanceBackground } from '../../../../web/src/theme/theme.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';

const repeatOptions = {
  'no-repeat': 'gateway.theme.noRepeat', repeat: 'gateway.theme.repeatAll',
  'repeat-x': 'gateway.theme.repeatHorizontal', 'repeat-y': 'gateway.theme.repeatVertical',
  space: 'gateway.theme.spaceEvenly', round: 'gateway.theme.scaleToFit',
} as const;

export function BackgroundSettings({ gatewayId, background, update }: {
  gatewayId: string;
  background: Partial<AppearanceBackground>;
  update: (patch: Partial<AppearanceBackground>) => Promise<void>;
}) {
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const { image, position, size, repeat, overlay } = background;
  const mode = image === undefined ? 'appearance.followTheme' : image ? 'appearance.customBackground' : 'appearance.noBackground';

  async function save(patch: Partial<AppearanceBackground>) {
    setBusy(true);
    setError(undefined);
    try { await update(patch); }
    catch (cause) { setError(cause); }
    finally { setBusy(false); }
  }

  function saveDisplay(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    void save({
      position: String(fields.get('position')).trim() || undefined,
      size: String(fields.get('size')).trim() || undefined,
      repeat: (fields.get('repeat') as keyof typeof repeatOptions) || undefined,
      overlay: String(fields.get('overlay')).trim() || undefined,
    });
  }

  return <>
    <section className="appearance-section" aria-label={t('appearance.backgroundSource')}>
      <div className="appearance-background-heading">
        <div>
          <h3>{t('appearance.backgroundSource')}</h3>
          <p aria-live="polite">{t(mode)}</p>
        </div>
        <div className="appearance-actions">
          <button type="button" className="button-with-icon" disabled={busy || image === undefined}
            onClick={() => void save({ image: undefined })}>{t('appearance.followTheme')}</button>
          <button type="button" className="button-with-icon" disabled={busy || image === ''}
            onClick={() => void save({ image: '' })}>{t('appearance.noBackground')}</button>
        </div>
      </div>
      <div className="appearance-background-preview" aria-hidden="true" />
      <form className="appearance-background-url" key={image} onSubmit={event => {
        event.preventDefault();
        const url = String(new FormData(event.currentTarget).get('image')).trim();
        if (url) void save({ image: url });
      }}>
        <label className="appearance-field">
          <span>{t('appearance.imageUrl')}</span>
          <input name="image" type="url" required defaultValue={image} placeholder="https://" />
        </label>
        <button type="submit" className="button-with-icon" disabled={busy}>{t('appearance.applyImage')}</button>
      </form>
      {error ? <p role="alert">{errorSummary(error)}</p> : null}
    </section>
    <details className="appearance-section" open={libraryOpen} onToggle={event => setLibraryOpen(event.currentTarget.open)}>
      <summary>{t('appearance.imageLibrary')}</summary>
      {libraryOpen && <GatewayBackgroundAssets apiPort={0} gatewayId={gatewayId} image={image} onUseImage={url => update({ image: url })} />}
    </details>
    <details className="appearance-section">
      <summary>{t('appearance.display')}</summary>
      <p>{t('appearance.displayInherit')}</p>
      <form key={JSON.stringify([position, size, repeat, overlay])} onSubmit={saveDisplay}>
        <div className="appearance-display-fields">
          <label className="appearance-field"><span>{t('gateway.theme.position')}</span>
            <input name="position" defaultValue={position} placeholder="center" /></label>
          <label className="appearance-field"><span>{t('gateway.theme.size')}</span>
            <input name="size" defaultValue={size} placeholder="cover" /></label>
          <label className="appearance-field"><span>{t('gateway.theme.repeat')}</span>
            <select name="repeat" defaultValue={repeat ?? ''}>
              <option value="">{t('appearance.followTheme')}</option>
              {Object.entries(repeatOptions).map(([value, label]) => <option value={value} key={value}>{t(label)}</option>)}
            </select></label>
          <label className="appearance-field"><span>{t('gateway.theme.overlay')}</span>
            <input name="overlay" defaultValue={overlay} placeholder="#00000040" /></label>
        </div>
        <button type="submit" className="button-with-icon" disabled={busy}>{t('appearance.applyDisplay')}</button>
      </form>
    </details>
  </>;
}
