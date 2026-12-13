/**
 * 按实际 PTY 尺寸回放正文。上一段的光标指令执行完毕后才能改变尺寸。
 * @param {{resize(cols: number, rows: number): void, write(data: string, done: () => void): void}} terminal
 * @param {Record<string, unknown>} snapshot
 * @param {string} display
 * @param {{signal?: AbortSignal, transform?: (text: string) => string}} [options]
 */
export async function replayTerminalSnapshot(terminal, snapshot, display, { signal, transform } = {}) {
  let cols = snapshot.cols;
  let rows = snapshot.rows;
  let offset = 0;
  let reset = "\x1bc";
  const dimensions = Array.isArray(snapshot.display_dimensions) ? snapshot.display_dimensions : [];
  const write = async (end) => {
    if (signal?.aborted) return;
    if (typeof cols === "number" && typeof rows === "number") terminal.resize(cols, rows);
    const text = display.slice(offset, end);
    await new Promise(resolve => terminal.write(reset + (transform ? transform(text) : text), () => resolve(undefined)));
    offset = end;
    reset = "";
  };
  for (const size of dimensions) {
    if (size.offset > offset) await write(size.offset);
    if (signal?.aborted) return;
    cols = size.cols;
    rows = size.rows;
  }
  await write(display.length);
}
