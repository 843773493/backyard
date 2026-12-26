## Why

发行版已有 Node、Python 运行时，工作区的源码调试却只支持 JavaScript。配置接受 `debugpy`，用户仍无法给项目的 Python 文件打断点，也不能通过工作区配置指定调试使用的虚拟环境。

## What Changes

- 由目标工作区随包的 Developer Tools 调试插件提供 Node Inspector 和 Python debugpy。对已就绪的调试能力，安装版无需系统 Node、Python、VSIX 或项目额外安装 debugpy 即可调试基础脚本。
- 在 `settings.workspace.runtime.debug` 沿用 `node.executable`，补齐 `python.executable`。默认用随包运行时，支持目标工作区相对路径与目标机绝对路径。显式指定无效时报告错误。保留既有 Node 显式选择语义。
- 由同一工作区入口按已选方案、显式 profile 和文件类型解析调试目标。复用现有配置、断点、运行、回收和权限机制。Workbench 和 Agent 操作同一运行，保留 Thread 右侧轻量摘要。
- 用实际发行包验证默认和覆盖路径、独立项目依赖、跨端选路、故障收尾及 Node 回归。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `debug-runtime-configuration` 扩展双运行时默认配置、路径解析、profile 选择和安装版行为，替换 Python 仅预留的要求。
- `multi-target-extension-hosts` 扩展现有 Debug 插件与运行归属，区分适配器宿主和项目解释器。
- `native-web-workbench` 按实际能力提供 Python 入口、断点、调试操作与摘要。
- `agent-debug-tool-group` 让现有工具和 Skill 调试 Python，与用户共享同一运行和暂停状态。

## Impact

涉及 Workspace 配置、调试服务与生成协议、Developer Tools 插件、Workbench 原生调试、Agent 工具及发行验证。保留现有 Node API 和数据归属，不改变 Agent 执行级暂停、产品后端自调试或一般终端环境。以前两份调试变更为基础，归档顺序见[设计](design.md)。
