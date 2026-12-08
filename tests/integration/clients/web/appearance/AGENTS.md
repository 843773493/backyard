# 目录用途

经真实 Gateway 和 Workbench 界面验收客户端外观设置、静态主题与动态 Scene。

# 可修改内容

- 外观页面驱动与对应的 pytest 入口。
- 静态主题断言及场景在 Web 宿主中的启动接线。

# 不可修改内容

- 不在这里重复验证主题包文件解析；交付边界由 Gateway 集成验证。
- 不在 Web 入口伪造 Windows Electron 验收，不提交工坊素材。

# 规范

- 宿主通用场景位于 `tests/support/workbench/scenarios/`，宿主入口只负责启动、端口和产物。
- 使用 `TestRunContext` 及进程外保护；按测试路径、run ID 和节点归档，不搬迁历史证据。
