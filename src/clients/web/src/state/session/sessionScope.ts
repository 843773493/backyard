/** 会话作用域键的工作区前缀；按工作区汇总状态时不必解析键内容。 */
export function sessionScopeKeyPrefix(workspaceId: string | null | undefined): string {
  return `${encodeURIComponent(workspaceId?.trim() || "workspace")}::`;
}

/** 构造跨工作区唯一的会话前端作用域键。 */
export function sessionScopeKey(
  workspaceId: string | null | undefined,
  sessionId: string,
): string {
  return `${sessionScopeKeyPrefix(workspaceId)}${sessionId}`;
}

export function parseSessionScopeKey(value: string): {
  workspaceId: string;
  sessionId: string;
} {
  const separatorIndex = value.indexOf("::");
  if (separatorIndex <= 0 || separatorIndex === value.length - 2) {
    throw new Error(`会话作用域键格式无效: ${value}`);
  }
  return {
    workspaceId: decodeURIComponent(value.slice(0, separatorIndex)),
    sessionId: value.slice(separatorIndex + 2),
  };
}
