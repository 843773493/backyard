## Why

开发工具插件的清单、服务实现、资源页面和测试分散在不同目录，构建依赖逐项拼装，开发者很难从一个目录判断插件拥有的源码及如何独立运行。插件界面也需要复用现有主题和控件行为，直接导入 Workbench 私有组件会让插件重新依赖主仓库。

## What Changes

- 以发行插件包为源码归属单位，将 `developer-tools`、`alpine-lake`、`mcp-stdio` 和 `gateway-channels` 收拢到 `plugins/<package>/`。明确 TypeScript、JavaScript 和 Python 的源码与运行入口。迁齐构建、调用方和测试，在同一切片删除旧源码入口。
- 产品发布的终端、浏览器 attach 页面归客户端；插件服务、包私有协议适配和安装资产按权威归属放置。跨包协议沿现有生成源及公开 SDK 交付。
- 从现有图标加文本按钮提取小型 `@backyard/ui`，由产品和独立页面按包名消费。复用主题发布与紧凑呈现，应用继续负责业务状态、菜单和焦点。通用第三方标签页注册属于后续扩展点变更。
- 保留主程序源码联调和独立插件制品验收。前者走当前源码及原开发工具，后者用同一条构建链准备可独立安装的目录，release 再归档。区分制品身份、构建输入及可变测试状态。
- 插件内部测试随包，跨产品测试留在现有测试层，显式准备所需插件和目标 Home。移除源码调用方对 `out/`、宿主 `dist` 或其它包源码相对路径的直接依赖。

## Capabilities

### New Capabilities

- `plugin-source-packaging`: 自有插件源码包的独立开发、构建制品来源和开发／发布安装合同。

### Modified Capabilities

- `client-and-test-architecture`: 改按实际发布面归属资源页面，并区分包内测试、根测试及各自产物。
- `native-web-workbench`: 为产品和独立渲染面共用的图标文本按钮提供独立依赖与现有主题继承。
- `uuidv7-identifier-profile`: 更新移动后的 Node 服务源码路径引用，沿用原身份生成和豁免规则。

## Impact

涉及 `resources/plugins/`、`src/workspace-services/`、`src/clients/`、SDK 依赖接入、`scripts/plugins/`、开发和发行构建、Gateway attach 静态资源读取以及测试矩阵。已安装插件身份、清单输入合同、外部路由、持久化数据、用户配置、目标路由与服务生命周期均沿现有契约。
