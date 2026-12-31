## Context

[启动入口](../../../src/clients/workbench/src/startWorkbench.ts)加载原生 Workbench、业务贡献和外观贡献。底部面板外层由 Code OSS 绘制，内容可能来自原生视图、Backyard 的 ViewPane 或 React。原生标题是内容区的兄弟节点。业务 ShadowRoot 内的样式不能修正外层标题，内容区的对比度检查也看不到它。

固定上游的 Modern UI 会将标签条与编辑器背景合成实色，连接式面板页签又复用了该标签条。面板底面和文字各自来自不同角色时，已注册的颜色值正确也可能显示错误。当前 [pluginTheme.css](../../../src/clients/workbench/src/theme/pluginTheme.css) 已有编辑器和底部面板局部修复，[通道用例](../../../tests/integration/clients/web/gateway_channels.mjs) 已开始检查标题。保留这些行为，把跨业务的保证移到宿主入口与外观验收。

## Goals / Non-Goals

- 普通贡献只选正确的注册或挂载入口。支持首次加载、原位切换、重新挂载、局部覆盖和关闭主题。相同控件在新业务中无需再加一处主题映射或验收名单。
- 允许业务决定哪个动作危险、哪个条目选中、哪段文字表示错误及容器如何布局。公共控件负责把这些状态绘制出来。新增视觉用途或专用渲染器仍需由对应公共入口定义外观合同。
- 不包装上游注册表，不派生统一主题基类，不开放新的插件 UI 权限或主题 SDK，不改动原生布局、颜色优先级和独立页面的启动协议。

## Decisions

### 1. 把默认外观放在开发者已经使用的入口

| 开发行为 | 现有入口 | 自动承担的责任 |
| --- | --- | --- |
| 新增原生面板、视图或编辑器 | 容器与视图注册表、原生编辑器注册 | 宿主绘制标题、页签、选中、聚焦和溢出 |
| 增加标题动作或菜单项 | 原生动作注册和 PanelTitle、ViewTitle 等菜单位置 | 同一工具栏、菜单、提示和键盘交互使用相应角色 |
| 嵌入产品界面 | [ReactSurface](../../../src/clients/workbench/src/react/surface.tsx) 的普通挂载和 portal 挂载，已有公共控件 | 挂载根提供基础样式、产品变量、控件状态与浮层归属 |
| 跨宿主复用控件 | [公共 UI 包](../../../packages/ui/AGENTS.md) 的已有公开入口 | 同一控件消费宿主语义变量，独立页面沿原平台默认配色 |
| 原生主题无法直接继承的画布或自有文档 | 既有终端、资源文档等渲染入口 | 所属渲染器读取有效值并处理变更和释放 |

业务无需额外调用初始化、传递颜色对象或把贡献 ID 加进主题清单。仅为复用视觉规则时直接修公共样式。只有结构与交互也重复时才提取公共组件。将上表精简为现有目录指引中的入口链接和一份最小示例，让实现者从注册位置即可找到正确路径。

#### 开发者从哪里导入

下表用现有路径区分接入者和实现者。相对导入以所在文件为准，工作台内部的 `?text` 是构建器读取样式的方式。

| 谁在接入 | 可核对的源码示例 | 本次要求 |
| --- | --- | --- |
| 工作台原生视图 | [gatewayServiceViews.tsx](../../../src/clients/workbench/src/panels/gatewayServiceViews.tsx) 从上游导入 `ViewPane`、`ViewContainerLocation`，通过 `registerViewContainer` 和 `registerViews` 注册 | 继续使用原生类和构造依赖。无需在业务层处理换肤事件或自行绘制页签 |
| React 视图作者 | 同文件的 `import { ReactSurface } from '../react/surface.js'` | 只提供可选的业务布局样式。公共控件不能要求调用方另传 `productStyles` |
| React 业务作者 | [ActionButton.tsx](../../../src/clients/web/src/components/feedback/ActionButton.tsx)、[TooltipButton.tsx](../../../src/clients/web/src/components/overlays/TooltipButton.tsx)、[SearchDropdownField.tsx](../../../src/clients/web/src/components/overlays/SearchDropdownField.tsx) | 复用符合交互语义的既有入口。默认呈现由控件提供，调用方保留忙碌、禁用、标签和动作等业务输入 |
| 公共样式装配者 | [surface.tsx](../../../src/clients/workbench/src/react/surface.tsx) 使用 `import actionButton from '@backyard/ui/action-button.css?text'` | 普通挂载和 portal 共用必需样式，[productStyles.ts](../../../src/clients/workbench/src/react/productStyles.ts) 只按业务需要引入 |
| 独立页面维护者 | [终端附着页面](../../../src/clients/shared/web-ui/attach/terminal/index.html) 由产品分发同一份按钮样式 | 使用已发布的公共子路径或宿主提供的同源制品。独立构建无需解析源码别名、私有目录或 Workbench 构建器参数 |

