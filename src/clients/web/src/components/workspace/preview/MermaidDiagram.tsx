import { useEffect, useId, useState } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import { loadMermaid } from "../../../runtime/mermaid";
import { errorMessage } from "../../../utils/errorMessage";

export default function MermaidDiagram({ source }: { source: string }) {
  const reactId = useId();
  const diagramId = `workspace-mermaid-${reactId.replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const [result, setResult] = useState<{ source: string; svg: string } | { source: string; error: string }>();
  const pending = result?.source !== source;

  useEffect(() => {
    let cancelled = false;
    void loadMermaid()
      .then((mermaid) => mermaid.render(diagramId, source))
      .then((result) => {
        if (!cancelled) {
          setResult({ source, svg: result.svg });
        }
      })
      .catch((renderError: unknown) => {
        if (!cancelled) {
          setResult({ source, error: errorMessage(renderError) });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [diagramId, source]);

  if (!pending && "error" in result) {
    return <div className="workspace-markdown-mermaid-error bkyd-error-notice" role="alert">
      <strong>{t("workspace.markdown.mermaid.renderFailed")}</strong>
      <pre>{result.error}</pre>
      <details><summary>{t("workspace.markdown.mermaid.source")}</summary><pre>{source}</pre></details>
    </div>;
  }
  return <div className="workspace-markdown-mermaid" aria-busy={pending}>
    {pending && <div className="workspace-markdown-mermaid-loading" role="status">{t("workspace.markdown.mermaid.rendering")}</div>}
    {result && "svg" in result && <div style={{ visibility: pending ? "hidden" : undefined }}
      dangerouslySetInnerHTML={{ __html: result.svg }} />}
  </div>;
}
