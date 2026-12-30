---
name: backyard-diagnostics
description: 排查当前 Thread 模型请求失败、运行状态和缓存命中。Diagnose model request errors, status and cache usage.
---

使用 search_tools 确认 read_settings 可用，再用 invoke_extension_tool 读取。指定 domain 为 diagnostics，identity 为 recent 或已知的请求尝试 attempt_id。仅查询当前 Thread 已记录的计量。无权访问或没有结果时说明限制，不自动读原始请求、响应、日志、凭据或 Trace，不重新发送请求。

start 和 end 为带时区的 ISO 8601 时刻，按请求开始时间左闭右开。默认截至现在，省略 start 查截止前一小时。最多查询最近 30 天内连续 24 小时。结果按时间从新到旧，最多 20 条。more 为真时缩小时间范围，不能当成全量统计。

按 started_at、status、error_kind 和耗时说明观察结果。transient、permanent、context 分别表示暂时性、持久性和上下文类错误，default 表示未细分。retry 和 fallback 各自标记重试和备用路由。用 quantities 中的 cache_read_tokens、cache_write_tokens 解释缓存读写量。缺失值 null 表示未知，不能按零计。仅在输入量为正且读取量已报告并不超过输入量时计算该次缓存命中比例。

```json
{"tool_name":"read_settings","arguments_schema":{"$defs":{"SettingsTarget":{"additionalProperties":false,"properties":{"gateway_id":{"maxLength":160,"minLength":1,"title":"Gateway Id","type":"string"},"gateway_connection_id":{"anyOf":[{"maxLength":160,"minLength":1,"type":"string"},{"type":"null"}],"default":null,"title":"Gateway Connection Id"},"workspace_id":{"anyOf":[{"maxLength":160,"minLength":1,"type":"string"},{"type":"null"}],"default":null,"title":"Workspace Id"},"scope":{"default":"workspace","enum":["workspace","gateway","template"],"title":"Scope","type":"string"},"source_key":{"anyOf":[{"maxLength":160,"minLength":1,"type":"string"},{"type":"null"}],"default":null,"title":"Source Key"}},"required":["gateway_id"],"title":"SettingsTarget","type":"object"}},"additionalProperties":false,"properties":{"domain":{"anyOf":[{"enum":["provider","model","model_plan","agent","task","plugin"],"type":"string"},{"enum":["diagnostics","draft"],"type":"string"}],"title":"Domain"},"identity":{"maxLength":160,"minLength":1,"title":"Identity","type":"string"},"target":{"anyOf":[{"$ref":"#/$defs/SettingsTarget"},{"type":"null"}],"default":null},"draft_revision":{"anyOf":[{"minimum":1,"type":"integer"},{"type":"null"}],"default":null,"title":"Draft Revision"},"offset":{"default":0,"minimum":0,"title":"Offset","type":"integer"},"limit":{"default":20,"maximum":50,"minimum":1,"title":"Limit","type":"integer"},"start":{"anyOf":[{"format":"date-time","type":"string"},{"type":"null"}],"default":null,"title":"Start"},"end":{"anyOf":[{"format":"date-time","type":"string"},{"type":"null"}],"default":null,"title":"End"}},"required":["domain","identity"],"title":"ReadSettings","type":"object"}}
```