以 `src/clients/web/src/components/workspace/gateway/` 下的业务文件为例，目标用法只依赖现有组件接口。

```tsx
import { ActionButton } from '../../feedback/ActionButton';

<ActionButton label={label} busy={saving} onClick={onSave} />
```

这里验收的是默认样式、禁用、忙碌和键盘焦点，无需附加 `className` 获取这些状态。原生菜单继续通过原生菜单入口打开。输入、选择、工具栏和菜单按相同原则核对实际入口。若缺少默认行为，先在现有控件或基础样式补齐。当前 [@backyard/ui](../../../packages/ui/package.json) 只公开 `./action-button.css`。它保持框架中立，不预先承诺根入口能导入 React 版 Button、Input、Select、Toolbar 或 Menu。只有出现共同的结构和真实跨宿主消费者时，才沿包的公开子路径提取对应部分。

#### 用一个焦点色追踪跨宿主合同

1. [雪山湖泊](../../../plugins/alpine-lake/plugin.jsonc) 在 `contributes.themes[].colors` 声明 `focusBorder`。主题包沿用已有的主题角色名，插件无需导入前端模块。
2. [插件库存](../../../src/clients/workbench/src/extensions/packages/pluginInventory.ts) 和外观贡献解析所选版本与用户覆盖。私有宿主调用 `registerColorThemeOverlay`，上游 [generateColorThemeCSS](../../../src/clients/workbench/upstream/src/vs/workbench/services/themes/browser/colorThemeCss.ts) 按已注册角色生成 `--vscode-focusBorder`。
3. [宿主映射](../../../src/clients/workbench/src/host/code-oss/appearance.css) 提供 `--bkyd-focus-border: var(--vscode-focusBorder)`。[公共按钮](../../../packages/ui/src/action-button/button.css) 用该角色绘制焦点。其他宿主只需提供同一用途的有效值。上游内部变量改名时只调整私有接线。
4. [资源外观发布](../../../src/clients/web/src/hooks/workspace/useResourceAppearance.ts) 读取实际宿主区域的值，[附着文档](../../../src/shared/resourceAppearance.js) 按既有字段接收 `focus-border` 并写入本地根。没有工作台的独立页面沿用平台色。验收时用自定义的可辨焦点色走完整路径，再撤销验证没有旧值残留。

公共合同只覆盖控件实际消费的角色及允许的默认行为，不把全部内部 `--bkyd-*` 变量作为公开 API。对每个迁入的控件核对默认前景与底面、悬停、按下、禁用及焦点的实际取值来源。已有区域别名能表达时直接复用。平台默认色用于无宿主或明确可省略的角色；受管文档漏传必需值时，验收必须暴露缺失，即使平台色恰好可读。以现有组件、宿主映射和资源字段清单为依据，不另建颜色注册表。

以下为当前图标文字按钮的首批验收项。表内变量省略 `--bkyd-` 前缀。

| 状态 | 控件取值 | 受管文档如何验证 |
| --- | --- | --- |
| 常态 | 所在操作区的前景与按钮底面 | 保持按钮用途，比较实际文字、图标和底面 |
| 悬停 | `button-hover-background`，未指定时沿 `toolbar-hover-background` | 终端工具栏已将前者绑定到 `hover-background`，保留区域覆盖优先级 |
| 按下 | `toolbar-active-background` | 按住指针采样，不能用释放后的悬停画面代替 |
| 禁用 | `text-disabled` | 检查最终颜色、透明度及不可触发行为 |
| 键盘焦点 | `focus-border` | 实际 Tab 聚焦，核对轮廓可见且未裁剪 |

