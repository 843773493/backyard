import { join } from 'node:path';

export const auxiliaryWindowSourcePaths = [
  'src/vs/workbench/services/editor/common/editorGroupsService.ts',
  'src/vs/workbench/browser/parts/editor/auxiliaryEditorPart.ts',
  'src/vs/workbench/browser/parts/editor/editorParts.ts',
];

/** 继续使用原生的组快照和关闭逻辑，只增加窗口标识与关闭前的本机快照。 */
export function transformAuxiliaryWindows(root, path, source, replaceOnce) {
  const state = JSON.stringify(join(root, 'src/shell/auxiliaryWindowState.js'));
  const isFile = index => path === join(root, 'upstream', auxiliaryWindowSourcePaths[index]);
  if (isFile(0)) {
    let contents = `import type { AuxiliaryWindowIdentity, AuxiliaryWindowState } from ${state};\n` + source;
    contents = replaceOnce(contents, 'export interface IAuxiliaryEditorPart extends IEditorPart {',
      'export interface IAuxiliaryEditorPart extends IEditorPart {\n\treadonly backyardIdentity?: AuxiliaryWindowIdentity;\n\tsetBackyardWindowTitle(title: string): void;');
    return replaceOnce(contents, 'createAuxiliaryEditorPart(options?: { bounds?: Partial<IRectangle>; compact?: boolean; alwaysOnTop?: boolean }):',
      "createAuxiliaryEditorPart(options?: Partial<AuxiliaryWindowState> & { bounds?: Partial<IRectangle> }):");
  }
  if (isFile(1)) {
    let contents = `import type { AuxiliaryWindowIdentity } from ${state};\n` + source;
    contents = replaceOnce(contents, 'readonly state?: IEditorPartUIState;', 'readonly state?: IEditorPartUIState;\n\treadonly backyardIdentity?: AuxiliaryWindowIdentity;');
    contents = replaceOnce(contents, 'editorPart.updateOptions({ compact });\n\t\tdisposables.add', 'editorPart.backyardIdentity = options?.backyardIdentity;\n\t\teditorPart.updateOptions({ compact });\n\t\tdisposables.add');
    contents = replaceOnce(contents, 'disposables.add(scopedEditorPartInstantiationService.createInstance(WindowTitle, auxiliaryWindow.window));',
      'const title = disposables.add(scopedEditorPartInstantiationService.createInstance(WindowTitle, auxiliaryWindow.window));\n\t\t\teditorPart.setBackyardWindowTitle = name => title.updateProperties({ prefix: name });');
    contents = replaceOnce(contents, 'titlebarPart.updateOptions({ compact });',
      'titlebarPart.updateOptions({ compact });\n\t\t\tconst title = titlebarPart;\n\t\t\teditorPart.setBackyardWindowTitle = name => title.updateProperties({ prefix: name });');
    contents = replaceOnce(contents, 'private readonly _onWillClose = this._register(new Emitter<void>());',
      'backyardIdentity?: AuxiliaryWindowIdentity;\n\tsetBackyardWindowTitle: (name: string) => void = () => {};\n\tcaptureBackyardWindowClose?: () => () => void;\n\tprivate readonly _onWillClose = this._register(new Emitter<void>());');
    contents = replaceOnce(contents, 'private doClose(mergeConfirmingEditorsToMainPart: boolean): boolean {',
      'private doClose(mergeConfirmingEditorsToMainPart: boolean): boolean {\n\t\tconst remember = this.captureBackyardWindowClose?.();');
    return replaceOnce(contents, 'this._onWillClose.fire();', 'remember?.();\n\t\tthis._onWillClose.fire();');
  }
  if (isFile(2)) {
    let contents = `import { rememberClosedAuxiliaryWindow, type AuxiliaryWindowState } from ${state};\n` + source;
    contents = replaceOnce(contents, 'interface IAuxiliaryEditorPartState extends IAuxiliaryWindowOpenOptions {\n\treadonly state: IEditorPartUIState;\n}',
      'type IAuxiliaryEditorPartState = AuxiliaryWindowState;');
    contents = replaceOnce(contents, 'IAuxiliaryWindowOpenOptions, IAuxiliaryWindowService', 'IAuxiliaryWindowService');
    contents = replaceOnce(contents, '// Keep instantiation service\n', `part.captureBackyardWindowClose = () => {
      const auxiliary = this.auxiliaryWindowService.getWindow(part.windowId);
      const state = { ...auxiliary?.createState(), state: part.createState(), backyardIdentity: part.backyardIdentity };
      return () => rememberClosedAuxiliaryWindow(this.storageService, state);
    };

    // Keep instantiation service\n`);
    return replaceOnce(contents, 'state: part.createState(),\n\t\t\t\t\t...auxiliaryWindow!.createState()',
      'state: part.createState(),\n\t\t\t\t\tbackyardIdentity: (part as EditorPart & IAuxiliaryEditorPart).backyardIdentity,\n\t\t\t\t\t...auxiliaryWindow!.createState()');
  }
  return source;
}
