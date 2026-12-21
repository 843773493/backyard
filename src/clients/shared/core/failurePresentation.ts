import { boundedFailureText } from '@backyard/plugin-sdk/failures';

/** 只投影默认可见文本；原原因及诊断继续由各 owner 保存。 */
export function failureSummary(message: string, operation?: string): string {
  const text = boundedFailureText(message).replace(/\s+/gu, ' ').trim();
  const full = operation ? `${operation}：${text}` : text;
  const points = Array.from(full);
  return points.length > 160 ? `${points.slice(0, 159).join('')}…` : full;
}

function failureRecord(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

/** 公开原因已由后端限制深度和大小。这里只读取约定字段，保留原因顺序。 */
export function failureDetails(message: string, details: unknown): string | undefined {
  const lines: string[] = [];

  function append(text: string, fields: Record<string, unknown> | undefined, indent: string) {
    const type = typeof fields?.error_type === 'string' ? boundedFailureText(fields.error_type) : '';
    const safeText = boundedFailureText(text);
    lines.push(indent + (type && indent ? `${type}: ` : '') + safeText.replaceAll('\n', '\n' + indent));
    if (typeof fields?.stage === 'string') lines.push(`${indent}stage: ${boundedFailureText(fields.stage)}`);
    const children = [fields?.cause, ...(Array.isArray(fields?.errors) ? fields.errors : [])];
    for (const child of children) {
      const cause = failureRecord(child);
      if (typeof cause?.message === 'string') append(cause.message, failureRecord(cause.details), indent + '  ');
    }
  }

  const fields = failureRecord(details);
  append(message, fields, '');
  if (fields?.truncated === true) lines.push('…');
  return lines.length > 1 || lines[0] !== failureSummary(message) ? lines.join('\n') : undefined;
}