目前附着文档的外观字段包含 `focus-border` 和 `hover-background`，没有直接传递 `toolbar-active-background` 和 `text-disabled`。对已实际使用的状态，优先沿宿主已有的等义角色取值；缺少等义值时在现有共享字段清单中补齐并核对两端及随附资产。受管文档在普通配色下应能跟随这些状态的有效覆盖。平台独立启动与系统强制配色仍使用原有系统语义。

### 2. 一个外观来源，按实际区域应用

```text
外观设置、插件主题和用户覆盖
    └─ AppearanceContribution
       ├─ 宿主主题服务 → 原生控件、标题、菜单
       └─ 所属窗口和区域 → 产品语义变量 → React 内容和浮层
                          └─ 专用渲染器已有的外观入口
```

[外观贡献](../../../src/clients/workbench/src/theme/appearance.contribution.ts)继续负责有效外观和各窗口发布。[宿主](../../../src/clients/workbench/src/host/code-oss/appearance.ts)沿已有颜色覆盖、区域变量和主题样式处理 Code OSS 特有的选择器与绘制规则。共享产品层使用 `--bkyd-*`，不导入上游服务。DOM 能继承时使用层叠，不在每个业务实例监听主题。

把涉及原生结构、Modern UI 变量及绘制优先级的适配集中在 `host/code-oss/`，通用材质与用户选择仍归 `theme/`。迁移时核查加载顺序、实际命中的规则和既有用户覆盖，移除旧位置的同一规则。优先使用上游支持的颜色角色。仅在上游二次绘制造成偏差时，限定到对应模式、区域和状态覆盖。侧栏、面板、编辑器分别使用自身角色，不能把整窗页签都换成面板前景，或对所有标题无条件设透明。已由父层提供的遮罩只绘制一次。高对比及系统强制配色沿原入口优先。

[React 挂载](../../../src/clients/workbench/src/react/surface.tsx)复用同一份公共样式。浮层位于另一个根时由宿主绑定触发控件的窗口及所需语义，菜单底面沿菜单自身角色。跨文档挂载使用目的文档的样式和当前值。已有异步资产或文档更新沿外观选择和文档生命周期失效，旧结果不得覆盖新窗口；不得为换肤重建视图、重发业务请求或重置草稿。第三方网页与预览内容不注入产品主题。

#### 公共挂载只携带必要样式

现有 `ReactSurface.style()` 已为普通挂载与 portal 提供基础主题、反馈、图标和公共按钮样式。保持基础规则先于局部布局、状态规则不被无关样式重置。保留业务专用样式的按需加载，不向每一个小浮层注入整套会话、编辑器和设置 CSS。复用现有按文档构造样式表的边界，跨文档重挂时不得使用旧文档创建的样式表。

#### 插件贡献与页面消费分开验收

- 主题插件只提供主题声明和已允许的资源。普通服务插件沿 [PluginServiceUi](../../../sdk/python/src/backyard_plugin_sdk/tool_ui.py) 等现有合同描述工具展示用途，宿主选择并渲染公共控件。服务无需接收当前用户配色，切换主题也不能启动、重启插件或重新执行工具。
- 使用独立消费样例验证公开 UI 制品，可以在包外按公开路径加载，且不依赖产品私有源码。现有 Terminal、Browser 附着页面仍由产品持有。沿既有目标来源、窗口、资源及文档身份检查，文档就绪后发送最新有效值，重复值不重复发送，重载后重新交付，释放后停止发送。只交付已允许的外观字段和渲染器所需数据，不广播原始主题设置、资产凭据或整份变量表。
- 第三方网页不接收这套消息。只有日后确实开放新的插件渲染入口时，再为该入口定义隔离与传输权限。当前不引入 `backyard.theme.current` 或 `onDidChangeTheme` 等假定接口。

### 3. 用真实贡献证明无需主题知识

在现有外观集成装具中通过正式注册路径加入仅测试可见的最小贡献。它提供页签、标题动作、输入、按钮、错误状态和一个可展开的菜单，源码中没有主题导入、主题变量、专用配色、换肤监听或业务 ID 对应的宿主样式。测试通过用户动作打开，先在主题已生效时注册，再验证已有视图热切换。仅测试代码负责装配和释放，生产包不包含测试入口。

