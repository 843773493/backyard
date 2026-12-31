import type { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { useState, type ReactNode } from 'react';
import type { ConfigDefinitionSourcesDTO } from '@backyard/protocol/json/workspace/v2/public';
import type { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import type { CancellationToken } from '../../../upstream/src/vs/base/common/cancellation.js';
import { t } from '../../../../shared/core/i18n/index.js';
import TooltipButton from '../../../../web/src/components/overlays/TooltipButton.js';
import { ReactSurface } from '../../react/surface.js';
import { workspaceSourceInfo, type SourceDocument } from './sourceOwner.js';
import styles from './sourceTree.css?text';

type Node = SourceDocument['nodes'][number];
type SourceTree = SourceDocument | ConfigDefinitionSourcesDTO;

function sourceLayer(doc: SourceTree, node: Node) {
  return 'layer_by_key' in doc ? doc.layer_by_key[node.source_key]
    : doc.layers.find(item => item.source_key === node.source_key)?.layer;
}
type File = ReturnType<typeof sourceFile>;

function sourceFile(doc: SourceTree, node: Node) {
  const layer = sourceLayer(doc, node);
  const info = 'workspace_id' in doc ? workspaceSourceInfo(layer ?? '') : undefined;
  if (info) return { ...info, node };
  const reference = node.reference.split('#')[0];
  if (!('workspace_id' in doc)) {
    if (layer === 'inline') return { node, label: t('workbench.settings.builtInSource'), description: 'gateway_inline.jsonc', detail: '' };
    if (layer === 'user') return { node, label: t('settings.category.gateway'), description: 'gateway.jsonc', detail: t('configuration.sync.defaultsHint') };
    if (layer === 'user_local') return { node, label: t('workbench.settings.localSource'), description: 'gateway_local.jsonc', detail: '' };
  }
  return { node, label: t('configuration.tree.extra'), description: 'layer_by_key' in doc ? node.reference : decodeURIComponent(reference.split('/').pop() || reference),
    detail: t('configuration.tree.extraHint') };
}

export function sourceCaption(doc: SourceDocument) {
  const node = doc.nodes.find(item => item.source_key === doc.source_key);
  if (!node) return doc.source_key;
  const file = sourceFile(doc, node);
  return file.label + ' · ' + file.description;
}

// 同一范围的默认文件和覆盖文件并排在同一深度。只有直接继承才合并显示，保留中间引用。
function fileBranches(doc: SourceTree, files: Node[], row: (node: Node) => ReactNode) {
  const base = files.find(node => sourceLayer(doc, node) === 'user');
  const override = files.find(node => sourceLayer(doc, node) === 'user_local');
  return branches(files, row, node => base && node === override && node.parent_id === base.node_id
    ? base.parent_id : node.parent_id);
}

function branches(nodes: Node[], row: (node: Node) => ReactNode, parentOf = (node: Node) => node.parent_id): ReactNode {
  const children = new Map<string | null, Node[]>();
  const ids = new Set(nodes.map(node => node.node_id));
  for (const node of nodes) {
    const parent = parentOf(node);
    const key = parent && ids.has(parent) ? parent : null;
    const siblings = children.get(key);
    if (siblings) siblings.push(node); else children.set(key, [node]);
  }
  const render = (parent: string | null): ReactNode => <ul>{children.get(parent)?.map(node =>
    <li key={node.node_id}>{row(node)}{children.has(node.node_id) && render(node.node_id)}</li>)}</ul>;
  return render(null);
}

function caption(file: File) {
  return <span className="source-caption"><strong>{file.label}</strong><span>{file.description}</span></span>;
}

export function SourceInheritance({ doc, open, layout }: {
  doc: SourceDocument; open: (node: Node) => void; layout: () => void;
}) {
  const profiles = doc.nodes.filter(node => node.definition_path);
  const nodes = new Map(doc.nodes.map(node => [node.node_id, node]));
  const files = doc.nodes.filter(node => !node.definition_path);
  const button = (node: Node, content: ReactNode) => {
    const current = !node.definition_path && node.source_key === doc.source_key;
    return <TooltipButton className="source-row" type="button" disabled={!node.source_uri}
      aria-current={current || undefined} tooltip={node.definition_path ? node.reference : [node.reference, sourceFile(doc, node).detail].filter(Boolean).join('\n')} onClick={() => open(node)}>
      <span aria-hidden="true" className={'codicon codicon-' + (node.definition_path ? 'symbol-property' : 'file-code')} />
      {content}{current && <b>{t('configuration.tree.current')}</b>}
    </TooltipButton>;
  };
  return <details className="source-tree" onToggle={layout}>
    <summary>{t('configuration.node.tree')}</summary>
    <p>{t('configuration.tree.inspect')}</p>
    {doc.layer === 'user' && <p>{t('configuration.sync.defaultsHint')}</p>}
    {fileBranches(doc, files, node => button(node, caption(sourceFile(doc, node))))}
    {!!profiles.length && <details onToggle={layout}>
      <summary>{t('configuration.tree.profiles', profiles.length)}</summary>
      {branches(profiles, node => {
        const parent = node.parent_id && nodes.get(node.parent_id);
        return button(node, <span className="source-caption">
          <strong>{node.definition_path.replace(/^\/profiles\//, '')}</strong>
          <span>{sourceFile(doc, node).description}</span>
          {parent && !parent.definition_path && <span>{t('configuration.tree.parent', sourceFile(doc, parent).label)}</span>}
        </span>);
      })}
    </details>}
  </details>;
}

function SourcePicker({ doc, available, destination, accept, cancel }: {
  doc: ConfigDefinitionSourcesDTO; available: Set<string>; destination: string; accept: (file: File) => void; cancel: () => void;
}) {
  const [selected, select] = useState<File>();
  const files = doc.nodes;
  const roots = new Map(files.map(node => [node.node_id, node]));
  const included = new Set<string>();
  for (let node = selected?.node; node; node = node.parent_id && !node.definition_path ? roots.get(node.parent_id) : undefined) {
    included.add(node.node_id);
  }
  const first = files.find(node => available.has(node.source_key));
  const option = (node: Node) => {
    const file = sourceFile(doc, node);
    const enabled = available.has(node.source_key);
    const checked = selected?.node.node_id === node.node_id;
    return <label key={node.node_id} className="source-row" data-included={included.has(node.node_id)}>
      <input type="radio" name="source" autoFocus={node === first} checked={checked} disabled={!enabled} onChange={() => select(file)} />
      <span className="source-body">{caption(file)}<span>{enabled ? file.detail : t('configuration.tree.unavailable')}</span></span>
      {included.has(node.node_id) && <b>{t(checked ? 'configuration.tree.selected' : 'configuration.tree.included')}</b>}
    </label>;
  };
  return <div className="source-picker">
    <p>{t('configuration.tree.guide')}</p>
    <div className="source-tree" role="radiogroup" aria-label={t('configuration.sync.pickSource')}>
      {fileBranches(doc, files, option)}
    </div>
    <footer>
      <span>{t('configuration.tree.destination', destination)}</span>
      <div>
        <button type="button" onClick={cancel}>{t('dialogs.cancel')}</button>
        <button type="button" disabled={!selected} onClick={() => selected && accept(selected)}>{t('configuration.tree.next')}</button>
      </div>
    </footer>
  </div>;
}

export async function pickSyncSource(instantiation: IInstantiationService, quick: IQuickInputService, token: CancellationToken, doc: ConfigDefinitionSourcesDTO,
  available: Set<string>, origin: string, destination: string): Promise<File | undefined> {
  if (token.isCancellationRequested) return;
  const widget = quick.createQuickWidget();
  const host = document.createElement('div');
  widget.widget = host;
  widget.title = t('configuration.sync.pickSource') + ' · ' + origin;
  widget.ignoreFocusOut = true;
  const surface = instantiation.createInstance(ReactSurface, host, [styles], undefined);
  const cancellation = token.onCancellationRequested(() => widget.hide());
  try {
    return await new Promise<File | undefined>(resolve => {
      widget.onDidHide(() => resolve(undefined));
      widget.show();
      surface.render(<SourcePicker doc={doc} available={available} destination={destination}
        accept={resolve} cancel={() => widget.hide()} />);
    });
  } finally {
    cancellation.dispose();
    widget.dispose();
    surface.dispose();
  }
}
