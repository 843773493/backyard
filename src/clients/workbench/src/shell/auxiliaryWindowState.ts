import { StorageScope, StorageTarget, type IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import type { IAuxiliaryWindowOpenOptions } from '../../upstream/src/vs/workbench/services/auxiliaryWindow/browser/auxiliaryWindowService.js';
import type { IEditorPartUIState } from '../../upstream/src/vs/workbench/browser/parts/editor/editorPart.js';

export interface AuxiliaryWindowIdentity {
  readonly gatewayId: string;
  readonly id: string;
}

export interface AuxiliaryWindowState extends IAuxiliaryWindowOpenOptions {
  readonly state: IEditorPartUIState;
  readonly backyardIdentity?: AuxiliaryWindowIdentity;
}

const closedKey = 'backyard.auxiliaryWindows.closed';

export function closedAuxiliaryWindows(storage: IStorageService): readonly AuxiliaryWindowState[] {
  return storage.getObject<AuxiliaryWindowState[]>(closedKey, StorageScope.WORKSPACE, []);
}

export function sameAuxiliaryWindow(left: AuxiliaryWindowIdentity | undefined, right: AuxiliaryWindowIdentity | undefined): boolean {
  return left?.gatewayId === right?.gatewayId && left?.id === right?.id;
}

export function rememberClosedAuxiliaryWindow(storage: IStorageService, state: AuxiliaryWindowState): void {
  // 只存原生编辑器快照；最多保留最近的 64 个命名窗口和一个临时窗口。
  const previous = closedAuxiliaryWindows(storage).filter(item => !sameAuxiliaryWindow(item.backyardIdentity, state.backyardIdentity));
  storage.store(closedKey, [state, ...previous].slice(0, 65), StorageScope.WORKSPACE, StorageTarget.MACHINE);
}

export function forgetClosedAuxiliaryWindow(storage: IStorageService, state: AuxiliaryWindowState): void {
  const previous = closedAuxiliaryWindows(storage);
  storage.store(closedKey, previous.filter(item => !sameAuxiliaryWindow(item.backyardIdentity, state.backyardIdentity)),
    StorageScope.WORKSPACE, StorageTarget.MACHINE);
}
