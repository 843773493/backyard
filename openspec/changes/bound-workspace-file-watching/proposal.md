## Why

Workspace 启动、文件视图订阅及 Git 观察目前都可能递归注册工作区。大型产物目录会把注册成本带到挂载和首次 Git 读取，增加等待、内存与底层监听数量。

## What Changes

- 默认仅监听已登记的业务来源及正在消费的文件／目录。普通挂载、打开文件与首次 Git 状态读取都不等待工作树深度注册。
- Git 实时刷新默认关闭。SCM 仓库菜单和 `.boxteam/workspace.jsonc` 共用 Workspace 配置；设置按实际工作树生效，支持热更新，配置保存与监听就绪分别反馈。
- 开启后按目标 Git 的忽略规则在遍历和原生注册之前剪枝。已跟踪条目保留，变更按受影响的工作树合并并刷新。关闭时保留 Git 装饰、软件内写入更新和手动刷新。
- **BREAKING**：Workbench `git.autorefresh` 不再控制工作区 Git 观察，控制权迁到 Workspace 的工作树配置。原 `git.autofetch` 网络行为独立。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `workspace-files-and-source-control`：限定默认文件监听范围、以工作树配置控制实时 Git 刷新并按 Git 规则剪枝。

## Impact

Workspace 文件资源、文件订阅、Git 状态 owner、Workspace JSONC/schema 与配置热应用、Workbench 原生 SCM 菜单及状态投影。复用现有 Gateway 目标路由与实时通道。以 `complete-native-workbench-git` 的主规范为基线。
