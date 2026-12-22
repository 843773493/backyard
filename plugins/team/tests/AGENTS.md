## 目录用途

验证团队包内部协作、任务面板及与原账本的读写合同。

## 可修改内容

- 团队包单元测试及其本地装具。

## 不可修改内容

- Gateway、Workspace 和 Workbench 的跨层验收继续归 `tests/`。
- 不访问真实会话、运行真实子 Agent 或把测试文件收入发行制品。

## 规范

- 沿 `unit-workspace-team-plugin` 测试矩阵执行。数据库在 `out/tests/plugins/team/tests/` 下按测试文件隔离。
- 协作状态变更核对原账本身份、返回结果及可恢复边界。
