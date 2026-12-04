import { useEffect, useLayoutEffect, useRef, useState } from "react";
import ModalDialog from "../../overlays/ModalDialog";
import TooltipButton from "../../overlays/TooltipButton";
import { t } from "../../../../../shared/core/i18n/index.js";

import type { WorkspaceAddDialogProps } from "../WorkspaceAddDialog";
import { browseGatewayLocalDirectories } from "../../../gatewayApi";
import type { GatewayDirectoryList } from "../../../types/backend";
import { errorSummary } from "../../../utils/errorMessage";
import {
  buildWorkspaceAddGatewayChoices,
  type WorkspaceAddGatewayChoice,
} from "./gatewayChoices";

export default function WorkspaceAddDialogContent({
  apiPort,
  workspaces,
  onClose,
  onOpenConnectionManager,
  onAdd,
}: WorkspaceAddDialogProps) {
  const [device, setDevice] = useState<WorkspaceAddGatewayChoice | null>(null);
  const [listing, setListing] = useState<GatewayDirectoryList | null>(null);
  const [pathInput, setPathInput] = useState("");
  const [showHidden, setShowHidden] = useState(false);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [browseError, setBrowseError] = useState<unknown>(null);
  const [submitError, setSubmitError] = useState<unknown>(null);
  const requestSequence = useRef(0);
  const pathField = useRef<HTMLInputElement>(null);
  const locationHeading = useRef<HTMLHeadingElement>(null);
  const deviceList = useRef<HTMLDivElement>(null);
  const results = useRef<HTMLDivElement>(null);
  const focusLocationOnLoad = useRef(false);

  useEffect(() => () => { requestSequence.current += 1; }, []);
  useLayoutEffect(() => {
    if (!listing) return;
    if (results.current) results.current.scrollTop = 0;
    if (focusLocationOnLoad.current) locationHeading.current?.focus();
  }, [listing]);

  async function loadDirectory(target: WorkspaceAddGatewayChoice, path?: string, options?: {
    basePath?: string;
    filesystemRoot?: boolean;
    showHidden?: boolean;
    focusLocation?: boolean;
  }) {
    const request = ++requestSequence.current;
    if (options?.showHidden !== undefined) setShowHidden(options.showHidden);
    setLoading(true);
    setBrowseError(null);
    setSubmitError(null);
    try {
      const next = await browseGatewayLocalDirectories(apiPort, path, target.connectionId, options?.basePath, {
        filesystemRoot: options?.filesystemRoot,
        showHidden: options?.showHidden ?? showHidden,
      });
      if (request !== requestSequence.current) return;
      focusLocationOnLoad.current = options?.focusLocation ?? false;
      setListing(next);
      setPathInput("");
    } catch (error) {
      if (request === requestSequence.current) {
        setBrowseError(error);
        if (options?.showHidden !== undefined) setShowHidden(showHidden);
      }
    } finally {
      if (request === requestSequence.current) setLoading(false);
    }
  }

  useEffect(() => {
    if (device) pathField.current?.focus();
    else deviceList.current?.querySelector("button")?.focus();
  }, [device]);

  function selectDevice(target: WorkspaceAddGatewayChoice) {
    setDevice(target);
    setListing(null);
    setPathInput("");
    void loadDirectory(target);
  }

  function backToDevices() {
    requestSequence.current += 1;
    setDevice(null);
    setBrowseError(null);
    setLoading(false);
  }

  const busy = loading || submitting;
  const canAdd = !busy && !pathInput.trim() && !browseError;
  async function addCurrentFolder() {
    if (!device || !listing || !canAdd) return;
    setSubmitting(true);
    setSubmitError(null);
    try {
      await onAdd({
        gateway_connection_id: device.connectionId,
        root_path: listing.path,
        create_directory: false,
      });
      onClose();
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
    <ModalDialog className="workspace-dialog workspace-add-panel" labelledBy="workspace-add-title"
      busy={submitting} onClose={onClose} dismissOnBackdrop>
      <header className="workspace-add-header">
        {device ? (
          <TooltipButton type="button" className="workspace-add-icon-button" aria-label={backLabel}
            tooltip={backLabel} disabled={submitting} onClick={backToDevices}>
            <span className="codicon codicon-arrow-left" aria-hidden="true" />
          </TooltipButton>
        ) : null}
        <h2 id="workspace-add-title">{t(device ? "gateway.workspaceAdd.selectFolder" : "gateway.workspaceAdd.selectDevice")}</h2>
        {device ? <span className="workspace-add-device">{device.name}</span> : null}
        <TooltipButton type="button" className="workspace-add-icon-button workspace-add-close" aria-label={closeLabel}
          tooltip={closeLabel} disabled={submitting} onClick={onClose}>
          <span className="codicon codicon-close" aria-hidden="true" />
        </TooltipButton>
      </header>

      {!device ? (
        <>
          <div className="workspace-add-results" ref={deviceList}>
            {buildWorkspaceAddGatewayChoices(workspaces).map(choice => (
              <button type="button" key={choice.key} className="workspace-add-row"
                disabled={choice.status === "offline"} onClick={() => selectDevice(choice)}>
                <span className={`codicon codicon-${choice.kind === "local" ? "device-desktop" : "remote"}`} aria-hidden="true" />
                <span className="workspace-add-device-label">
                  <strong>{choice.name}</strong>
                  {choice.kind === "remote" ? <small>{choice.detail}</small> : null}
                </span>
                {choice.status === "offline" ? <small>{t("gateway.workspaceAdd.sshConnectionError")}</small> :
                  <span className="codicon codicon-chevron-right" aria-hidden="true" />}
              </button>
            ))}
          </div>
          <footer className="workspace-add-footer">
            <button type="button" className="workspace-add-connect" onClick={() => {
              onClose();
              onOpenConnectionManager();
            }}>
              <span className="codicon codicon-remote" aria-hidden="true" />
              {t("gateway.workspaceAdd.connectRemoteHost")}
            </button>
          </footer>
        </>
      ) : (
        <>
          <form className="workspace-add-toolbar" onSubmit={event => {
            event.preventDefault();
            if (!busy && pathInput.trim()) void loadDirectory(device, pathInput, { basePath: listing?.path });
          }}>
            <div className="workspace-add-shortcuts">
              <TooltipButton type="button" className="workspace-add-icon-button" aria-label={parentLabel}
                tooltip={parentLabel} disabled={busy || !listing?.parent_path}
                onClick={() => { if (listing?.parent_path) void loadDirectory(device, listing.parent_path); }}>
                <span className="codicon codicon-arrow-up" aria-hidden="true" />
              </TooltipButton>
              <TooltipButton type="button" className="workspace-add-icon-button" aria-label={homeLabel}
                tooltip={homeLabel} disabled={busy} onClick={() => void loadDirectory(device, listing?.home_path)}>
                <span className="codicon codicon-home" aria-hidden="true" />
              </TooltipButton>
              <TooltipButton type="button" className="workspace-add-icon-button" aria-label={rootLabel}
                tooltip={rootLabel} disabled={busy} onClick={() => void loadDirectory(device, undefined, {
                  filesystemRoot: true, basePath: listing?.path,
                })}>
                <span className="codicon codicon-root-folder" aria-hidden="true" />
              </TooltipButton>
            </div>
            <div className="workspace-add-path">
              <input ref={pathField} type="text" value={pathInput} readOnly={busy} spellCheck={false}
                onChange={event => setPathInput(event.target.value)}
                placeholder={t("gateway.workspaceAdd.pathPlaceholder")} aria-label={t("gateway.workspaceAdd.directoryAddress")}
                onKeyDown={event => {
                  if (event.key === "Enter" && (event.nativeEvent.isComposing || event.keyCode === 229)) event.preventDefault();
                }} />
              <TooltipButton type="submit" className="workspace-add-icon-button" aria-label={goLabel} tooltip={goLabel}
                disabled={busy || !pathInput.trim()}>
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
              <input type="checkbox" checked={showHidden} disabled={busy || !listing}
                onChange={event => {
                  if (listing) void loadDirectory(device, listing.path, { showHidden: event.target.checked });
                }} />
              {t("gateway.workspaceAdd.showHiddenDirectories")}
            </label>
          </div>

          {error ? <div className="workspace-dialog-error workspace-add-error" role="alert">
            {errorSummary(error)}
          </div> : null}

          <div className="workspace-add-results workspace-add-folders" ref={results} aria-busy={loading}>
            {listing?.volumes.length ? (
              <div className="workspace-add-volumes" role="group" aria-label={t("gateway.workspaceAdd.drives")}>
                {listing.volumes.map(volume => (
                  <button type="button" key={volume.path} className="workspace-add-row" disabled={busy}
                    onClick={() => void loadDirectory(device, volume.path, { focusLocation: true })}>
                    <span className="codicon codicon-device-desktop" aria-hidden="true" />
                    <span>{volume.name}</span>
                    <span className="codicon codicon-chevron-right" aria-hidden="true" />
                  </button>
                ))}
              </div>
            ) : null}
            {listing?.entries.map(entry => (
              <button type="button" key={entry.name} className="workspace-add-row" disabled={busy}
                onClick={() => void loadDirectory(device, entry.path, { focusLocation: true })}>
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
              {loading ? t("gateway.workspaceAdd.directoryLoading") : submitting ? t("gateway.workspaceAdd.adding") : null}
            </span>
            <div className="workspace-dialog-actions">
              <button type="button" disabled={submitting} onClick={onClose}>{t("gateway.workspaceAdd.cancel")}</button>
              <button type="button" disabled={!listing || !canAdd} className="workspace-dialog-primary"
                onClick={() => void addCurrentFolder()}>
                {t("gateway.workspaceAdd.addWorkspace")}
              </button>
            </div>
          </footer>
        </>
      )}
    </ModalDialog>
  );
}
