## Why

Transcript 已共用一个定位控制器，但节点声明、可保存性、虚拟行归属和历史补读参数分别推导。于是组件能产生看似合法的阅读记录，刷新后却找不到同一节点；临时状态详情、缺组首 Item 的历史页和普通恢复被误报成「定位失败」都是同一类问题。

## What Changes

- 收敛为 Transcript 内部的阅读锚点合同：同一条展示规则说明哪个节点可以独立保存、从哪个虚拟行恢复、如何有界补读、普通阅读可使用哪个真实祖先。
- 普通阅读恢复／布局保位、预览与显式跳转继续共用导航控制器。恢复尊重折叠，部位不可用时只采用可证明的同来源替代；显式内容跳转仍须命中目标 Item、工具部位或原文高亮。明确区分目标不可用、补读失败、投影不一致及视口挂载超时。
- 沿用现有前端阅读记录、原生 Workbench 导航、历史 reader 和实时通道。删除重复的节点归属与可恢复性判断，不新增节点注册表、持久格式、后端接口、兼容读取链路、轮询或全历史扫描。
- 将新增展示节点的准入规则更新到所属目录的 `AGENTS.md`；复用现有回归与真实 Workbench 装具，不为每种类型新增一套测试。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `conversation-process-presentation`：可独立持久化的展示部位必须与相同投影的归属、读取和允许的祖先成对定义；临时节点不得形成死锚点。
- `session-turn-history`：统一定位目标到有界历史选择器的映射；明确普通恢复和精确跳转的完成条件、失败归属及有界读取。

## Impact

- 主窗口的 Thread Transcript、投影、DOM 测量、阅读保位与滚动导航；Workbench 的原生视图恢复、大纲预览和前进／后退只核对调用契约，不替代其历史 owner。
- Web 的 `state/timeline`、`components/chat`（含 `turn/`）、`hooks/sessionTurnHistory` 和 Workbench `sessions` 的局部 `AGENTS.md` 随代码收敛；不新建架构说明文档。
- 无后端、Gateway、rollout 或 SQLite 变更；不改变日志、文件预览、终端、附件上传、折叠样式或阅读记录现有存储格式。
