import { createDecorator } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { InstantiationType, registerSingleton } from '../../upstream/src/vs/platform/instantiation/common/extensions.js';
import type { SourceSettings } from './sources/editor.js';
import type { GatewayRequestTarget } from '../../../web/src/api/workspaceIdentity.js';

export interface TargetSettingsLocation extends GatewayRequestTarget {
  readonly version: 2;
  readonly source_key: string;
  readonly name: string;
}

/** 每个原 SettingsEditor 只消费自己的来源投影，不修改窗口配置 registry。 */
export const ITargetSettingsContext = createDecorator<ITargetSettingsContext>('backyardTargetSettingsContext');
export interface ITargetSettingsContext {
  readonly _serviceBrand: undefined;
  target: SourceSettings | undefined;
}
class WindowSettingsContext implements ITargetSettingsContext {
  declare readonly _serviceBrand: undefined;
  readonly target = undefined;
}
registerSingleton(ITargetSettingsContext, WindowSettingsContext, InstantiationType.Delayed);
