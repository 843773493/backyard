export type DefinitionObject = Record<string, unknown>;
export type ConfigurationSelector = { provider_id: string; model_id?: string };
/** 只接受本来源目录明确声明的 fragment，不能把继承来源的同名 profile 当成本地定义。 */
export function localProfilePath(reference: unknown, sourceUri?: string): string[] | undefined {
  if (typeof reference !== 'string') return undefined;
  const local = sourceUri && reference.startsWith(sourceUri + '#') ? reference.slice(sourceUri.length) : reference;
  if (!local.startsWith('#/profiles/')) return undefined;
  let decoded: string;
  try { decoded = decodeURIComponent(local.slice(1)); } catch { return undefined; } // 输入中的未完成转义尚不能定位节点。
  const pointer = decoded.split('/').slice(1);
  return pointer.length === 2 ? pointer.map(part => part.replace(/~1/g, '/').replace(/~0/g, '~')) : undefined;
}
export function definitionObject(value: unknown): DefinitionObject {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as DefinitionObject : {};
}
export function definitionValue(value: unknown, path: readonly (string | number)[]): unknown {
  for (const key of path) {
    if (!value || typeof value !== 'object') return undefined;
    value = (value as Record<string | number, unknown>)[key];
  }
  return value;
}
