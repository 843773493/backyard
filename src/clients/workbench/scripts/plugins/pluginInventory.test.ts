import { expect, test } from 'bun:test';
import { PluginBinding, PluginInventoryResultDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { channelNames, gatewayRuntimePackages, comparePluginUpdateCandidates, installedPluginGroups, installedThemes, pluginDisplayVersion } from '../../src/extensions/packages/pluginInventory.js';

function inventory(versions: string[]) {
  return PluginInventoryResultDTO.fromPartial({ packages: versions.map(version => ({ manifest: {
    package_id: 'developer-tools', name: 'Developer Tools', version,
    plugins: ['terminal', 'browser'].map(id => ({ id, name: id, instance_scope: 'workspace' })),
  } })) });
}
function binding(plugin_id: string, package_version: string) {
  return PluginBinding.fromPartial({ package_id: 'developer-tools', plugin_id, package_version, enabled: true });
}

test('多版本库存只形成一组；同包插件分别选择自己的绑定版本', () => {
  const source = inventory(['0.1.0', '0.2.0-dev.1', '0.2.0']);
  const groups = installedPluginGroups(source, [binding('terminal', '0.1.0'), binding('browser', '0.2.0-dev.1')], 'workspace');
  expect(groups).toHaveLength(1);
  expect(groups[0].plugins.map(item => [item.plugin.id, item.manifest.version])).toEqual([
    ['terminal', '0.1.0'], ['browser', '0.2.0-dev.1'],
  ]);
  expect(groups[0].versions.map(item => item.version)).toEqual(['0.2.0', '0.2.0-dev.1', '0.1.0']);
  expect(source.packages.map(item => item.manifest?.version)).toEqual(['0.1.0', '0.2.0-dev.1', '0.2.0']);
});

test('未绑定时使用最新适用版本，绑定版本丢失时不冒充其它版本', () => {
  const groups = installedPluginGroups(inventory(['0.1.0', '0.2.0']), [binding('terminal', '0.0.9')], 'workspace');
  expect(groups[0].plugins.map(item => [item.plugin.id, item.manifest.version])).toEqual([['browser', '0.2.0']]);
  expect(installedPluginGroups(inventory(['0.1.0']), [], 'gateway')[0].plugins).toHaveLength(0);
});

test('新版本已移除的插件仍从原绑定声明展示，不被最新版覆盖', () => {
  const source = inventory(['0.1.0', '0.2.0']);
  source.packages[1].manifest!.plugins = source.packages[1].manifest!.plugins.filter(plugin => plugin.id !== 'terminal');
  const groups = installedPluginGroups(source, [binding('terminal', '0.1.0')], 'workspace');
  expect(groups[0].plugins.find(item => item.plugin.id === 'terminal')?.manifest.version).toBe('0.1.0');
});

test('主题按最新包合并，数字版本及构建编号排序，删除贡献不从历史包回退', () => {
  const latest = '1.0.12+10';
  const source = PluginInventoryResultDTO.fromPartial({ packages: ['1.0.9', '1.0.12+2', latest, '1.0.11'].map(version => ({
    manifest: { package_id: 'lake', version, plugins: [{ id: 'lake', instance_scope: 'gateway',
      contributes: { themes: [{ id: 'light', name: 'Lake' }, ...(version === latest ? [] : [{ id: 'retired', name: 'Old' }])] } }] },
  })) });
  const themes = installedThemes(source, 'gateway-a');
  expect(themes).toHaveLength(1);
  expect(themes[0].version).toBe(latest);
  expect(themes[0].selection).toEqual({ gateway_id: 'gateway-a', package_id: 'lake', plugin_id: 'lake', theme_id: 'light' });
  source.packages.find(item => item.manifest?.version === latest)!.manifest!.plugins = [];
  expect(installedThemes(source, 'gateway-a')).toEqual([]);
});

test('内容指纹不参与内置版本新旧判断，也不替换真正更高的插件版本', () => {
  for (const [prefix, length, label] of [['0.2.0+bundle.', 32, '0.2.0'], ['0.2.0-dev.', 64, '0.2.0-dev']] as const) {
    const current = prefix + 'a'.repeat(length);
    const previous = prefix + 'f'.repeat(length);
    const source = inventory([previous, current]);
    source.packages[0].bundled_state = 'historical';
    source.packages[1].bundled_state = 'current';
    const [group] = installedPluginGroups(source, [binding('terminal', previous)], 'workspace');
    expect(group.manifest.version).toBe(current);
    expect(group.bundledVersion).toBe(current);
    expect(group.historicalVersions.has(previous)).toBe(true);
    expect(group.plugins.map(item => [item.plugin.id, item.manifest.version])).toEqual([['terminal', previous], ['browser', current]]);
    expect(pluginDisplayVersion(current)).toBe(label);
    expect(comparePluginUpdateCandidates({ version: current, bundledCurrent: true }, { version: previous })).toBeLessThan(0);
    expect(comparePluginUpdateCandidates({ version: current }, { version: previous })).toBe(0);
    expect(comparePluginUpdateCandidates({ version: current, bundledCurrent: true }, { version: '0.3.0' })).toBeGreaterThan(0);
  }
});

test('发行通道制品与两个独立插件按包和版本关联，不依赖实例、账号和绑定', () => {
  const manifest = (id: string, version: string, platforms: string[]) => ({
    package_id: id, version, plugins: [{ id: 'channels', instance_scope: 'gateway',
      contributes: { channels: platforms.map(name => ({ name })) } }],
  });
  const current = manifest('first', '2.0.0', ['QQ', '飞书']);
  const source = PluginInventoryResultDTO.fromPartial({
    runtime_catalog: { items: [{ manifest: current, digest: 'digest' }] },
    packages: [{ manifest: manifest('second', '1.0.0', ['Example']) }],
  });
  expect(gatewayRuntimePackages(source)[0].installed).toBe(false);
  expect(installedPluginGroups(source, [], 'gateway')).toHaveLength(1);
  source.packages.push(...PluginInventoryResultDTO.fromPartial({ packages: [
    { manifest: manifest('first', '1.0.0', ['QQ']) }, { manifest: current },
  ] }).packages);
  expect(gatewayRuntimePackages(source)[0].installed).toBe(true);
  const groups = installedPluginGroups(source, [], 'gateway');
  expect(groups.map(group => channelNames(group.plugins[0].plugin))).toEqual(['Example', 'QQ · 飞书']);
  source.packages.pop();
  expect(gatewayRuntimePackages(source)[0].installed).toBe(false);
  expect(installedPluginGroups(source, [], 'gateway')[1].manifest.version).toBe('1.0.0');
});
