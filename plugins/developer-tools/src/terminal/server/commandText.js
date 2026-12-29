// 输入标签取最后一个非空行并去掉首尾空白，不解析或执行shell语法。
export function lastNonEmptyInputLine(data) {
  // 不为被丢弃的行构造数组；长单行先走原生查询，避免两次逆向扫描。
  const trimmedInput = data.trimEnd();
  if (!trimmedInput.includes("\n") && !trimmedInput.includes("\r")) return trimmedInput.trimStart() || null;
  const lineStart = Math.max(trimmedInput.lastIndexOf("\n"), trimmedInput.lastIndexOf("\r")) + 1;
  return trimmedInput.slice(lineStart).trim() || null;
}
