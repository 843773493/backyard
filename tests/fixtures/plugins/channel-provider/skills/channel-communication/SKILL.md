---
name: channel-provider-communication
description: 通过模型工具发送通道进展和主动通知。
---

通过 search_tools(tool_ids=["send_channel_message"]) 读取唯一参数 schema，再通过 invoke_extension_tool 调用。
当前 Thread 的通道目标来自 CSM。通道输入及时发送进展和结论，普通 final 留在工作台。
sent 是平台接收；unknown 不重发，partial 不整段重发。
