import PanelFeedback from '../feedback/PanelFeedback.js';
import { useDelayedBusy } from '../feedback/ActionButton.js';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import ModalDialog from "../overlays/ModalDialog";
import TooltipButton from "../overlays/TooltipButton";
import { t } from "../../../../shared/core/i18n/index.js";

import { browseGatewayLocalDirectories } from "../../gatewayApi";
import type { GatewayDirectoryList, WorkspaceDirectoryTarget } from "../../types/backend";
import { errorDiagnostic, errorSummary } from "../../utils/errorMessage";

export interface GatewayDirectorySelection {
  path: string;
  missing: boolean;
}

interface DirectoryDraft {
  text: string;
  basePath?: string;
  checked: boolean;
}

export default function GatewayDirectoryPicker({
  apiPort, target, title, locationLabel, onClose, onBack, onSelect, selectLabel,
  confirmMissingLabel,
}: {
  apiPort: number;
  target?: WorkspaceDirectoryTarget;
  title: string;
  locationLabel?: string;
  onClose: () => void;
  onBack?: () => void;
  onSelect: (selection: GatewayDirectorySelection) => void | Promise<void>;
  selectLabel: string;
  confirmMissingLabel: string;
}) {
  const connectionId = target?.gateway_connection_id;
  const [listing, setListing] = useState<GatewayDirectoryList | null>(null);
  const [draft, setDraft] = useState<DirectoryDraft | null>(null);
  const [showHidden, setShowHidden] = useState(false);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [browseError, setBrowseError] = useState<unknown>(null);
  const [submitError, setSubmitError] = useState<unknown>(null);
  const activeBrowse = useRef<AbortController | null>(null);
  const scheduledBrowse = useRef<ReturnType<typeof setTimeout>>(undefined);
  const pathField = useRef<HTMLInputElement>(null);
  const locationHeading = useRef<HTMLHeadingElement>(null);
  const results = useRef<HTMLDivElement>(null);
  const focusLocationOnLoad = useRef(false);
  const confirmButton = useRef<HTMLButtonElement>(null);

  const cancelBrowse = useCallback(() => {
    clearTimeout(scheduledBrowse.current);
    activeBrowse.current?.abort();
  }, []);
  useEffect(() => cancelBrowse, [cancelBrowse]);
  useEffect(() => {
    if (confirming) confirmButton.current?.focus();
  }, [confirming]);
  const listingPath = listing?.path;
  useLayoutEffect(() => {
    if (!listingPath) return;
    if (results.current) results.current.scrollTop = 0;
    if (focusLocationOnLoad.current) locationHeading.current?.focus();
  }, [listingPath, showHidden]);

  const loadDirectory = useCallback(async (path?: string, options?: {
    basePath?: string;
    filesystemRoot?: boolean;
    showHidden?: boolean;
    toggleHidden?: boolean;
    focusLocation?: boolean;
    draft?: DirectoryDraft;
    keepAddress?: boolean;
  }) => {
    cancelBrowse();
    const request = new AbortController();
    activeBrowse.current = request;
    const hidden = options?.showHidden ?? false;
    if (options?.toggleHidden) setShowHidden(hidden);
    setLoading(true);
    setBrowseError(null);
    setSubmitError(null);
    try {
      const next = await browseGatewayLocalDirectories(apiPort, options?.draft?.text ?? path, target,
        options?.draft?.basePath ?? options?.basePath, {
          filesystemRoot: options?.filesystemRoot,
          showHidden: hidden,
          workspaceAdd: true,
          signal: request.signal,
        });
      if (request.signal.aborted) return;
      focusLocationOnLoad.current = options?.focusLocation ?? false;
      setListing(next);
      setDraft(options?.draft && (options.keepAddress || next.missing)
        ? { ...options.draft, checked: true } : null);
      return next;
    } catch (error) {
      if (!request.signal.aborted) {
        if (options?.toggleHidden) setShowHidden(!hidden);
        setBrowseError(error);
      }
    } finally {
      if (!request.signal.aborted) setLoading(false);
    }
  }, [apiPort, cancelBrowse, target]);

  useEffect(() => {
    void loadDirectory();
  }, [loadDirectory]);

  function editAddress(text: string, composing: boolean) {
    cancelBrowse();
    const next = { text, basePath: draft ? draft.basePath : listing?.path, checked: false };
    setDraft(next);
    setLoading(false);
    setBrowseError(null);
    setSubmitError(null);
    if (text.trim() && !composing) {
      scheduledBrowse.current = setTimeout(() => {
        void loadDirectory(undefined, { draft: next, keepAddress: true, showHidden });
      }, 350);
    }
  }

  const pathInput = draft?.text ?? listing?.display_path ?? "";
  const missing = !draft || draft.checked ? listing?.missing : null;
  const showLoading = useDelayedBusy(loading);
  const busy = loading || submitting || confirming;
  const canSelect = !busy && !browseError && (draft ? !!draft.text.trim() : !!listing);
  async function selectCurrentFolder() {
    if (!canSelect) return;
    const selected = draft && !draft.checked
      ? await loadDirectory(undefined, { draft, showHidden })
      : listing;
    if (!selected) return;
    if (selected.missing) {
      setConfirming(true);
      return;
    }
    await submit({ path: selected.path, missing: false });
  }

  async function submit(selection: GatewayDirectorySelection) {
    setConfirming(false);
    setSubmitting(true);
    setSubmitError(null);
    try {
      await onSelect(selection);
    } catch (error) {
      setSubmitError(error);
    } finally {
      setSubmitting(false);
    }
  }

  const backLabel = t("gateway.workspaceAdd.backToDevices");
  const closeLabel = t("gateway.workspaceAdd.close");
  const parentLabel = t("gateway.workspaceAdd.parentDirectory");
  const homeLabel = t("gateway.workspaceAdd.homeDirectory");
  const rootLabel = t("gateway.workspaceAdd.filesystemRoot");
  const goLabel = t("gateway.workspaceAdd.goToPath");
  const error = browseError ?? submitError;

  return (
    <ModalDialog className="workspace-dialog workspace-add-panel" aria-label={title}
      busy={submitting} onClose={onClose} dismissOnBackdrop initialFocus=".workspace-add-path input">
      <header className="workspace-add-header">
        {onBack ? <TooltipButton type="button" className="workspace-add-icon-button" aria-label={backLabel}
          tooltip={backLabel} disabled={submitting || confirming} onClick={onBack}>
          <span className="codicon codicon-arrow-left" aria-hidden="true" />
        </TooltipButton> : null}
        <h2>{title}</h2>
        {locationLabel ? <span className="workspace-add-device">{locationLabel}</span> : null}
        <TooltipButton type="button" className="workspace-add-icon-button workspace-add-close"
          aria-label={closeLabel} tooltip={closeLabel} disabled={submitting} onClick={onClose}>
          <span className="codicon codicon-close" aria-hidden="true" />
        </TooltipButton>
      </header>

      <form className="workspace-add-toolbar" onSubmit={event => {
        event.preventDefault();
        if (!submitting && !confirming && draft?.text.trim()) void loadDirectory(undefined, { draft, showHidden });
      }}>
        <div className="workspace-add-shortcuts">
          <TooltipButton type="button" className="workspace-add-icon-button" aria-label={parentLabel}
            tooltip={parentLabel} disabled={busy || !listing?.parent_path}
            onClick={() => { if (listing?.parent_path) void loadDirectory(listing.parent_path, { showHidden }); }}>
            <span className="codicon codicon-arrow-up" aria-hidden="true" />
          </TooltipButton>
          <TooltipButton type="button" className="workspace-add-icon-button" aria-label={homeLabel}
            tooltip={homeLabel} disabled={busy} onClick={() => void loadDirectory(listing?.home_path, { showHidden })}>
            <span className="codicon codicon-home" aria-hidden="true" />
          </TooltipButton>
          <TooltipButton type="button" className="workspace-add-icon-button" aria-label={rootLabel}
            tooltip={rootLabel} disabled={busy} onClick={() => void loadDirectory(undefined, {
              filesystemRoot: true, basePath: listing?.path, showHidden,
            })}>
            <span className="codicon codicon-root-folder" aria-hidden="true" />
          </TooltipButton>
        </div>
        <div className="workspace-add-path">
          <input ref={pathField} data-public-value="" type="text" value={pathInput} readOnly={submitting || confirming} spellCheck={false}
            onChange={event => editAddress(event.target.value, (event.nativeEvent as InputEvent).isComposing)}
            onCompositionEnd={event => editAddress(event.currentTarget.value, false)}
            placeholder={t("gateway.workspaceAdd.pathPlaceholder")} aria-label={t("gateway.workspaceAdd.directoryAddress")}
            onKeyDown={event => {
              if (event.key === "Enter" && (event.nativeEvent.isComposing || event.keyCode === 229)) event.preventDefault();
            }} />
          {error ? <PanelFeedback summary={errorSummary(error)} message={connectionId
            ? t("gateway.workspaceDetails.directoryFailed", locationLabel ?? title, connectionId, errorDiagnostic(error))
            : errorDiagnostic(error)} /> : null}
          <TooltipButton type="submit" className="workspace-add-icon-button" aria-label={goLabel} tooltip={goLabel}
            disabled={submitting || confirming || !draft?.text.trim()}>
            <span className="codicon codicon-arrow-right" aria-hidden="true" />
          </TooltipButton>
        </div>
      </form>

      <div className="workspace-add-location">
        <h3 ref={locationHeading} tabIndex={-1}>
          <span className="codicon codicon-folder-opened" aria-hidden="true" />
          {listing?.name ?? (loading ? t("gateway.workspaceAdd.directoryLoading") : t("gateway.workspaceAdd.noFolderSelected"))}
        </h3>
        <label className="workspace-add-hidden-toggle">
            <input type="checkbox" checked={showHidden} disabled={busy || !listing || Boolean(draft && !draft.checked)}
            onChange={event => {
              if (listing) void loadDirectory(listing.path, {
                draft: draft ?? undefined, keepAddress: true, showHidden: event.currentTarget.checked, toggleHidden: true,
              });
            }} />
          {t("gateway.workspaceAdd.showHiddenDirectories")}
        </label>
      </div>

      {missing && !error && !submitting && confirming ? <div className="workspace-add-state workspace-add-path-status" role="status">
        {t("gateway.workspaceAdd.confirmCreateDirectory", missing.display_path)}
      </div> : null}

      <div className="workspace-add-results workspace-add-folders" ref={results} aria-busy={loading}>
        {listing?.volumes.length ? (
          <div className="workspace-add-volumes" role="group" aria-label={t("gateway.workspaceAdd.drives")}>
            {listing.volumes.map(volume => (
              <button type="button" key={volume.path} className="workspace-add-row" disabled={busy}
                onClick={() => void loadDirectory(volume.path, { focusLocation: true, showHidden })}>
                <span className="codicon codicon-device-desktop" aria-hidden="true" />
                <span>{volume.name}</span>
                <span className="codicon codicon-chevron-right" aria-hidden="true" />
              </button>
            ))}
          </div>
        ) : null}
        {listing?.entries.map(entry => (
          <button type="button" key={entry.name} className="workspace-add-row" disabled={busy}
            onClick={() => void loadDirectory(entry.path, { focusLocation: true, showHidden })}>
            <span className="codicon codicon-folder" aria-hidden="true" />
            <span>{entry.name}</span>
            <span className="codicon codicon-chevron-right" aria-hidden="true" />
          </button>
        ))}
        {listing && listing.entries.length === 0 && !loading ? (
          <div className="workspace-add-state">{t("gateway.workspaceAdd.noSubdirectories")}</div>
        ) : null}
        {listing?.truncated && !loading ? (
          <div className="workspace-add-state">{t("gateway.workspaceAdd.truncated", listing.limit)}</div>
        ) : null}
      </div>

      <footer className="workspace-add-footer">
        <span className="workspace-add-progress" role="status">
          {submitting ? t("gateway.workspaceAdd.adding") : showLoading ? t("gateway.workspaceAdd.directoryLoading")
            : !error && !confirming && missing ? t("gateway.workspaceAdd.missingDirectory", missing.display_path) : null}
        </span>
        {confirming && missing ? <div className="workspace-dialog-actions">
          <button type="button" onClick={() => { setConfirming(false); pathField.current?.focus(); }}>
            {t("gateway.workspaceAdd.backToPath")}
          </button>
          <button ref={confirmButton} type="button" className="workspace-dialog-primary"
            onClick={() => void submit({ path: missing.path, missing: true })}>
            {confirmMissingLabel}
          </button>
        </div> : <div className="workspace-dialog-actions">
          <button type="button" disabled={submitting} onClick={onClose}>{t("gateway.workspaceAdd.cancel")}</button>
          <button type="button" disabled={!canSelect} className="workspace-dialog-primary"
            onClick={() => void selectCurrentFolder()}>{selectLabel}</button>
        </div>}
      </footer>
    </ModalDialog>
  );
}
