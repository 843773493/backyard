---
name: workbench-settings
description: 工作台主题、编辑器字号与换行、回复通知、Agent 留言通知和声音，检查和准备桌面更新。Workbench theme, editor, notifications, sound and client updates.
---

通过 search_tools 核实 workbench_settings 的当前策略，再用 invoke_extension_tool。只有发起本条消息的工作台可以操作。需要本人操作时说明原窗口中的入口，继续其他独立工作。不要要求提供窗口标识，在别的客户端代答，或通过文件、命令替代。

先用 read 查看当前 Profile 的实际偏好及可用主题。set 每次只改一项。theme 从 themes 选择，font_size 为 6 到 100 的整数，word_wrap 为 on、off、bounded 或 wordWrapColumn。notifications 控制回复通知，question_notifications 控制Agent 留言通知，sound 控制通知声音，三项均为布尔值。偏好已保存不保证系统允许通知，浏览器许可需要用户在通知设置中亲自点击，桌面通知还受系统设置限制。

update_status 查看宿主和进度，check_update 请求联网检查，prepare_update 仅准备已发现的更新。已有下载时查看进度，不重发。准备完成后由用户决定何时重启。遇到 unsupported 或 unavailable 时说明限制，unknown 时先由用户在原客户端核实，不自动重放。

插件与 Skill 的查找、安装和工作区启用流程请先加载 plugin-management。

```json
{"tool_name":"workbench_settings","arguments_schema":{"additionalProperties":false,"properties":{"action":{"enum":["read","set","update_status","check_update","prepare_update","search_packages","install_package","enable_plugin"],"title":"Action","type":"string"},"query":{"anyOf":[{"maxLength":128,"type":"string"},{"type":"null"}],"default":null,"title":"Query"},"digest":{"anyOf":[{"pattern":"^sha256:[a-f0-9]{64}$","type":"string"},{"type":"null"}],"default":null,"title":"Digest"},"plugin_id":{"anyOf":[{"pattern":"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$","type":"string"},{"type":"null"}],"default":null,"title":"Plugin Id"},"setting":{"anyOf":[{"enum":["theme","font_size","word_wrap","notifications","question_notifications","sound"],"type":"string"},{"type":"null"}],"default":null,"title":"Setting"},"value":{"anyOf":[{"type":"boolean"},{"type":"integer"},{"type":"string"},{"type":"null"}],"default":null,"title":"Value"}},"required":["action"],"title":"WorkbenchSettings","type":"object"}}
```
