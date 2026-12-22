## Why

Backyard 复用 Code OSS 编辑器和窗口控件，但原生项目入口仍会建立一套窗口工作区，并影响设置、搜索和恢复。先隔离宿主和产品行为，避免后续开发继续用 VS Code 的工作区和配置概念实现 Backyard 业务；本次不替换 Code OSS。

## What Changes

- 将 Code OSS 作为现有工作台内的私有宿主包。保留固定上游、共用的 Web／Electron 入口、原生编辑器、分屏、命令控件和主题接线。不迁出上游源码树，不新增发行包、第二套工作台或全量服务转发层。
- **BREAKING**：完整工作台只以原生空窗口运行；删除虚拟根和原生项目的创建、进入、保存与挂接入口。旧项目链接不能建立窗口项目。保留单文件打开、空窗口和 Backyard 自有工作区入口。
- 客户端外观和编辑偏好继续由当前用户／Profile 保存；Gateway、业务工作区和插件配置继续由原 owner 按已冻结的目标读写。保留同一主题在原生控件和产品组件中的生效方式。
- **BREAKING**：退役依赖完整原生窗口根的 `#` 工作区符号入口及默认搜索中的工作区符号附加分支。本次不新建索引或语言服务；保留单文件符号、Thread 大纲和业务搜索。Search Editor 另存改走已有业务文件入口、明确保存位置。
- 沿用可独立于项目根的本机状态身份与现有恢复 owner；不删除旧数据原件，不为未验收开发中间态新增双读、自动迁移或兼容 Provider。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `native-web-workbench`：私有宿主、真正的空窗口、共享主题与窗口状态边界。
- `workbench-agent-features`：保留原生外壳能力，但业务导航、归属及验收不再要求原生项目。
- `target-scoped-settings`：客户端 Profile 和 Backyard 业务配置独立，原生项目配置不参与解析。
- `workbench-quick-access`：移除依赖原生根的符号分支，保留明确的业务范围和 Search Editor 持久化能力。

## Impact

工作台启动和上游转换、主题发布、项目相关命令、设置作用域、文件另存和窗口恢复；更新所属 `AGENTS.md`、真实浏览器及 Electron 验收。Gateway 与 Backend 的 API、认证、实时事件、业务存储、插件生命周期和配置 writer 不变。无发布、本地数据转换或 dev 启停要求。
