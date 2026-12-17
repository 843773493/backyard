import { expect, test } from 'bun:test';
import { failureDetails, failureSummary } from './failurePresentation';

test('摘要只投影单行安全原因，不改变原公开文本或切坏非 BMP 字符', () => {
  const message = `原原因\n api_key=private-key ${'😀'.repeat(200)}`;
  const summary = failureSummary(message, '读取');
  expect(summary.startsWith('读取：原原因 api_key=[redacted]')).toBe(true);
  expect(Array.from(summary)).toHaveLength(160);
  expect(summary).not.toContain('\n');
  expect(summary).not.toMatch(/[\uD800-\uDFFF]/u);
  expect(message).toContain('private-key');
  expect(message).toContain('\n');
});

test('详情保留已公开的嵌套原因和并列失败，忽略其它字段', () => {
  const details = {
    stage: 'agent_execution',
    cause: {
      message: '连接失败',
      details: { error_type: 'APIConnectionError', cause: { message: '未提供错误文本', details: { error_type: 'ConnectError' } } },
    },
    errors: [{ message: '其次失败', details: { error_type: 'TimeoutError' } }],
    ignored: '不展示无关字段',
    truncated: true,
  };
  expect(failureDetails('执行失败', details)).toBe([
    '执行失败', 'stage: agent_execution', '  APIConnectionError: 连接失败', '    ConnectError: 未提供错误文本',
    '  TimeoutError: 其次失败', '…',
  ].join('\n'));
  expect(failureDetails('历史错误', { error_type: 'RuntimeError' })).toBeUndefined();
});

test('没有原因结构的历史错误仍可展开摘要省略的内容', () => {
  const message = `${'长'.repeat(180)}\n末尾原因 password=private`;
  expect(failureSummary(message)).not.toContain('末尾原因');
  expect(failureDetails(message, undefined)).toBe(`${'长'.repeat(180)}\n末尾原因 password=[redacted]`);
});
