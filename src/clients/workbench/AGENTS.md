# 目录用途

Web 与 Electron 共用的唯一完整 Code OSS 工作台入口。复用同级 web 的 React 会话产品，不维护第二套外层工作台。

# 可修改内容

本目录的启动、构建、宿主和业务贡献。upstream 是固定提交的官方 Git 子模块；项目定制放在宿主及贡献中，保持上游可核验。

# 不可修改内容

不得导入旧 web 的 App 或外层工作台布局；允许复用会话 React 组件、业务 hook 与组件样式，样式必须限制在 React 宿主中；不得依赖 reference_repo；不得伪造 Gateway/后端业务状态；不得运行 upstream 的测试。

# 规范

### 先确认运行入口

`src/` 是 Backyard 自有源码，`upstream/src/` 是固定版本的 Code OSS 源码。Web 和 Electron 都从 [start.ts](src/host/code-oss/start.ts) 加载上游 Web Workbench。查找功能时先看[本地贡献组装](src/agent.contribution.ts)和[业务目录](src/AGENTS.md)，再沿导入、服务注册与[构建转换](scripts/sourceTransform.mjs)确认实际使用的上游实现。仅在子模块中搜到同名功能不能证明产品已启用它。

| 要修改的行为 | 从哪里开始 |
| --- | --- |
| 布局、编辑器、Profile、生命周期 | 沿用已装配的 Code OSS 服务。Backyard 工作区由业务贡献选择，不挂接为原生项目 |
| 设置范围与保存 | [设置贡献](src/settings/AGENTS.md)接入上游设置编辑器，配置来源与提交沿原业务入口 |
| 会话未读、提醒与任务栏角标 | [阅读态](src/sessions/threadAttention.ts)提供未读集合和提醒事件，[通知贡献](src/notifications/replyNotifications.ts)消费。上游 Agents 窗口的 `SessionsApplicationBadge` 未接入这条链路 |
| 操作系统窗口、角标和通知 | 查 Backyard 的 [Electron 宿主](../electron/AGENTS.md)。例如角标沿 [preload](../electron/preload/window-controls.mjs) 进入[原生状态绑定](../electron/main/native-state.mjs)，不经过上游桌面版的 `INativeHostService` |

### 构建与定制

固定上游的接线改动统一走 `scripts/sourceTransform.mjs`。bun 管理独立依赖；生成文件写 dist 并忽略；测试及临时工作区遵守根 AGENTS。原版子模块沿用其目录和上游指引，项目新增源码目录须有四段式 AGENTS。
