---
name: workbench-settings
description: 工作台外观、配色、切换或关闭插件主题、壁纸与遮罩透明度、编辑器字号与换行、回复通知、Agent 留言通知和声音，检查和准备桌面更新。Workbench color and plugin themes, wallpaper, editor, notifications, sound and client updates.
---

通过 search_tools 查找当前可用工具，再用 invoke_extension_tool。先用 search_settings 的 clients 域识别在线窗口。多个候选时请用户明确目标，不猜发起端，不转投同名窗口。选定窗口的偏好属于其 Profile，共用 Profile 的窗口可看到变更。

1. 用 search_settings 的 client 域和 client_ref 查询具体偏好，沿返回的 next_action 调用 read_settings 查看有效值和可选项。
2. preview_settings 传同一 client_ref 和一个字段。fields 使用返回的完整路径，remove 移除本层覆盖。核对原值和生效范围，再把本次 preview_id 交给 apply_settings。按 actual 和回读结果结算。
3. 关闭插件主题只清除 /backyard.appearance.theme，不卸载主题包，不改基础配色。壁纸用 off 或 follow_theme，遮罩用颜色值或 none。通知许可由本人在系统处理。
4. 后台任务也可在获准范围内独立读写偏好，无需界面控制权。检查或准备桌面更新用 workbench_ui 以 client_target="electron" 在独立视图打开 updates，按快照操作并核实实际状态。准备完成后由用户决定何时重启。回执未知只查询，不重试写入。

```json
{"tool_name":"search_settings","arguments":{"domain":"clients"}}
```
