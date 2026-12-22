import { t } from '../../../../shared/core/i18n/index.js';
import CopyButton from '../../../../web/src/components/feedback/CopyButton.js';
import ModalDialog from '../../../../web/src/components/overlays/ModalDialog.js';

export default function NavigationDiagnosticDialog({ title, detail, onClose }: {
  title: string; detail: string; onClose: () => void;
}) {
  return <ModalDialog className="workspace-dialog navigation-diagnostic-dialog" aria-label={title}
    initialFocus=".workspace-dialog-icon-button:last-of-type" onClose={onClose}>
    <header className="workspace-dialog-header dialog-heading">
      <h2>{title}</h2>
      <CopyButton iconOnly className="workspace-dialog-icon-button" label={t('thread.status.copyErrorDetails')} text={detail} />
      <button type="button" className="workspace-dialog-icon-button" aria-label={t('navigation.diagnostic.close')}
        onClick={onClose}><span className="codicon codicon-close" aria-hidden="true" /></button>
    </header>
    <pre className="dialog-scroll-body" tabIndex={0}>{detail}</pre>
  </ModalDialog>;
}