再用真实「端口」和「通道」切换，交叉检查不同内容实现共享的外层。沿[外观集成入口](../../../tests/integration/clients/web/appearance/)和现有跨宿主场景组织公共断言，通道测试保留业务验证。公共检查按区域和控件状态定位，避免依赖某个业务加载、账号注册成功或特定标签顺序。每次打开目标先验证存在、可见和可操作，再分别采集标题、右侧动作、内容根、真实展开层。样式声明只用于诊断。

### 4. 把升级风险放在测试阶段

| 触发边界 | 验收重点 |
| --- | --- |
| 普通业务复用已有入口 | 复用现有组件及受影响业务检查；无需为每个新面板再跑完整主题矩阵 |
| 新挂载方式、公共控件或宿主适配变化 | 同一最小贡献覆盖新增边界，验证首次打开、切换、焦点、重挂和释放 |
| Code OSS 固定提交、上游转换或原生样式接线变化 | 沿现有升级验证入口运行宿主外观场景，同时检查原生壳和业务内部；上游已提供等效行为时删除对应本地覆盖 |

使用默认明暗主题、雪山湖泊、通透、高对比和系统强制配色。按风险组合普通与窄布局、启用和关闭连接式页签、局部覆盖及撤销。覆盖各区域实际支持的状态，条件性入口先建立能呈现它的布局。场景检查空命中、错层和过期画面。对照实验仅在测试窗口临时移除面板适配或模拟额外实色绘制，确认内容区仍正常时外层断言会失败，恢复后复验。

对普通可判断的启用正文沿用 4.5∶1 对比度要求。使用仓库对比度工具与真实截图，图标、焦点、图片和渐变等另做合成画面采样或目检，记录判定依据。自动结果区分失败、未覆盖、待目检和通过。未完成的观察不得算作全量通过。上游变更后原证据失效，记录本次上游提交、构建标识、窗口、区域、主题和状态，沿原测试产物机制保存。生产运行时不扫描 DOM、不做逐控件对比度审计。

### 5. 控件身份与布局类名分离

隔离 Chromium 实验在相同深色语义值下复现了 [surface.css](../../../src/clients/workbench/src/react/surface.css) 的 `:not([class])` 问题。按钮仅增加空类名或间距类，文字对比度从 7.52∶1 变为 1.06∶1，输入框加类后从 9.16∶1 变为 1.08∶1。普通挂载和 portal 都能复现。直接扩大所有标签的默认规则虽提高对比度，却让控件前景变成通用正文色。实验数据用于选方案，验收比较实际有效角色与交互结果，不固定上述数值。

- 公共控件自身输出稳定的控件用途和必要变体，例如由 `ActionButton` 内部标明普通操作按钮。调用方只传 `busy`、`disabled`、标签和布局参数。文本输入、选择器优先沿已有基础控件或原生语义处理，业务无需额外补一个标记。
- 将通用重置和默认控件样式按明确顺序放在低优先级基础样式中，让适用的局部变体覆盖。布局仅改变宽度、间距或排列时，默认文字、底面、最小热区、焦点、悬停和禁用规则仍有效。保护原生特殊输入、图标按钮、页签、开关、危险操作和已定制工具栏，禁止按有无 class 推断是否已配色。
- 优先核对按钮、图标按钮、文本输入、选择和搜索选择，再核对复选框、开关、提示、加载、错误、空态和重试。复用原生可访问语义与现有交互实现，避免为了同名导出再套一层组件。

### 6. 工作台挂载自动取得原生能力

实验中同一个 [SearchDropdownField](../../../src/clients/web/src/components/overlays/SearchDropdownField.tsx) 在默认挂载下能显示，首次点击才报缺少宿主。提供最小布局服务后，普通视图和 portal 都能打开列表并选中第二项。该实验使用布局服务替身，正式验收仍须操作真实 Workbench。

通过已有 Code OSS 实例化服务在创建 `ReactSurface` 时注入必需的 `ILayoutService`，保留所属生命周期的释放登记。以下为目标用法，视图仅传容器、按需样式和可选诊断回调。

```ts
const surface = this._register(
  this.instantiationService.createInstance(ReactSurface, container, styles, onDiagnostic)
);
surface.render(content);
```

