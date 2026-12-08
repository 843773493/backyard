## Context
Workbench 已可创建辅助编辑器组和恢复仍打开的窗口。配置来源 owner 已负责校验、保存、CAS 和配置事件。

## Goals / Non-Goals
共享命名、背景引用；客户端各自管理编辑器组、窗口位置和开关。第一版不为扩展窗口启动独立动态壁纸播放器，也不新增远端图片代理。

## Decisions
- 可选 `settings.gateway.auxiliary_windows` 以稳定 ID 为键，整表按来源替换；保留空表即显式清空。写入复用 Settings 来源正文与保存。只读投影读取已发布快照，入口 Gateway 的 HTTP 快照与其既有配置事件配合；仅初始化、相关提交及恢复补读。
- 以 Gateway 身份和稳定配置 ID 关联原生编辑器窗口。仅用原生可恢复编辑器状态；关闭捕获在原生编辑器被移动或清空前，缓存仍写本地 Workbench storage，不传服务端。删除配置不远程关窗，打开的窗口继续以临时窗口工作。
- 标题栏复用原生菜单；配置页复用 Settings pane 和等价的单份 JSONC 草稿。图片引用复用 Gateway 已有图片，不存文件地址；高对比仍遵循原外观入口。
