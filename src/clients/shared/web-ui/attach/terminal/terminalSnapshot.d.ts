import type { Terminal } from "@xterm/xterm";

export function replayTerminalSnapshot(
  terminal: Pick<Terminal, "resize" | "write">,
  snapshot: Record<string, unknown>,
  display: string,
  options?: { signal?: AbortSignal; transform?: (text: string) => string },
): Promise<void>;
