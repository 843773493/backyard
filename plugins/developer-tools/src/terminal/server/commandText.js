// 命令协议的纯文本解析；不持有Session、PTY、输出缓冲或运行状态。
import { TerminalPlainText } from "./output/terminalPlainText.js";

function normalizeTerminalLines(value) {
  return value.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
}

// 只有同一命令的开始/结束标记同时存在时，才交付完整标记对。
export function commandMarkersFromInput(data) {
  const startMatch = data.match(/__BACKYARD_CMD_START_([a-f0-9]+)__/);
  const doneMatch = data.match(/__BACKYARD_CMD_DONE_([a-f0-9]+)__/);
  if (!startMatch || !doneMatch || startMatch[1] !== doneMatch[1]) {
    return { startMarker: null, doneMarker: null };
  }
  return {
    startMarker: startMatch[0],
    doneMarker: doneMatch[0],
  };
}

// 输入标签取最后一个非空行并去掉首尾空白，不解析或执行shell语法。
export function lastNonEmptyInputLine(data) {
  // 不为被丢弃的行构造数组；长单行先走原生查询，避免两次逆向扫描。
  const trimmedInput = data.trimEnd();
  if (!trimmedInput.includes("\n") && !trimmedInput.includes("\r")) return trimmedInput.trimStart() || null;
  const lineStart = Math.max(trimmedInput.lastIndexOf("\n"), trimmedInput.lastIndexOf("\r")) + 1;
  return trimmedInput.slice(lineStart).trim() || null;
}

// 在归一换行并去除ANSI的副本中取最后匹配的退出码，不修改原始输出。
// doneMarker限定当前命令；缺省时按协议匹配，用于恢复记录中的状态推导。
export function latestCommandExitCode(buffer, doneMarker = null) {
  const markerPattern = doneMarker
    ? doneMarker.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")
    : "__BACKYARD_CMD_DONE_[a-f0-9]+__";
  const normalizedBuffer = normalizeTerminalLines(new TerminalPlainText().push(buffer));
  const pattern = new RegExp(`${markerPattern}:(\\d+)`, "g");
  let latestExitCodeText = null;
  let match;
  while ((match = pattern.exec(normalizedBuffer)) !== null) {
    latestExitCodeText = match[1];
  }
  return latestExitCodeText === null ? null : Number(latestExitCodeText);
}

export function commandStartWasPrinted(buffer, startMarker) {
  if (!startMarker || !buffer.includes(startMarker)) return false;
  const output = normalizeTerminalLines(new TerminalPlainText().push(buffer));
  const line = `${startMarker}\n`;
  return output.startsWith(line) || output.includes(`\n${line}`);
}
