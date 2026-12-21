// 展示态删除包含协议标记的整行；其余行保留原换行与ANSI，原始buffer不变。
/**
 * @param {string} buffer
 * @param {(start: number, end: number) => void} [onRemovedLine]
 */
export function stripCommandMarkerLines(buffer, onRemovedLine) {
  const markers = /__BACKYARD_CMD_(?:START|DONE)_/g;
  const retained = [];
  let retainedStart = 0;
  let match;
  while ((match = markers.exec(buffer)) !== null) {
    const lineStart = buffer.lastIndexOf("\n", match.index) + 1;
    retained.push(buffer.slice(retainedStart, lineStart));
    const lineEnd = buffer.indexOf("\n", match.index);
    retainedStart = lineEnd === -1 ? buffer.length : lineEnd + 1;
    onRemovedLine?.(lineStart, retainedStart);
    // 跳过整条标记行及其换行；同一行多个标记只处理一次，单独的CR仍属于行正文。
    markers.lastIndex = retainedStart;
  }
  // 无标记时不拆行；有标记时只拼接保留区间，避免为所有普通行分配数组项。
  if (retainedStart === 0) return buffer;
  retained.push(buffer.slice(retainedStart));
  return retained.join("");
}
