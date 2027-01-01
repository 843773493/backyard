# 目录用途

Workbench 跨功能共用的工作区和管理目标。

## 可修改内容

目标身份、路由、文件服务接线和显式身份恢复。

托管 Backend 的 Workbench 命令、原生确认、目录回执分发。命令冻结所选目标和组确认，不借用任何视图挂载。

## 不可修改内容

不得建立第二份工作区登记、业务存储或 HTTP 客户端。

管理连接通过 `watchGatewayManagementTargets` 沿页面共用的有序目录观察。选择器退出只释放自己的观察。路由换代、删除或撤权后停止原目标的预检和交付；编辑草稿按原编辑器的归属保留。
## 规范

复用 Web 的身份与请求链路。窗口范围、面板范围和会话范围使用各自声明的 owner。

两处文件树的紧凑显示共用 `treeActions.tsx` 注册的 Profile 设置 `explorer.compactFolders`，通过 `FileTreePreferenceContext` 读写。撤销使用同一模块的原生 `UndoCommand` 分派和当前树的 `useTreeUndo`，菜单沿相同条件逆操作执行。不要按最近活动视图猜测接收者。

资源管理器「文件」与原生 SCM 统一消费 `IWorkspaceBrowser` 的独立浏览选择及 Git 状态；共享 Web 文件树继续负责目录与操作回执。Git 的 index／HEAD 比较内容按条目交原生编辑器，工作树可编辑侧使用原文件 URI 和保存能力。Git 命令沿原 SCM 入口与稳定目标执行，不走会话上下文。

已打开的原生工作副本持有打开时的连接。保存、文件观察、Quick Diff 基线、行内 Blame 和文件时间线沿该绑定读取。Code OSS 引用集合继续按稳定 URI 复用模型，首次解析将实际 URI 对象交给内容 provider；连接随打开操作传递。仓库管理和工作区时间线继续采用 SCM 的目标选择。
