import { useState } from 'react';
import { createPortal } from 'react-dom';
import { ActionButton } from '../../../../../src/clients/web/src/components/feedback/ActionButton.js';
import ListFeedback from '../../../../../src/clients/web/src/components/feedback/ListFeedback.js';
import { SearchDropdownField } from '../../../../../src/clients/web/src/components/overlays/SearchDropdownField.js';
import { ReactSurface } from '../../../../../src/clients/workbench/src/react/surface.js';
import { Codicon } from '../../../../../src/clients/workbench/upstream/src/vs/base/common/codicons.js';
import { Action2, MenuId, registerAction2 } from '../../../../../src/clients/workbench/upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr } from '../../../../../src/clients/workbench/upstream/src/vs/platform/contextkey/common/contextkey.js';
import { SyncDescriptor } from '../../../../../src/clients/workbench/upstream/src/vs/platform/instantiation/common/descriptors.js';
import { IAuxiliaryWindowService } from '../../../../../src/clients/workbench/upstream/src/vs/workbench/services/auxiliaryWindow/browser/auxiliaryWindowService.js';
import { IInstantiationService, type ServicesAccessor } from '../../../../../src/clients/workbench/upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IViewsService } from '../../../../../src/clients/workbench/upstream/src/vs/workbench/services/views/common/viewsService.js';
import { Registry } from '../../../../../src/clients/workbench/upstream/src/vs/platform/registry/common/platform.js';
import { ViewPane } from '../../../../../src/clients/workbench/upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { ViewPaneContainer } from '../../../../../src/clients/workbench/upstream/src/vs/workbench/browser/parts/views/viewPaneContainer.js';
import { Extensions, IViewDescriptorService, type IViewContainersRegistry, type IViewsRegistry, ViewContainerLocation } from '../../../../../src/clients/workbench/upstream/src/vs/workbench/common/views.js';

// Code OSS 移动容器会销毁 ViewPane。草稿属于窗口内的贡献，不能依赖 React 实例存活。
const drafts = new Map<string, string>();

function Form({ name }: { name: string }) {
  const [selection, select] = useState('one');
  const [count, save] = useState(0);
  return <section aria-label={name}>
    <input aria-label="草稿" defaultValue={drafts.get(name)} onChange={event => drafts.set(name, event.currentTarget.value)} />
    <ActionButton label="保存示例" busy={count > 0} onClick={() => save(value => value + 1)} />
    <ActionButton label="禁用示例" disabled busy={false} />
    <output>{count}</output>
    <SearchDropdownField label="选择示例" items={[{ id: 'one', label: '第一项' }, { id: 'two', label: '第二项' },
      ...Array.from({ length: 8 }, (_, index) => ({ id: String(index), label: `备选 ${index}` }))]}
      selected={selection} onSelect={item => select(item.id)} />
    <ListFeedback kind="error" message="示例错误" />
    <div data-controls="" style={{ display: 'flex', flexWrap: 'wrap', gap: 3 }}>
      {[undefined, '', 'example-width'].map((className, index) => <div key={index}>
        <button type="button" className={className}>操作</button>
        <input size={4} className={className} aria-label={`内容${index}`} defaultValue="输入" />
        <select className={className} aria-label={`类别${index}`}><option>首项</option><option>次项</option></select>
      </div>)}
    </div>
    <button role="switch" aria-checked="true">切换</button>
    <button role="tab" aria-selected="true">工具页</button>
    <button type="button" aria-label="图标操作" aria-pressed="true"><span className="codicon codicon-add" /></button>
    <button type="button" data-variant="delete">危险操作</button>
    <input type="radio" aria-label="单项" defaultChecked />
    <input type="range" aria-label="范围" defaultValue={30} />
    <input type="checkbox" aria-label="开关" defaultChecked />
  </section>;
}

class ExampleView extends ViewPane {
  private dialog?: HTMLDialogElement;
  openForm() { this.dialog?.showModal(); }
  protected override renderBody(container: HTMLElement) {
    super.renderBody(container);
    const surface = this._register(this.instantiationService.createInstance(ReactSurface, container, [`
      .example-width { margin-inline-end: 2px }
      [data-variant=delete] { color: var(--bkyd-error-foreground); background: transparent; }
      [aria-checked=true], [aria-selected=true], [aria-pressed=true] {
        background: var(--bkyd-button-background); color: var(--bkyd-button-foreground);
      }`], undefined));
    const dialog = this.dialog = container.ownerDocument.createElement('dialog');
    container.append(dialog);
    this._register({ dispose: () => dialog.remove() });
    const portal = surface.portalMount(dialog);
    surface.render(<>
      <Form name="示例表单" />
      <ActionButton label="打开示例" busy={false} onClick={() => dialog.showModal()} />
      {createPortal(<Form name="浮层表单" />, portal)}
    </>);
  }
}

export function register() {
  registerAction2(class extends Action2 {
    constructor() { super({ id: 'test.exampleAuxiliary', title: '扩展窗口示例' }); }
    async run(accessor: ServicesAccessor) {
      const instantiation = accessor.get(IInstantiationService);
      const auxiliary = await accessor.get(IAuxiliaryWindowService).open();
      await auxiliary.whenStylesHaveLoaded;
      const host = auxiliary.container.ownerDocument.createElement('div');
      host.style.cssText = 'position:absolute;inset:0';
      auxiliary.container.append(host);
      const surface = instantiation.createInstance(ReactSurface, host, [], undefined);
      auxiliary.onUnload(() => surface.dispose());
      surface.render(<Form name="扩展表单" />);
    }
  });
  const id = 'test.examplePanel', view = id + '.view';
  const title = { value: '示例面板', original: 'Example Panel' };
  const container = Registry.as<IViewContainersRegistry>(Extensions.ViewContainersRegistry).registerViewContainer({
    id, title, storageId: id, icon: Codicon.beaker, order: 0,
    ctorDescriptor: new SyncDescriptor(ViewPaneContainer, [id, { mergeViewWithContainerWhenSingleView: true }]),
  }, ViewContainerLocation.Panel);
  Registry.as<IViewsRegistry>(Extensions.ViewsRegistry).registerViews([
    { id: view, name: title, ctorDescriptor: new SyncDescriptor(ExampleView), canMoveView: true },
  ], container);
  for (const [region, location] of [['sidebar', ViewContainerLocation.Sidebar],
    ['auxiliarybar', ViewContainerLocation.AuxiliaryBar], ['panel', ViewContainerLocation.Panel]] as const) {
    registerAction2(class extends Action2 {
      constructor() { super({ id: id + '.' + region, title: '移动示例面板' }); }
      async run(accessor: ServicesAccessor) {
        const views = accessor.get(IViewsService);
        accessor.get(IViewDescriptorService).moveViewContainerToLocation(container, location);
        await views.openView(view, true);
      }
    });
  }
  registerAction2(class extends Action2 {
    constructor() {
      super({ id: id + '.new', title: '新建示例', icon: Codicon.add,
        menu: { id: MenuId.ViewTitle, group: 'navigation', when: ContextKeyExpr.equals('view', view) } });
    }
    run(accessor: ServicesAccessor) { accessor.get(IViewsService).getActiveViewWithId<ExampleView>(view)?.openForm(); }
  });
}
