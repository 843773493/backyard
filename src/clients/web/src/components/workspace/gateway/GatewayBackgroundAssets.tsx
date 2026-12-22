import PanelFeedback from '../../feedback/PanelFeedback.js';
import { useActionFeedback, useDelayedBusy } from '../../feedback/ActionButton.js';
import { useEffect, useId, useRef, useState, type ChangeEvent } from 'react';
import { formatNumber, t } from '../../../../../shared/core/i18n/index.js';
import { deleteGatewayUiAsset, listGatewayUiAssets, uploadGatewayUiAsset } from '../../../gatewayApi';
import type { GatewayUiAsset } from '../../../types/backend';
import { errorMessage, errorSummary } from '../../../utils/errorMessage';
import { copyTextToClipboard } from '../../../utils/clipboard';
import { notifyAppearanceAssetChanged } from '../../../theme/buttonTextures';
import AnchoredOverlay from '../../overlays/AnchoredOverlay';
import ModalDialog from '../../overlays/ModalDialog';
import TooltipButton from '../../overlays/TooltipButton';

const RECENT_LIMIT = 3;
const PAGE_SIZE = 16;
const imageUrl = (asset: GatewayUiAsset) => new URL(asset.url, window.location.href).href;

function ImageRow({ asset, selected, copied, busy, onSelect, onCopy, onDelete }: {
  asset: GatewayUiAsset;
  selected: boolean;
  copied?: string;
  busy: boolean;
  onSelect: () => void;
  onCopy: (texture: boolean) => void;
  onDelete: () => void;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [thumbnailFailed, setThumbnailFailed] = useState(false);
  const anchor = useRef<HTMLButtonElement>(null);
  const size = `${formatNumber(asset.size / 1024, { maximumFractionDigits: 1 })} KiB`;
  const copy = (texture: boolean) => { setMenuOpen(false); onCopy(texture); };
  return <li className="background-image-row">
    <TooltipButton type="button" className="background-image-choice" tooltip={`${asset.original_filename} · ${size}`}
      aria-label={selected ? `${asset.original_filename} · ${t('gateway.theme.inUse')}` : t('appearance.imageUse', asset.original_filename)}
      aria-current={selected || undefined} aria-disabled={selected || undefined} disabled={busy}
      onClick={selected ? undefined : onSelect}>
      <span className="background-image-thumbnail" aria-hidden="true">
        {thumbnailFailed ? <span className="codicon codicon-file-media" /> :
          <img src={`${asset.url}?thumbnail=true`} alt="" loading="lazy" decoding="async" onError={() => setThumbnailFailed(true)} />}
      </span>
      <span className="background-image-name">{asset.original_filename}</span>
      {selected && <small>{t('gateway.theme.inUse')}</small>}
    </TooltipButton>
    <TooltipButton type="button" className="background-library-icon" ref={anchor} disabled={busy}
      tooltip={copied ?? t('appearance.imageActions', asset.original_filename)} aria-label={t('appearance.imageActions', asset.original_filename)}
      aria-haspopup="dialog" aria-expanded={menuOpen} onClick={() => setMenuOpen(value => !value)}>
      <span className={copied ? "codicon codicon-check" : "codicon codicon-ellipsis"} aria-hidden="true" />
    </TooltipButton>
    <AnchoredOverlay open={menuOpen} anchorRef={anchor} placement="bottom-end" manageFocus onClose={() => setMenuOpen(false)}>
      <div className="background-image-actions" role="dialog" aria-label={t('appearance.imageActions', asset.original_filename)}>
        <button type="button" onClick={() => copy(false)}>{t('appearance.copyImageLink')}</button>
        {['image/png', 'image/webp'].includes(asset.content_type) &&
          <button type="button" onClick={() => copy(true)}>{t('gateway.theme.copyTexture')}</button>}
        <button type="button" disabled={selected} onClick={() => { setMenuOpen(false); onDelete(); }}>{t('gateway.theme.delete')}</button>
      </div>
    </AnchoredOverlay>
  </li>;
}

/** Gateway 持有素材；应用到窗口仍写当前工作台的用户设置。 */
export default function GatewayBackgroundAssets({ apiPort, gatewayId, image, onUseImage }: {
  apiPort: number; gatewayId: string; image?: string; onUseImage: (url: string) => Promise<void>;
}) {
  const [assets, setAssets] = useState<GatewayUiAsset[]>();
  const [error, setError] = useState<unknown>();
  const [notice, setNotice] = useActionFeedback();
  const [operation, setOperation] = useState<string>();
  const busy = !!operation;
  const delayed = useDelayedBusy(busy);
  const [galleryOpen, setGalleryOpen] = useState(false);
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(0);
  const galleryTitle = useId();
  const scope = useRef<{ signal: AbortSignal; baseline: Promise<boolean> }>();
  useEffect(() => {
    const controller = new AbortController();
    setAssets(undefined);
    setOperation(undefined);
    setError(undefined);
    setNotice(undefined);
    const baseline = listGatewayUiAssets(apiPort, controller.signal).then(items => {
      if (!controller.signal.aborted) setAssets(previous => previous ?? items);
      return true;
    }, cause => {
      if (!controller.signal.aborted) setError(cause);
      return false;
    });
    scope.current = { signal: controller.signal, baseline };
    return () => controller.abort();
  }, [apiPort, gatewayId, setNotice]);
  const run = async (action: (signal: AbortSignal) => Promise<void>, kind = 'edit') => {
    const signal = scope.current?.signal;
    if (!signal || signal.aborted) return;
    setOperation(kind); setError(undefined); setNotice(undefined);
    try { await action(signal); }
    catch (cause) { if (!signal.aborted) setError(cause); }
    finally { if (!signal.aborted) setOperation(undefined); }
  };
  const reload = async (signal: AbortSignal) => {
    const items = await listGatewayUiAssets(apiPort, signal);
    if (!signal.aborted) setAssets(items);
  };
  const upload = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]; event.target.value = '';
    const baseline = scope.current?.baseline;
    if (file) void run(async signal => {
      const asset = await uploadGatewayUiAsset(apiPort, file);
      notifyAppearanceAssetChanged({ gatewayId, assetId: asset.asset_id, available: true });
      const initialized = assets !== undefined || await baseline;
      if (signal.aborted) return;
      if (!initialized) await reload(signal);
      else setAssets(previous => [asset, ...(previous ?? []).filter(item => item.asset_id !== asset.asset_id)]
        .sort((left, right) => right.imported_at.localeCompare(left.imported_at)));
      if (!signal.aborted) {
        setError(undefined);
        setNotice({ id: 'upload', message: t('gateway.theme.assetImported') });
      }
    }, 'upload');
  };
  const remove = async (asset: GatewayUiAsset, signal: AbortSignal) => {
    try {
      const items = await deleteGatewayUiAsset(apiPort, asset.asset_id);
      if (!signal.aborted) setAssets(items);
      notifyAppearanceAssetChanged({ gatewayId, assetId: asset.asset_id, available: false });
    }
    catch (cause) {
      // 写入失败后重读权威列表，不把未确认的删除显示为成功。
      try { if (!signal.aborted) await reload(signal); }
      catch (readError) { throw new AggregateError([cause, readError], t('gateway.theme.deleteAndReloadFailed', errorMessage(cause), errorMessage(readError))); }
      throw cause;
    }
  };
  const current = image && assets?.find(asset => imageUrl(asset) === image);
  const recent = (assets ?? []).filter(asset => asset !== current).slice(0, RECENT_LIMIT);
  const filtered = galleryOpen ? (assets ?? []).filter(asset => asset.original_filename.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase())) : [];
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  const feedback = <>
    {error ? <PanelFeedback message={errorSummary(error, t('gateway.theme.settingsFailed'))} /> : null}
    {notice && <span className="feedback-announcement" role="status">{notice.message}</span>}
  </>;
  const rows = (items: GatewayUiAsset[]) => <ul className="background-image-list">{items.map(asset =>
    <ImageRow key={asset.asset_id} asset={asset} selected={asset === current} copied={notice?.id === asset.asset_id ? notice.message : undefined} busy={busy}
      onSelect={() => void run(async signal => { await onUseImage(imageUrl(asset)); if (!signal.aborted) setGalleryOpen(false); })}
      onCopy={texture => void run(async signal => {
        await copyTextToClipboard(texture
          ? JSON.stringify({ mode: 'image', gateway_id: gatewayId, asset_id: asset.asset_id, slice: 1 })
          : imageUrl(asset));
        if (!signal.aborted) setNotice({ id: asset.asset_id, message: t(texture ? 'gateway.theme.exampleCopied' : 'appearance.imageLinkCopied') });
      })}
      onDelete={() => void run(signal => remove(asset, signal))} />)}</ul>;
  return <section className="gateway-theme-section background-library panel-feedback-host" aria-label={t('appearance.imageLibrary')}>
    <div className="appearance-actions">
      {!galleryOpen && <div className="background-library-feedback">{feedback}</div>}
      <label className="background-library-upload button-with-icon">
        <span className={delayed && operation === 'upload' ? 'codicon codicon-loading codicon-modifier-spin' : notice?.id === 'upload' ? 'codicon codicon-check' : 'codicon codicon-add'} aria-hidden="true" />
        <input type="file" accept="image/png,image/jpeg,image/webp,image/gif" disabled={busy} onChange={upload} />
        {t('gateway.theme.importLocalImage')}
      </label>
      <TooltipButton type="button" className="background-library-icon" disabled={busy || (!assets && !error)} aria-label={t('gateway.theme.reloadConfig')}
        tooltip={t('gateway.theme.reloadConfig')} onClick={() => void run(reload, 'refresh')}>
        <span className={delayed && operation === 'refresh' ? 'codicon codicon-loading codicon-modifier-spin' : 'codicon codicon-refresh'} aria-hidden="true" /><span className="background-library-sr">{t('gateway.theme.reloadConfig')}</span>
      </TooltipButton>
      {!!assets?.length && <button type="button" className="button-with-icon" disabled={busy}
        onClick={() => { setSearch(''); setPage(0); setError(undefined); setNotice(undefined); setGalleryOpen(true); }}>
        {t('appearance.browseImages', formatNumber(assets.length))}
      </button>}
    </div>
    {assets === undefined ? (!error && <p role="status">{t('gateway.theme.loadingAssets')}</p>) :
      assets.length === 0 ? <p>{t('gateway.theme.noLocalAssets')}</p> :
        rows(current ? [current, ...recent] : recent)}
    {galleryOpen && <ModalDialog className="background-gallery panel-feedback-host" labelledBy={galleryTitle} initialFocus="input[type=search]"
      busy={busy} onClose={() => setGalleryOpen(false)} dismissOnBackdrop>
      <div className="background-gallery-heading">
        <h2 id={galleryTitle}>{t('appearance.imageLibrary')}</h2>{feedback}
        <TooltipButton className="background-library-icon" type="button" tooltip={t('appearance.closeGallery')} aria-label={t('appearance.closeGallery')}
          disabled={busy} onClick={() => setGalleryOpen(false)}><span className="codicon codicon-close" aria-hidden="true" /></TooltipButton>
      </div>
      <label className="background-library-sr" htmlFor={`${galleryTitle}-search`}>{t('appearance.searchImages')}</label>
      <input id={`${galleryTitle}-search`} className="background-gallery-search" type="search" value={search}
        placeholder={t('appearance.searchImages')} onChange={event => { setSearch(event.currentTarget.value); setPage(0); }} />
      <div className="background-gallery-results" key={currentPage}>
        {filtered.length ? rows(filtered.slice(currentPage * PAGE_SIZE, (currentPage + 1) * PAGE_SIZE)) : <p>{t('appearance.noMatchingImages')}</p>}
      </div>
      <div className="background-gallery-footer">
        <span role="status">{t('appearance.imageResults', formatNumber(filtered.length))}</span>
        {pageCount > 1 && <div className="background-gallery-pages">
          <TooltipButton className="background-library-icon" type="button" tooltip={t('appearance.imagePreviousPage')} aria-label={t('appearance.imagePreviousPage')}
            disabled={busy || currentPage === 0} onClick={() => setPage(currentPage - 1)}><span className="codicon codicon-chevron-left" aria-hidden="true" /></TooltipButton>
          <span>{formatNumber(currentPage + 1)} / {formatNumber(pageCount)}</span>
          <TooltipButton className="background-library-icon" type="button" tooltip={t('appearance.imageNextPage')} aria-label={t('appearance.imageNextPage')}
            disabled={busy || currentPage + 1 === pageCount} onClick={() => setPage(currentPage + 1)}><span className="codicon codicon-chevron-right" aria-hidden="true" /></TooltipButton>
        </div>}
      </div>
    </ModalDialog>}
    <p>{t('gateway.settings.assetScope')}</p>
  </section>;
}
