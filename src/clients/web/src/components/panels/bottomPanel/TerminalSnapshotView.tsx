import type { WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import ListFeedback from "../../feedback/ListFeedback";
import { createContext, useContext, useEffect, useRef, useState } from "react";
import type { ITheme, Terminal } from "@xterm/xterm";
import { t } from "../../../../../shared/core/i18n/index.js";
import { getWorkspaceResource } from "../../../api/workspaceResources";
import { loadTerminalRuntime } from "../../../runtime/terminal";
import { errorMessage } from "../../../utils/errorMessage";
import { replayTerminalSnapshot } from "../../../../../shared/web-ui/attach/terminal/terminalSnapshot.js";

export const TerminalThemeContext = createContext<ITheme>({});

function historyOutput(text: string): string {
  // 保留光标移动、擦除与前景样式；历史画面统一使用当前面板底色。
  return text.replace(/(\x1b\[|\x9b)([\d:;]+)m/g, (_, csi: string, attributes: string) => {
    const values = attributes.split(";");
    const foreground: string[] = [];
    for (let index = 0; index < values.length; index++) {
      const [code, mode] = values[index]!.split(":");
      const sgr = Number(code);
      let end = index + 1;
      if ((sgr === 38 || sgr === 48 || sgr === 58) && mode === undefined) {
        const parts = values[end]?.split(":");
        if (parts?.[0] === "2" || parts?.[0] === "5") {
          end += parts.length > 1 ? 1 : parts[0] === "2" ? 4 : 2;
        }
      }
      if (!(sgr === 7 || sgr === 48 || sgr >= 40 && sgr <= 47 || sgr >= 100 && sgr <= 107)) {
        foreground.push(...values.slice(index, end));
      }
      index = end - 1;
    }
    return foreground.length ? csi + foreground.join(";") + "m" : "";
  });
}

/** 只读回放终端快照，不连接 PTY，也不向后台发送输入或尺寸变更。 */
export function TerminalSnapshotView({ apiPort, workspaceId, resourceId }: {
  apiPort: number; workspaceId: WorkspaceRequestSelection; resourceId: string;
}) {
  const host = useRef<HTMLDivElement>(null);
  const terminalRef = useRef<Terminal>();
  const terminalTheme = useContext(TerminalThemeContext);
  const themeRef = useRef(terminalTheme);
  themeRef.current = terminalTheme;
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<"loading" | "empty" | "ready" | { error: string }>("loading");
  useEffect(() => {
    const abort = new AbortController();
    const container = host.current!;
    let terminal: Terminal | undefined;
    let resizeObserver: ResizeObserver | undefined;
    setState("loading");
    void getWorkspaceResource(apiPort, workspaceId, resourceId, abort.signal).then(async resource => {
      const metadata = resource.metadata;
      if (!metadata || typeof metadata.display_buffer !== "string") {
        if (!abort.signal.aborted) setState("empty");
        return;
      }
      const runtime = await loadTerminalRuntime();
      if (abort.signal.aborted) return;
      const owner = container.ownerDocument;
      const stylesheet = owner.createElement("style");
      stylesheet.textContent = runtime.stylesheet;
      container.append(stylesheet);
      terminal = new runtime.Terminal({
        cols: typeof metadata.cols === "number" ? metadata.cols : undefined,
        rows: typeof metadata.rows === "number" ? metadata.rows : undefined,
        disableStdin: true, cursorInactiveStyle: "none", convertEol: true,
        allowProposedApi: true, allowTransparency: true,
        minimumContrastRatio: 4.5,
        scrollbar: { width: 10 },
        fontFamily: owner.defaultView!.getComputedStyle(container).fontFamily, fontSize: 14,
        theme: themeRef.current,
      });
      terminalRef.current = terminal;
      const fitAddon = new runtime.FitAddon();
      terminal.loadAddon(fitAddon);
      terminal.loadAddon(new runtime.Unicode11Addon());
      terminal.unicode.activeVersion = "11";
      terminal.open(container);
      await replayTerminalSnapshot(terminal, metadata, metadata.display_buffer, { signal: abort.signal, transform: historyOutput });
      if (abort.signal.aborted) return;
      terminal.write("\x1b[?25l");
      fitAddon.fit();
      resizeObserver = new ResizeObserver(() => fitAddon.fit());
      resizeObserver.observe(container);
      terminal.scrollToBottom();
      setState("ready");
    }).catch((error: unknown) => { if (!abort.signal.aborted) setState({ error: errorMessage(error) }); });
    return () => { abort.abort(); resizeObserver?.disconnect(); terminalRef.current = undefined; terminal?.dispose(); container.replaceChildren(); };
  }, [apiPort, workspaceId, resourceId, attempt]);
  useEffect(() => {
    // 沿原 xterm 的更新入口重绘已有缓冲，不因主题变化重新读取或回放输出。
    if (terminalRef.current) terminalRef.current.options.theme = terminalTheme;
  }, [terminalTheme]);
  return <section className="terminal-panel-final-output" aria-label={t("bottom.terminal.output")} aria-busy={state === "loading"}>
    {typeof state === "object" && <ListFeedback kind="error" message={state.error} retry={() => setAttempt(n => n + 1)} />}
    {state === "empty" && <ListFeedback kind="empty" icon="terminal" message={t("bottom.terminal.noSnapshot")} />}
    <div className="terminal-panel-output-screen" ref={host} />
  </section>;
}