同步迁移所有直接构造、延迟创建、工具函数与测试装具，移除允许遗漏依赖的生产构造路径。沿已有 Context 提供下拉实现，按需创建具体控件。绑定触发元素所属文档、原生模态框及浮层范围，关闭、移动或销毁时解除监听并清理已打开的菜单。有效触发器仍存在时恢复焦点。不能从另一个活动窗口借用布局服务。独立页面继续使用它们的原有控件实现，组件测试可显式注入最小装具，不向公共包引入 Code OSS 类型。

### 7. 页面注册复用原入口，业务分工由页面本身表达

保留原生注册表、Settings Pane 和命令。管理页面只复用确有两个以上消费者的布局，例如顶部操作与搜索、可滚动内容区、表单行、列表行末操作、详情及对话框。首次落地选一对实际页面核验同一布局在不同宽度和状态下可用。布局接收内容和动作，负责排列、裁剪、溢出与可达性；不掌握请求、分页、业务权限、表单验证、草稿或保存流程。单一业务内部共享留在业务目录，跨桌面客户端复用的 React DOM 组件沿 [shared/web-ui](../../../src/clients/shared/web-ui/AGENTS.md) 边界提取，框架中立且有真实独立消费者的部分进入 `@backyard/ui`。

当前 [GatewayChannelsPanel](../../../src/clients/web/src/components/workspace/gateway/channels/GatewayChannelsPanel.tsx) 由 `onOpenAccount` 的存在决定页面，由 `channelPlugins` 的存在决定插件库存订阅。替换数据源的组合实验表明，两个参数同时传入时面板订阅库存却不显示贡献，同时省略时设置页缺少库存能力。两种组合说明接口容易误用，不代表当前正式调用方都触发了问题。

| 既有宿主入口 | 目标页面及必需依赖 | 观察与操作边界 |
| --- | --- | --- |
| [主窗口底部面板](../../../src/clients/workbench/src/panels/gatewayServiceViews.tsx) | `ChannelMonitorPanel` 接收面板 Gateway 目标、打开 Thread 与定位账号设置等动作 | 观察通道快照，展示连接、聊天、筛选、绑定与投递状态，不因监看订阅插件库存。保留原有可用操作 |
| [通道设置](../../../src/clients/web/src/components/workspace/gateway/GatewaySettingsContent.tsx) | `ChannelSettingsPage` 接收设置 Gateway 目标、库存解析、插件管理和注册能力 | 在目标与权限允许时观察插件库存，管理账号、授权和连接。区分无贡献、无权限、断连与读取失败 |

由各自页面的类型约束必需动作，禁止把监看和管理参数拼成同一个可选参数集合。沿用 [账号组件](../../../src/clients/web/src/components/workspace/gateway/channels/ChannelAccount.tsx)、注册对话框、投递详情、[通道快照](../../../src/clients/web/src/components/workspace/gateway/channels/useChannelSnapshot.ts)及原业务动作。原设置容器的其他分类无需提供通道能力。迁齐实际入口、类型来源、测试和样式后退役混合页面，不留下旧转发组件。

从面板打开设置时沿现有命令传递明确的 Gateway、连接及可选账号定位。面板与设置的目标可以不同；任一切换后拒绝旧目标回调。沿[通道合同](../add-gateway-channel-plugins/specs/gateway-channels/spec.md)验证同目标共享底层观察、不同目标各自隔离、移除最后一个插件后留存账号仍可清理。关闭单个视图只释放其观察，页面打开、布局和切换主题不改变授权或启动插件。

## Risks / Trade-offs

- 上游 CSS 结构变化可能绕过静态检查。升级用例同时确认控件存在和真实合成效果，避免把某个 CSS 私有变量永久固定为合同。
- 固定白字断言会误伤用户覆盖。以实际用途和有效设置为基准，换用可辨的非默认色验证覆盖能进入目标区域，邻区保持不变。
- 多窗口和多实例可能重复订阅。复用已有外观发布与销毁机制，比较同窗口一个和多个视图的主题相关请求，禁止因新增普通实例产生额外的主题获取、轮询或全量计算。沿[交互预算](../../specs/interactive-latency-budgets/spec.md)记录从操作到最终可用画面的耗时，包含资产加载、解码和呈现，不计入测试自身的截图和分析时间。
