import { getNodeValue, parseTree, visit, type Node, type ParseError } from '../../../upstream/src/vs/base/common/json.js';
import { applyEdits, setProperty } from '../../../upstream/src/vs/base/common/jsonEdit.js';
import { equals } from '../../../upstream/src/vs/base/common/objects.js';

function uniqueKeys(node: Node): boolean {
  const children = node.children ?? [];
  return (node.type !== 'object' || new Set(children.map(item => item.children![0].value)).size === children.length)
    && children.every(uniqueKeys);
}

function read(text: string) {
  const errors: ParseError[] = [];
  const tree = parseTree(text, errors);
  if (errors.length || tree?.type !== 'object' || !uniqueKeys(tree)) return;
  const comments: string[] = [];
  visit(text, { onComment: (offset, length) => comments.push(text.slice(offset, offset + length)) });
  return { value: getNodeValue(tree) as Record<string, unknown>, comments };
}

function object(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

/** 只合并同一正式来源的 JSONC 编辑。数组整体处理，跨层继承及校验仍由来源预检负责。 */
export function mergeSourceDraft(original: string, draft: string, saved: string) {
  const base = read(original), mine = read(draft), latest = read(saved);
  if (!base || !mine || !latest || base.value.config_version !== latest.value.config_version
    || base.value.config_version !== mine.value.config_version) return;
  // 在包含注释修改的一侧做局部编辑。双方改了注释或编辑会吞掉注释时，交给用户手工对照。
  const useDraft = !equals(mine.comments, base.comments) || equals(mine.value, base.value);
  if (useDraft && !equals(latest.comments, base.comments) && !equals(latest.comments, mine.comments)) return;
  const anchor = useDraft ? draft : saved;
  const comments = useDraft ? mine.comments : latest.comments;
  const options = { insertSpaces: true, tabSize: 2, eol: anchor.includes('\r\n') ? '\r\n' : '\n' };
  const conflicts: string[] = [];
  const changes: { path: string[]; value: unknown; conflict: boolean }[] = [];
  function collect(path: string[], before: unknown, local: unknown, remote: unknown): void {
    if (equals(local, remote)) return;
    if ((before === undefined || object(before)) && object(local) && object(remote)) {
      for (const key of new Set([...Object.keys(local), ...Object.keys(remote)])) {
        collect([...path, key], before?.[key], local[key], remote[key]);
      }
      return;
    }
    const conflict = !equals(before, local) && !equals(before, remote);
    if (conflict) conflicts.push('/' + path.map(key => key.replace(/~/g, '~0').replace(/\//g, '~1')).join('/'));
    if (conflict || !equals(before, useDraft ? remote : local)) changes.push({ path, value: useDraft ? remote : local, conflict });
  }
  collect([], base.value, mine.value, latest.value);
  function resolve(keepMine: boolean) {
    let text = anchor;
    for (const { path, value, conflict } of changes) {
      if (conflict && keepMine === useDraft) continue;
      text = applyEdits(text, setProperty(text, path, value, options));
    }
    const result = read(text);
    if (result && equals(result.comments, comments)) return text;
    return undefined;
  }
  return { conflicts, resolve };
}
