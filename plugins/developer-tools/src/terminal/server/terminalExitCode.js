// 终端退出码的单一归一入口。
// Windows 的 32 位退出码在原生层可能以 int32 负数出现（0xC000013A → -1073741510）；
// 记录与协议统一按无符号 32 位保存。旧记录用 -1 表示未知退出码，恢复时归一为 null，
// 不为未知退出发明数值。
export function normalizeExitCode(exitCode) {
  if (typeof exitCode !== "number" || !Number.isInteger(exitCode)) return null;
  if (exitCode === -1) return null;
  return exitCode < 0 ? exitCode >>> 0 : exitCode;
}
