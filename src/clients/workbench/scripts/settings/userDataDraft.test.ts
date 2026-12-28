import { expect, test } from 'bun:test';
import { readUserData, remoteLabel } from '../../src/settings/management/userDataDraft.js';

const parent = {
  shared_source: { gateway_id: 'B', connection_id: 'via-B' },
  memory: { enabled: true }, skills: { enabled: false }, instructions: { enabled: true },
};
const local = { gateway_id: null, connection_id: null };

test('显式父链跳过内置层时，读取配置服务提供的该来源投影', () => {
  expect(readUserData({}, undefined, parent).selection).toEqual(parent.shared_source);
  expect(() => readUserData({}, undefined, {})).toThrow('无法读取用户数据来源');
});

test('旧来源键和新旧混用均报告替换路径，本机附连接不能冒充有效草稿', () => {
  for (const overrides of [{ source: local }, { source: local, shared_source: parent.shared_source }]) {
    expect(() => readUserData(overrides, parent, parent)).toThrow(/user_data\.source.*user_data\.shared_source/);
  }
  expect(() => readUserData({ shared_source: { gateway_id: null, connection_id: 'via-B' } }, parent, parent))
    .toThrow('无法读取用户数据来源');
});

test('同名连接即使尾部相同也能在名称截断前区分，普通连接仅显示名称', () => {
  const remotes = ['first-12345678', 'second-12345678', 'third-87654321'].map(gateway_connection_id =>
    ({ gateway_id: 'B', name: '开发机', gateway_connection_id }));
  const labels = remotes.map(item => remoteLabel(item, remotes));
  expect(new Set(labels.map(label => label.split(' · ')[0])).size).toBe(3);
  expect(labels[2]).toBe('87654321 · 开发机');
  const localName = { gateway_id: 'C', name: '本机' };
  expect(remoteLabel(localName, [localName])).not.toBe('本机');
  expect(remoteLabel(remotes[0], [remotes[0]])).toBe('开发机');
});
