import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { useCallback, useEffect, useState } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import ModalDialog from "../../overlays/ModalDialog";
import { createGatewayDeviceConnection, listGatewayDeviceAccessAddresses } from "../../../gatewayApi";
import type { CreatedGatewayDeviceConnection, GatewayDeviceAccessAddress } from "../../../types/backend";
import { copyTextToClipboard } from "../../../utils/clipboard";
import { errorMessage } from "../../../utils/errorMessage";
import { formatLocalDateTime } from "../../../utils/format";

interface GatewayConnectionDialogProps {
  open: boolean; apiPort: number; onClose: () => void; onDeviceConnectionsChanged: () => void;
}
function connectionInfoText(result: CreatedGatewayDeviceConnection): string {
  return JSON.stringify(
    {
      gateway_url: result.connection_info.gateway_url,
      federation_token: result.connection_info.federation_token,
      request_header: result.connection_info.request_header,
      manifest_url: result.connection_info.manifest_url,
      workspaces_url: result.connection_info.workspaces_url,
      expires_at: result.connection.credential_expires_at,
    },
    null,
    2,
  );
}

export default function GatewayConnectionDialog({ open, apiPort, onClose, onDeviceConnectionsChanged }: GatewayConnectionDialogProps) {
  const [page, setPage] = useState<'external-device' | 'device-info'>('external-device');
  const [deviceName, setDeviceName] = useState(() => t('gateway.connection.defaultDeviceName'));
  const [gatewayUrl, setGatewayUrl] = useState('');
  const [accessAddresses, setAccessAddresses] = useState<GatewayDeviceAccessAddress[]>([]);
  const [manualAddress, setManualAddress] = useState(false);
  const [createdDevice, setCreatedDevice] = useState<CreatedGatewayDeviceConnection | null>(null);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const loadDeviceAddresses = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await listGatewayDeviceAccessAddresses(apiPort);
      setAccessAddresses(result.items);
      setGatewayUrl(
        result.items.find((item) => !item.is_loopback)?.url
          ?? result.items[0]?.url
          ?? window.location.origin,
      );
    } catch (loadError) {
      setAccessAddresses([]);
      setError(errorMessage(loadError));
    } finally {
      setLoading(false);
    }
  }, [apiPort]);

  useEffect(() => {
    if (!open) return;
    setPage('external-device'); setCreatedDevice(null); setError(null); setCopied(false);
    void loadDeviceAddresses();
  }, [open, loadDeviceAddresses]);
  const createDevice = async () => {
    const normalizedName = deviceName.trim();
    if (!normalizedName) {
      setError(t("gateway.connection.deviceNameRequired"));
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const result = await createGatewayDeviceConnection(apiPort, {
        device_name: normalizedName,
        gateway_url: gatewayUrl.trim(),
      });
      setCreatedDevice(result);
      setPage("device-info");
      onDeviceConnectionsChanged();
    } catch (createError) {
      setError(errorMessage(createError));
    } finally {
      setSubmitting(false);
    }
  };

  const copyConnectionInfo = async () => {
    if (!createdDevice) return;
    try {
      await copyTextToClipboard(connectionInfoText(createdDevice));
      setCopied(true);
    } catch (copyError) {
      setError(errorMessage(copyError));
    }
  };

  if (!open) return null;

  const isLoopbackAddress = /(?:localhost|127\.0\.0\.1)(?::\d+)?$/i.test(
    (() => {
      try {
        return new URL(gatewayUrl).host;
      } catch {
        return "";
      }
    })(),
  );

  return <ModalDialog className="gateway-connection-dialog" labelledBy="gateway-device-dialog-title"
    initialFocus="input" busy={submitting} onClose={onClose} dismissOnBackdrop>
      <header className="modal-header"><h2 id="gateway-device-dialog-title">{t('gateway.inbound.addDevice')}</h2>
        <button type="button" disabled={submitting} onClick={onClose} aria-label={t('gateway.connection.cancel')}><span className="codicon codicon-close" /></button></header>
      <div className="modal-body">
        {error ? <p role="alert" className="failure-summary bt-error-notice">{failureSummary(error)}</p> : null}
          {page === "external-device" ? (
            <div className="gateway-device-form">
              <label>
                <span>{t("gateway.connection.deviceName")}</span>
                <input value={deviceName} onChange={(event) => setDeviceName(event.target.value)} disabled={submitting} />
              </label>
              <fieldset className="gateway-device-addresses">
                <legend>{t("gateway.connection.deviceAccessAddresses")}</legend>
                {accessAddresses.map((address) => (
                  <button
                    key={address.url}
                    type="button"
                    className={!manualAddress && gatewayUrl === address.url ? "selected" : undefined}
                    onClick={() => { setGatewayUrl(address.url); setManualAddress(false); }}
                    disabled={submitting}
                  >
                    <span className={`codicon codicon-${address.is_loopback ? "device-desktop" : "radio-tower"}`} aria-hidden="true" />
                    <span><strong>{address.label}</strong><small>{address.url}{address.is_loopback ? ` · ${t("gateway.connection.localOnly")}` : ` · ${t("gateway.connection.ensureNetworkReachable")}`}</small></span>
                    <span className={`codicon codicon-${!manualAddress && gatewayUrl === address.url ? "pass-filled" : "circle-large-outline"}`} aria-hidden="true" />
                  </button>
                ))}
                <button type="button" className={manualAddress ? "selected" : undefined} onClick={() => setManualAddress(true)} disabled={submitting}>
                  <span className="codicon codicon-edit" aria-hidden="true" />
                  <span><strong>{t("gateway.connection.manualAddress")}</strong><small>{t("gateway.connection.manualAddressHint")}</small></span>
                  <span className={`codicon codicon-${manualAddress ? "pass-filled" : "circle-large-outline"}`} aria-hidden="true" />
                </button>
              </fieldset>
              {manualAddress ? (
                <label><span>{t("gateway.connection.enterAccessAddress")}</span><input value={gatewayUrl} onChange={(event) => setGatewayUrl(event.target.value)} disabled={submitting} placeholder={t("gateway.connection.addressExample")} /></label>
              ) : null}
              {isLoopbackAddress ? (
                <div className="gateway-device-address-warning" role="status"><span className="codicon codicon-warning" aria-hidden="true" />{t("gateway.connection.loopbackWarning")}</div>
              ) : null}
              <div className="gateway-device-permission-note"><span className="codicon codicon-shield" aria-hidden="true" /><p><strong>{t("gateway.connection.accessScope")}</strong><small>{t("gateway.connection.accessScopeDetail")}</small></p></div>
              <button type="button" className="primary" disabled={loading || submitting || !deviceName.trim() || !gatewayUrl.trim()} onClick={() => void createDevice()}>{submitting ? t("gateway.connection.generating") : t("gateway.connection.generateConnectionInfo")}</button>
            </div>
          ) : null}

          {page === "device-info" && createdDevice ? (
            <div className="gateway-device-info">
              <div className="gateway-device-created"><span className="codicon codicon-pass-filled" aria-hidden="true" /><p><strong>{t("gateway.connection.deviceAuthorized", createdDevice.connection.device_name)}</strong><small>{t("gateway.connection.credentialExpiresAt", formatLocalDateTime(createdDevice.connection.credential_expires_at))}</small></p></div>
              <pre>{connectionInfoText(createdDevice)}</pre>
              <button type="button" className="primary" onClick={() => void copyConnectionInfo()}><span className={`codicon codicon-${copied ? "pass" : "copy"}`} aria-hidden="true" />{copied ? t("gateway.connection.copied") : t("gateway.connection.copyConnectionInfo")}</button>
            </div>
          ) : null}
      </div>
  </ModalDialog>;
}
