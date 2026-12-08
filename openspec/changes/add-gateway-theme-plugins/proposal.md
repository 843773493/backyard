## Why

用户希望将指定雪山资产与透明工作台风格打包为可安装、无需重启即可切换的主题。现有自有插件尚未开放主题贡献，已有 Workbench 配色与背景 owner 可以复用。

## What Changes

- 开放纯声明 `themes` 贡献：原生颜色 token、包内背景图片和有限毛玻璃参数，不执行主题脚本或任意 CSS。
- Gateway 沿原安装器安装、验证和提供主题包；Workbench profile 保存选择，实时应用与关闭，保留原配色和背景设置。
- 提供使用用户第二张图片的“雪山湖泊”主题包。
- 主题选择使用稳定身份，普通菜单合并历史版本；安装更新通过原统一实时链路热应用，资产仍冻结具体包版本，保留用户覆盖。

## Capabilities

### New Capabilities

- `gateway-plugin-themes`: 自有声明式主题安装、选择与热切换。

### Modified Capabilities

无。

## Impact

自有插件 manifest/proto、包校验、Gateway 主题读取、原 Workbench 外观贡献、共享表面样式和真实页面验收；不改变工作区或 Gateway 业务配置归属。
