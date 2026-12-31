# 目录用途

框架中立的公共 UI 依赖。

# 可修改内容

有真实跨文档复用的控件及其公开导出。

# 不可修改内容

产品主题设置、纹理与业务状态。

# 规范

使用 @backyard/ui 的公开子路径；宿主提供生效的主题变量。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

独立消费用 `import '@backyard/ui/action-button.css'`，附着页由宿主分发同一制品。工作台专用的 `?text` 仅用于 ShadowRoot 装配。控件验证走 `unit-shared-ui-action-button`，同时检查独立平台色和宿主覆盖撤销。
