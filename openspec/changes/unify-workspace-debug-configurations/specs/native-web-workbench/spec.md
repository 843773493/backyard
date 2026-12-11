## ADDED Requirements

### Requirement: Workbench manages one workspace debug configuration list

运行和调试 SHALL 列出所选工作区共享配置，按实际修改时间倒序。用户置顶只写客户端偏好。Thread 摘要跳转相关运行或工作区配置入口。

#### Scenario: User pins a configuration locally

- **WHEN** 用户在配置菜单置顶或取消置顶
- **THEN** 列表先显示置顶方案，各组按修改时间倒序，服务和模型工具的排序不改变
