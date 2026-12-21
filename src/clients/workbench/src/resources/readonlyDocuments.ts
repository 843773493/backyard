import { t } from '../../../shared/core/i18n/index.js';
import { URI, type UriComponents } from '../../upstream/src/vs/base/common/uri.js';
import { EditorExtensions, type IEditorFactoryRegistry, type IEditorSerializer, type IUntypedFileEditorInput } from '../../upstream/src/vs/workbench/common/editor.js';
import { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import { TextResourceEditorInput } from '../../upstream/src/vs/workbench/common/editor/textResourceEditorInput.js';
import type { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { ITextEditorService } from '../../upstream/src/vs/workbench/services/textfile/common/textEditorService.js';
import { gitComparisonScheme, gitComparisonSource } from './gitComparisonDocuments.js';
import { sourceDocumentSource } from './sourceDocuments.js';

type TextInput = Omit<IUntypedFileEditorInput, 'forceFile'> & { forceFile?: true };
export function normalizeReadonlyInput(input: TextInput): TextInput {
  const scheme = input.resource?.scheme;
  return scheme === gitComparisonScheme || scheme === 'backyard-source' ? { ...input, forceFile: undefined } : input;
}

/** 保留无法解析的原展示记录；没有资源目标，不进行路由或正文读取。 */
export class UnavailableReadonlyDocumentInput extends EditorInput {
  readonly resource = undefined;
  constructor(readonly stored: unknown, readonly reason: string, private readonly title: string) { super(); }
  get typeId(): string { return TextResourceEditorInput.ID; }
  override getName(): string { return this.title; }
}

/** 仅持久化项目的只读引用；正文与每组视图态仍归原模型／编辑器组。 */
export class ReadonlyDocumentSerializer implements IEditorSerializer {
  canSerialize(input: EditorInput): boolean {
    return input instanceof UnavailableReadonlyDocumentInput
      || input instanceof TextResourceEditorInput && [gitComparisonScheme, 'backyard-source'].includes(input.resource.scheme);
  }
  serialize(input: EditorInput): string | undefined {
    if (input instanceof UnavailableReadonlyDocumentInput) return JSON.stringify({ version: 1, unavailable: input.stored,
      reason: input.reason, name: input.getName() });
    if (!this.canSerialize(input)) return undefined;
    return JSON.stringify({ version: 1, resource: input.resource!.toJSON(), name: input.getName(), description: input.getDescription() });
  }
  deserialize(instantiation: IInstantiationService, value: string): EditorInput {
    let parsed: unknown;
    try { parsed = JSON.parse(value); }
    catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      return new UnavailableReadonlyDocumentInput(value, t('workbench.readonly.invalidJson', error.message), t('workbench.readonly.unavailableTitle'));
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return new UnavailableReadonlyDocumentInput(parsed, t('workbench.readonly.objectRequired'), t('workbench.readonly.unavailableTitle'));
    }
    const stored = parsed as { version?: number; resource?: UriComponents; name?: string; description?: string;
      unavailable?: unknown; reason?: string };
    const name = typeof stored.name === 'string' && stored.name ? stored.name : t('workbench.readonly.unavailableTitle');
    const unavailable = (reason: string) => new UnavailableReadonlyDocumentInput(parsed, reason, name);
    if (stored.version !== 1) return unavailable(t('workbench.readonly.unsupportedVersion', String(stored.version)));
    if (Object.hasOwn(stored, 'unavailable')) return new UnavailableReadonlyDocumentInput(stored.unavailable,
      typeof stored.reason === 'string' ? stored.reason : t('workbench.readonly.unavailableRecord'), name);
    if (!stored.resource || typeof stored.resource.scheme !== 'string' || typeof stored.resource.path !== 'string') {
      return unavailable(t('workbench.readonly.identityMissing'));
    }
    let resource: URI;
    try {
      resource = URI.revive(stored.resource);
      if (![gitComparisonScheme, 'backyard-source'].includes(resource.scheme)) return unavailable(t('workbench.readonly.projectResourceRequired'));
      resource = normalizeReadonlyInput({ resource }).resource!;
      if (resource.scheme === gitComparisonScheme) gitComparisonSource(resource);
      else sourceDocumentSource(resource);
    } catch (error) {
      if (!(error instanceof Error)) throw error;
      return unavailable(t('workbench.readonly.invalidReference', error.message));
    }
    return instantiation.invokeFunction(accessor => accessor.get(ITextEditorService).createTextEditor({ resource,
      label: name, description: typeof stored.description === 'string' ? stored.description : undefined }));
  }
}

export function installReadonlyDocumentSerialization(): void {
  Registry.as<IEditorFactoryRegistry>(EditorExtensions.EditorFactory).registerEditorSerializer(TextResourceEditorInput.ID, ReadonlyDocumentSerializer);
}
