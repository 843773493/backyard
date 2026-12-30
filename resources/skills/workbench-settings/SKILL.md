---
name: workbench-settings
description: 工作台外观、配色、切换或关闭插件主题、壁纸与遮罩透明度、编辑器字号与换行、回复通知、Agent 留言通知和声音，检查和准备桌面更新。Workbench color and plugin themes, wallpaper, editor, notifications, sound and client updates.
---

通过 search_tools 核实 workbench_settings 的当前策略，再用 invoke_extension_tool。只有发起本条消息的工作台可以操作。需要本人操作时说明原窗口中的入口，继续其他独立工作。不要要求提供窗口标识，或在别的客户端代答。

先用 `read` 查看发起窗口的偏好。`set` 每次只改一项，必须显式传入 value。外观直接使用本工具，无需查工作区设置或插件绑定。

- 用户说“关闭主题”时，核对 `appearance.plugin_theme`。已有选择就将 `setting` 设为 `appearance.plugin_theme`、`value` 设为 JSON `null`。保留基础配色和独立壁纸。切换时从 `appearance.available_plugin_themes` 选择完整名称，同名时请用户在「设置 → 界面与编辑器 → 外观」选择。库存不可用时仍可清除原选择。
- 基础配色见 `appearance.color_theme`，用 `theme` 从 `themes` 选择。仅关闭壁纸用 `appearance.background` 的 `off`，恢复跟随主题用 `follow_theme`。两者都会替换原来的独立图片或场景选择。
- `appearance.overlay` 是壁纸遮罩覆盖值。用 `#RRGGBB` 或 `#RRGGBBAA` 指定颜色和不透明度，`none` 关闭遮罩，`null` 恢复继承。自定义渐变仅报告 `custom`。
- 读回缺少相应字段、工具不可用或动作未开放时，说明限制和外观设置入口。不要反复搜索或误改工作区配置。

font_size 为 6 到 100 的整数，word_wrap 为 on、off、bounded 或 wordWrapColumn。notifications 控制回复通知，question_notifications 控制Agent 留言通知，sound 控制通知声音，三项均为布尔值。偏好已保存不保证系统允许通知，浏览器许可需要用户在通知设置中亲自点击，桌面通知还受系统设置限制。

update_status 查看宿主和进度，check_update 请求联网检查，prepare_update 仅准备已发现的更新。已有下载时查看进度，不重发。准备完成后由用户决定何时重启。遇到 unsupported 或 unavailable 时说明限制，unknown 时先由用户在原客户端核实，不自动重放。

安装或卸载主题包、管理插件和 Skill请加载 plugin-management，并通过四个设置工具执行。

工作区设置及分批草稿请加载 backyard-settings。

```json
{"tool_name":"workbench_settings","arguments":{"action":"read"}}
```
