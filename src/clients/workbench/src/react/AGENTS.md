# 目录用途

原生 Workbench 挂载共享 React 产品的通用基础设施。

## 可修改内容

ReactSurface 的挂载、释放、焦点和滚动隔离，共享产品样式清单及类型声明。

## 不可修改内容

不得放置会话、设置、插件或面板专用视图。业务组件及状态由实际 owner 维护。

## 规范

样式作用于宿主 ShadowRoot，颜色继承 Workbench 主题的 CSS 变量。原版工作台布局、设置和快捷键由上游负责。

React 宿主隔离 wheel 冒泡，保留浏览器原生滚动，避免上游工作台根节点取消默认行为；不得用脚本滚动替代真实滚轮验收。React 挂载点通过 `Gesture.ignoreTarget` 保留浏览器原生触屏点击，避免宿主手势处理吞掉菜单触发。触屏验收使用实际 tap 并核对关闭菜单后的键盘焦点。

普通挂载和 `portalMount` 在所属文档共用基础样式。业务可直接使用 `<ActionButton label={label} busy={saving} onClick={onSave} />`（[导入示例](../../../../../tests/integration/clients/web/appearance/examplePanel.tsx)），无需附带 productStyles。通过实例化服务挂载，布局服务由工作台注入，浮层跟随当前文档。布局类只决定排布，控件变体沿原角色覆盖基础样式。新增渲染入口时沿[外观场景](../../../../../tests/integration/clients/web/appearance/)验证首次使用、重挂、焦点、局部覆盖与释放。

```tsx
import { ReactSurface } from '../react/surface.js';
import { SearchDropdownField } from '../../../web/src/components/overlays/SearchDropdownField.js';

const surface = this._register(this.instantiationService.createInstance(ReactSurface, container, [], undefined));
surface.render(<SearchDropdownField label={label} items={items} onSelect={select} />);
```
