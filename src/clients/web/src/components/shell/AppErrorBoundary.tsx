import CopyButton from '../feedback/CopyButton.js';
import {
  Component,
  type ContextType,
  type ReactNode,
} from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { errorDiagnostic, errorSummary } from "../../utils/errorMessage";
import { ComposerDiagnosticsContext } from "../composer/ComposerDiagnosticsContext";

interface AppErrorBoundaryProps {
  children: ReactNode;
  onDiagnostic?: (message: string) => void;
}

interface AppErrorBoundaryState {
  error: Error | null;
}

export default class AppErrorBoundary extends Component<
  AppErrorBoundaryProps,
  AppErrorBoundaryState
> {
  static contextType = ComposerDiagnosticsContext;
  declare context: ContextType<typeof ComposerDiagnosticsContext>;
  state: AppErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): AppErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error) {
    const diagnostic = errorDiagnostic(error);
    try { (this.props.onDiagnostic ?? this.context)(diagnostic); }
    catch { console.error(diagnostic); }
  }

  render() {
    if (!this.state.error) {
      return this.props.children;
    }

    return (
      <main className="app-fatal-error" role="alert">
        <div className="app-fatal-error-card bkyd-error-notice">
          <h1>{t("shell.renderFailed")}</h1>
          <p>{t("shell.renderFailedDetail")}</p>
          <p className="app-fatal-error-summary">{errorSummary(this.state.error)}</p>
          <details>
            <summary className="bkyd-error-action">{t("shell.diagnostic")}</summary>
            <pre>{errorDiagnostic(this.state.error)}</pre>
          </details>
          <CopyButton className="bkyd-error-action" label={t("shell.copyDiagnostic")} text={errorDiagnostic(this.state.error)} />
          <button type="button" className="bkyd-error-action" onClick={() => window.location.reload()}>
            {t("shell.reload")}
          </button>
        </div>
      </main>
    );
  }
}
